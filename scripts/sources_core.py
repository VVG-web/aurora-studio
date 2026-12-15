#!/usr/bin/env python3
"""sources_core.py — общая часть синка внешних источников (фреймворк «Аврора»).

Зеркало в `Sources/` устроено одинаково независимо от того, откуда его наливают:
файлы markdown, рядом файл состояния, инкрементальность по версии записи, `--prune`
для того, чего в источнике больше нет, и гейт детерминизма. Различается только то,
как ходить в продукт и как превращать его разметку в markdown, — это дело модуля
(`connectors/<id>/`), а не движка.

Два вида хранилищ, которые Аврора умеет зеркалить:

  wiki  — дерево страниц со стабильными номерами: папки повторяют иерархию,
          страница с детьми даёт папку и `index.md`, состояние — `sync_state.md`;
  board — плоский список задач со стабильными ключами: файл на задачу,
          состояние — `update_log.md`, копится между прогонами по узкому запросу.

Модуль реализует загрузку и рендер, всё остальное берёт отсюда. Сам по себе файл
ничего не делает: это библиотека, её импортируют скрипты модулей и `sync_audit.py`.
"""
from __future__ import annotations

import base64
import contextlib
import filecmp
import json
import os
import re
import stat
import sys
import tempfile
import time

from aurora_common import (WEB_PRUNE_QUARANTINE, WEB_PUBLICATION_PENDING, allow_cleartext, cleartext_secret_problem,
                           head_scalar, real_inside, root_link_escapes, EgressRefused, is_loopback_host, safe_urlopen, same_origin,
                           split_frontmatter, url_origin, yaml_scalar, yaml_word)
import unicodedata
import urllib.parse
import urllib.request

CONFIG = "aurora.config.yaml"
ENV_LOCAL = ".env.aurora.local"
from aurora_common import TODAY  # noqa: E402 — дата в UTC, одна на движок
KB_ROOT = "AuroraKnowledgeDB"

# Служебные файлы зеркала — не страницы и не задачи: промпты, правила, шаблоны и
# отчёты прежних синк-скиллов. Список общий для выгрузки и для аудита: разойдись они,
# аудит числил бы служебный файл сиротой, а `--prune` его не трогал — и расхождение
# не сходилось бы никогда.
SERVICE_RE = re.compile(
    r"(sync_state|update_log|sync_paths|sync_report|_prompt|_template|_example|"
    r"-rules|_rules|SYNC_|FINAL_SYNC|README)", re.I)

# Каталог вложений web-зеркала. В `web_export` он зовётся `ASSET_DIR`; здесь своё
# имя, потому что sources_core не зависит от web_export: одно и то же значение.
ASSET_DIR_NAME = "_files"


# ------------------------------------------------------------------ конфиг

def config_text(path: str = CONFIG) -> str:
    return open(path, encoding="utf-8", errors="ignore").read() if os.path.isfile(path) else ""


def block(text: str, key: str, *until: str) -> str:
    """Кусок конфига от `key:` до следующего из `until` — YAML читаем без зависимостей."""
    if key not in text:
        return ""
    tail = text.split(key, 1)[-1]
    for stop in until:
        tail = tail.split(stop, 1)[0]
    return tail


def scalar(text: str, key: str, default: str = "") -> str:
    """Скаляр конфига — общим правилом движка (`aurora_common.yaml_scalar`)."""
    return yaml_scalar(text, key, default)


def word(text: str, key: str, default: str = "") -> str:
    """Значение-слово или число ключа конфига; комментарий справа от значения не мешает."""
    return yaml_word(text, key, default)


def read_env(root: str = "") -> dict:
    """Окружение плюс `.env.aurora.local` (он в .gitignore). Секреты наружу не печатаем.

    `root` — корень проекта; без него файл ищется от текущей папки процесса."""
    env = dict(os.environ)
    env_file = os.path.join(root, ENV_LOCAL) if root else ENV_LOCAL
    if os.path.isfile(env_file):
        for line in open(env_file, encoding="utf-8", errors="ignore"):
            line = line.strip()
            if line and not line.startswith("#") and "=" in line:
                k, v = line.split("=", 1)
                env.setdefault(k.strip(), v.strip().strip('"').strip("'"))
    return env


def read_secret(prefix: str, root: str = "") -> tuple:
    """→ (заголовок Authorization, как назвали способ).

    Имена переменных выводятся из префикса модуля: `CONFLUENCE` → `CONFLUENCE_PAT`,
    `CONFLUENCE_PERSONAL_TOKEN`, `CONFLUENCE_USER` + `CONFLUENCE_PASSWORD`.
    """
    env = read_env(root)
    pat = env.get(f"{prefix}_PAT") or env.get(f"{prefix}_PERSONAL_TOKEN")
    if pat:
        return f"Bearer {pat}", "PAT"
    user, pwd = env.get(f"{prefix}_USER"), env.get(f"{prefix}_PASSWORD")
    if user and pwd:
        return "Basic " + base64.b64encode(f"{user}:{pwd}".encode()).decode(), "basic"
    return "", ""


# --------------------------------------------------------------------- REST

class UnsafeTarget(ValueError):
    """Ключ на этот адрес не уходит: чужой хост, не тот сервер или открытый http."""


def server_pin(prefix: str, env: dict) -> str:
    """Привязка машины: `AURORA_<PREFIX>_SERVER=https://хост` в файле машины. Имя с
    префиксом `AURORA_`, чтобы не спутаться с `JIRA_SERVER` других инструментов Jira."""
    return str(env.get(f"AURORA_{prefix}_SERVER", "") or "").strip() if prefix else ""


def _trusted_path(root: str) -> str:
    return os.path.join(root or ".", ".aurora", "state", "trusted-hosts.json")


def trusted_origin(prefix: str, root: str = "") -> str:
    """Сервер, на котором ключ этого префикса уже сработал (вне git: состояние машины)."""
    try:
        with open(_trusted_path(root), encoding="utf-8") as f:
            got = json.load(f).get(prefix, "")
    except (OSError, ValueError, AttributeError):
        return ""
    return got if isinstance(got, str) else ""


def _store_trusted(prefix: str, value, root: str = "", *, write=None) -> bool:
    """Записать `value` под ключом `prefix` в файл доверенных серверов машины (вне git).
    True — записалось."""
    path = _trusted_path(root)
    try:
        try:
            with open(path, encoding="utf-8") as f:
                data = json.load(f)
        except (OSError, ValueError):
            data = {}
        if not isinstance(data, dict):
            data = {}
        data[prefix] = value
        if write is not None:
            with write(path) as f:
                json.dump(data, f, ensure_ascii=False, indent=1)
            return True
        os.makedirs(os.path.dirname(path), exist_ok=True)
        tmp = path + f".{os.getpid()}.tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=1)
        os.replace(tmp, path)
        return True
    except OSError:
        if write is not None:
            raise
        return False    # не записалось — защиты чуть меньше, синк от этого не страдает


def origin_text(o: tuple) -> str:
    """`схема://хост[:порт]` по `url_origin(...)`: стандартный порт схемы не пишется, адрес
    IPv6 берётся в квадратные скобки (иначе `url_origin` записанную строку не разберёт)."""
    host = f"[{o[1]}]" if ":" in o[1] else o[1]
    return f"{o[0]}://{host}" + ("" if o[2] == {"http": 80, "https": 443}.get(o[0]) else f":{o[2]}")


def remember_origin(prefix: str, base: str, root: str = "") -> None:
    """Первый удачный ответ сервера: запомнить его адрес для ключа этого префикса, чтобы
    подмена `base_url` в общем конфиге потом не увела ключ. Без диалога: смену адреса
    человек принимает строкой `AURORA_<PREFIX>_SERVER` (ADR-026). Свой компьютер и проект
    без `.aurora/` не запоминаются."""
    o = url_origin(base)
    if not prefix or not o or is_loopback_host(o[1]) \
            or not os.path.isdir(os.path.join(root or ".", ".aurora")) \
            or trusted_origin(prefix, root):
        return
    _store_trusted(prefix, origin_text(o), root)


def trusted_hosts(prefix: str, root: str = "") -> list:
    """Хосты, где ключ этого префикса уже сработал (токен обхода сайтов: несколько хостов)."""
    try:
        with open(_trusted_path(root), encoding="utf-8") as f:
            got = json.load(f).get(prefix, [])
    except (OSError, ValueError, AttributeError):
        return []
    return [h for h in got if isinstance(h, str)] if isinstance(got, list) else []


def remember_hosts(prefix: str, hosts, root: str = "", *, write=None) -> bool:
    """Источники (`схема://хост[:порт]`), на которых ключ впервые сработал, — для токена обхода
    сайтов: их может быть несколько, и они запоминаются один раз, целиком. Страница, добавленная
    в общий список позже, на другом хосте или порту токен не получит, пока человек не впишет её
    строкой `AURORA_WEB_TOKEN_HOSTS`. Проект без `.aurora/` не запоминается. True — привязка
    записана этим вызовом."""
    hosts = sorted({str(h).lower() for h in hosts if h})
    if not prefix or not hosts or trusted_hosts(prefix, root) \
            or not os.path.isdir(os.path.join(root or ".", ".aurora")):
        return False
    return _store_trusted(prefix, hosts, root, write=write)


def net_refusal() -> str:
    """Отказ синку по связи (проверка соединений) или пусто. Режим доступа источника — в конфиге проекта: профиль,
    которого сейчас нет (или нет интернета), останавливает синк сразу и называет причину, а не даёт упасть таймаутом
    через минуты. Проверка выключена, модуля нет (старый движок), режим не задан — пусто."""
    try:
        import conn_gate
    except ImportError:
        return ""
    if any(a in ("-h", "--help") for a in sys.argv[1:]):
        return ""                      # справка сети не требует
    try:
        return conn_gate.sync_refusal(os.path.basename(sys.argv[0] or ""), os.getcwd())
    except Exception:  # noqa: BLE001 — связь — подсказка: сбой разбора не останавливает синк
        return ""


IS_WINDOWS = os.name == "nt"        # проверка подменяет: форму ошибок Windows разбирают и на других системах


def path_overflow(e: BaseException, path: str = "") -> bool:
    """Ошибка записи — «путь не помещается в эту систему», а не нет места или прав.

    Linux и macOS отвечают `ENAMETOOLONG`. Windows без длинных путей — по-разному: вызовы Win32 (`makedirs`,
    `remove`) дают «путь не найден» (WinError 3), «неверное имя» (123) или «имя слишком длинно» (206), а `open()` и
    `os.open()` идут через CRT и дают только `errno` — `ENOENT` или `EINVAL` без `winerror`. Эти ответы отличает
    от «нет папки» только длина: папка создаётся до 247 знаков, файл пишется до 259, имя — до 255."""
    import errno
    if not isinstance(e, OSError):
        return False
    winerror = getattr(e, "winerror", None)
    if e.errno == errno.ENAMETOOLONG or winerror == 206:
        return True
    target = path or str(getattr(e, "filename", "") or "")
    if not IS_WINDOWS or not target:
        return False
    if winerror in (3, 123):
        limit = 247
    elif winerror is None and e.errno in (errno.ENOENT, errno.EINVAL):
        limit = 259
    else:
        return False
    return len(os.path.abspath(target)) > limit or any(len(part) > 255 for part in target.replace("\\", "/").split("/"))


def path_probe(path: str) -> bool:
    """True — файл по этому пути на этой системе не создать из-за длины. Проверка до скачивания: вложение,
    которому некуда лечь, не качается впустую на каждом синке. Создаёт и тут же убирает пустой файл (лежащий
    не трогает, ссылку не раскрывает); иная ошибка записи — не повод отказывать: о ней скажет сама запись."""
    if os.path.lexists(path):
        return False                # файл или ссылка (даже висячая) уже лежат: их не открываем и не убираем
    parent = os.path.dirname(path) or "."
    parent_existed = os.path.isdir(parent)
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_BINARY", 0)
    try:
        os.makedirs(parent, exist_ok=True)
        fd = os.open(path, flags, 0o600)
    except FileExistsError:
        return False                # файл или ссылка уже лежат: их не открываем и не убираем, место есть
    except OSError as e:
        return path_overflow(e, path)
    os.close(fd)
    for attempt in range(3):        # Windows: антивирус или индексатор бывают заняты только что созданным файлом
        try:
            os.remove(path)         # убираем только то, что создали сами
            if not parent_existed:
                os.rmdir(parent)
            break
        except OSError:
            if attempt < 2:
                import time
                time.sleep(0.05)
    return False


def loss_limit() -> int:
    """Предел длины пути на этой системе — для сообщения о потерянном файле."""
    try:
        import path_budget as PB
        return PB.LIMITS[PB.current_system()]["path"]
    except Exception:  # noqa: BLE001 — сообщение важнее точности числа
        return 259


def lose_path(lost: list, what: str, full: str, show: int = 5) -> None:
    """Файл не записан из-за длины пути: строка в журнал (первые `show`, дальше — только счёт) и в `lost`.

    Выгрузка идёт дальше: одна длинная страница не должна обрывать весь синк и не должна пропадать молча."""
    lost.append(full)
    if len(lost) <= show:
        print(f"  ! {what}: путь не помещается в этой системе (длина {len(os.path.abspath(full))}, "
              f"предел пути {loss_limit()}, имени 255) — не записано", file=sys.stderr)


def loss_summary(lost: list, what: str = "файлов") -> str:
    """Итог потерь по длине пути одной строкой для сводки синка; пусто — потерь нет."""
    if not lost:
        return ""
    return (f"Длинные пути: не записано {what}: {len(lost)} — путь или имя длиннее предела этой системы "
            f"(пути {loss_limit()}, имени 255). Какие строки конфига тому виной — `kit:paths`; лечится "
            "коротким путём к проекту (на Windows — именем папки проекта или длинными путями Windows)")


def run_main(main) -> int:
    """Запуск `main()` командного скрипта: отказ `UnsafeTarget` — ожидаемая настройка (чужой
    адрес, открытый http), а не сбой: одна строка причины в stderr и код 1, без трейсбека.
    Не хватает связи источнику (проверка соединений) — отказ с точной причиной и код 2 до первого запроса.
    Путь, не помещающийся в систему (папка зеркала не создаётся), — тоже строка, а не трейсбек."""
    try:
        refusal = net_refusal()
        if refusal:
            print(refusal, flush=True)
            return 2
        return main()
    except UnsafeTarget as e:
        print(f"! {e}", file=sys.stderr)
        return 1
    except OSError as e:
        if not path_overflow(e):
            raise
        print(f"! путь не помещается в эту систему: {getattr(e, 'filename', '') or e} — "
              "проверьте длину путей: `kit:paths`", file=sys.stderr)
        return 1


def secret_target(url: str, base: str, prefix: str = "", root: str = "",
                  env: dict | None = None) -> str:
    """Адрес запроса с ключом — или `UnsafeTarget`, если ключ на него отправлять нельзя:
    `base` не совпал с привязкой машины или с сервером, где ключ уже сработал; адрес чужого
    хоста; открытый http. Общая проверка клиента источников и шагов отчётов."""
    env = read_env(root) if env is None else env
    base = base.rstrip("/")
    pin = server_pin(prefix, env)
    if pin and not same_origin(base, pin):
        raise UnsafeTarget(f"адрес сервера в aurora.config.yaml ({base}) не совпадает с "
                           f"AURORA_{prefix}_SERVER из файла машины ({pin}): "
                           "ключ на него не отправляется")
    if prefix and not pin:
        was, o = trusted_origin(prefix, root), url_origin(base)
        if was and o and not is_loopback_host(o[1]) and not same_origin(base, was):
            raise UnsafeTarget(f"адрес сервера изменился: был {was}, в aurora.config.yaml стал "
                               f"{base} — ключ на него не отправляется. Если переезд "
                               f"настоящий, поставьте AURORA_{prefix}_SERVER={base} в файл "
                               "машины (.env.aurora.local)")
    url = url if url.startswith("http") else base + url
    if not same_origin(url, base):
        raise UnsafeTarget(f"адрес {url.split('?', 1)[0]} вне сервера {base}: "
                           "ключ на чужой хост не отправляется")
    why = cleartext_secret_problem(url, allow_cleartext(env))
    if why:
        raise UnsafeTarget(why)
    return url


class FileTooLarge(Exception):
    """Тело ответа больше заданного предела (`RestApi.fetch(max_bytes=…)`)."""


class _NoSpan:
    """Заглушка спана: замер выключен (нет сервиса или tracer), работа идёт как обычно."""

    __slots__ = ("metrics", "status", "reason", "cause", "span_id")

    def __init__(self):
        self.metrics: dict = {}
        self.status = "ok"
        self.reason = ""
        self.cause = ""
        self.span_id = ""


@contextlib.contextmanager
def _safe_span(tracer, service: str, kind: str, name: str, **kw):
    """Граница спана: сломанный замер не меняет результат работы.

    `tracer=None` или пустой `service` — спана нет (старый вызов без инструментации).
    Исключение самого замера при входе и выходе проглатывается; исключение работы
    проходит наружу без изменений.
    """
    cm = span = None
    if tracer is not None and service:
        try:
            cm = tracer.span(kind, name, service=service, **kw)
            span = cm.__enter__()
        except Exception:  # noqa: BLE001 — замер не имеет права ронять запрос
            cm = span = None
    if span is None:
        span = _NoSpan()
    try:
        yield span
    except BaseException:
        info = sys.exc_info()
        if cm is not None:
            try:
                cm.__exit__(*info)
            except Exception:  # noqa: BLE001
                pass
        raise
    else:
        if cm is not None:
            try:
                cm.__exit__(None, None, None)
            except Exception:  # noqa: BLE001
                pass


def _span_ok(span, http_status, size, started) -> None:
    """Отметить успешный лист: код, байты (если лист владеет телом) и время ответа."""
    try:
        span.status = "ok"
        span.reason = ""
        span.metrics["http_status"] = _int_value(http_status)
        if size is not None:
            span.metrics["bytes"] = _int_value(size)
        if started is not None:
            span.metrics["latency_ms"] = round(max(0.0, (time.monotonic() - started) * 1000), 3)
    except Exception:  # noqa: BLE001
        pass


def _span_body(span, size) -> None:
    """Размер прочитанного тела — до разбора: ошибка содержимого не должна терять байты."""
    try:
        span.metrics["bytes"] = _int_value(size)
    except Exception:  # noqa: BLE001
        pass


def _span_fail(span, exc, started, http_status=0, leaf_bytes=False) -> None:
    """Отметить сбойный спан машинными токенами: ни адреса, ни текста исключения."""
    try:
        status, reason, code = _failure(exc)
        span.status = status
        span.reason = reason
        span.metrics["http_status"] = _int_value(code or http_status)
        if leaf_bytes:
            span.metrics.setdefault("bytes", 0)
        if started is not None:
            span.metrics["latency_ms"] = round(max(0.0, (time.monotonic() - started) * 1000), 3)
        span.cause = _cause_of(reason)
    except Exception:  # noqa: BLE001
        pass


def _cause_of(reason: str) -> str:
    """Причина ожидания из замороженного списка контракта; пусто — причину не назвать."""
    return {
        "http_401": "auth", "http_403": "auth", "http_429": "http_429",
        "http_5xx": "http_5xx", "dns": "dns", "tls": "tls", "proxy": "proxy",
        "reset": "network_down", "incomplete": "network_down", "quota": "quota",
    }.get(reason, "")


def _failure(exc) -> tuple:
    """Сбой → (`status`, `reason`, `http_status`) по разделу 4.1 контракта."""
    import errno
    import http.client
    import ssl
    import urllib.error

    if isinstance(exc, FileTooLarge):
        return "error", "body_too_large", 0
    if isinstance(exc, (UnsafeTarget, EgressRefused)):
        return "error", "egress_refused", 0
    if isinstance(exc, urllib.error.HTTPError):
        code = _int_value(getattr(exc, "code", 0))
        if code == 401:
            return "auth", "http_401", code
        if code == 403:
            return "auth", "http_403", code
        if code == 404:
            return "error", "http_404", code
        if code == 410:
            return "error", "http_410", code
        if code == 429:
            return "throttled", "http_429", code
        if 400 <= code < 500:
            return "error", "http_4xx", code
        if 500 <= code < 600:
            return "unavailable", "http_5xx", code
        return "error", "unknown", code
    if isinstance(exc, urllib.error.URLError):
        return _network_failure(getattr(exc, "reason", None))
    if isinstance(exc, http.client.IncompleteRead):
        return "unavailable", "incomplete", 0
    if isinstance(exc, ConnectionResetError):
        return "unavailable", "reset", 0
    if isinstance(exc, TimeoutError):
        return "timeout", "timeout", 0
    if isinstance(exc, ssl.SSLError):
        return "unavailable", "tls", 0
    if isinstance(exc, (json.JSONDecodeError, UnicodeDecodeError)):
        return "error", "content", 0
    if isinstance(exc, OSError):
        if getattr(exc, "errno", None) == errno.ECONNRESET:
            return "unavailable", "reset", 0
        return "unavailable", "unknown", 0
    return "error", "unknown", 0


def _network_failure(reason) -> tuple:
    """Причина сетевого отказа (`URLError.reason`) → машинные токены без текста адреса."""
    import socket
    import ssl

    if isinstance(reason, socket.gaierror):
        return "unavailable", "dns", 0
    if isinstance(reason, (ssl.SSLError, ssl.CertificateError)):
        return "unavailable", "tls", 0
    if isinstance(reason, ConnectionResetError):
        return "unavailable", "reset", 0
    if isinstance(reason, TimeoutError):
        return "timeout", "timeout", 0
    text = str(reason or "").lower()
    if "proxy" in text or "tunnel" in text:
        return "unavailable", "proxy", 0
    if "certificate" in text or "ssl" in text:
        return "unavailable", "tls", 0
    return "unavailable", "unknown", 0


def _response_status(r) -> int:
    """HTTP-код ответа; у подставного ответа без `.status` — 0, а не `AttributeError`."""
    value = 0
    try:
        value = getattr(r, "status", 0)
    except Exception:  # noqa: BLE001
        value = 0
    if not value:
        try:
            value = r.getcode()
        except Exception:  # noqa: BLE001
            value = 0
    return _int_value(value)


def _int_value(value) -> int:
    try:
        return max(0, int(value or 0))
    except (TypeError, ValueError):
        return 0


def _new_tracer():
    """`timing.Tracer()` или None: отсутствие модуля замера не роняет синк."""
    try:
        import timing
        return timing.Tracer()
    except Exception:  # noqa: BLE001
        return None


def _phase_metrics(span, api, pages=None, issues=None) -> None:
    """Итоги фазы: страницы/задачи и суммы по счётчикам клиента, не по листьям."""
    try:
        if pages is not None:
            span.metrics["pages"] = _int_value(pages)
        if issues is not None:
            span.metrics["issues"] = _int_value(issues)
        span.metrics["bytes_total"] = _int_value(getattr(api, "_bytes", 0))
        span.metrics["calls_total"] = _int_value(getattr(api, "_calls", 0))
    except Exception:  # noqa: BLE001
        pass


class RestApi:
    """Минимальный REST-клиент: токен в заголовке, JSON на выходе, свой User-Agent.

    Ничего на сервер источника не ставится, третьих библиотек не нужно — синк должен
    заводиться там, где есть только стандартный Python.

    Токен принадлежит серверу из `base`: абсолютный адрес от сервера (`_links.next`,
    вложение) принимается только с того же хоста, редирект на другой хост уходит без
    `Authorization`, а по открытому `http://` ключ не шлётся (кроме своего компьютера и
    `AURORA_ALLOW_HTTP=1`). Адрес `base` живёт в общем `aurora.config.yaml`, поэтому его
    подмена в общем файле не должна уводить ключ: первый удачный ответ запоминает сервер
    (`.aurora/state/trusted-hosts.json`), и другой `base_url` отклоняется, пока человек не
    принял его строкой `AURORA_<PREFIX>_SERVER=https://хост` в файле машины (она же —
    привязка заранее, до первого запуска).
    """

    agent = "aurora-sync/1.0"
    secret_prefix = ""      # CONFLUENCE / JIRA: по нему ищется привязка и доверенный сервер

    def __init__(self, base: str, auth: str, root: str = "", *,
                 service: str = "", tracer=None):
        self.base, self.auth, self.root = base.rstrip("/"), auth, root
        self._env = None
        self._seen = False
        self.service = service or self._infer_service()
        self.tracer = tracer if tracer is not None else _new_tracer()
        self._calls = 0
        self._bytes = 0

    def _infer_service(self) -> str:
        """Сервис по привязке ключа; пусто — спаны не пишутся (старый вызов без инструментации)."""
        prefix = str(getattr(self, "secret_prefix", "") or "")
        return {"CONFLUENCE": "confluence", "JIRA": "jira"}.get(prefix, "")

    def _count_call(self) -> None:
        self._calls = _int_value(getattr(self, "_calls", 0)) + 1

    def _count_bytes(self, size) -> None:
        self._bytes = _int_value(getattr(self, "_bytes", 0)) + _int_value(size)

    def _url(self, path: str) -> str:
        """Полный адрес запроса — или `UnsafeTarget`, если ключ на него отправлять нельзя."""
        if not self.auth:
            return path if path.startswith("http") else self.base + path
        if self._env is None:       # файл читаем один раз: запросов в синке тысячи
            self._env = read_env(self.root)
        return secret_target(path, self.base, self.secret_prefix, self.root, self._env)

    def _ok(self) -> None:
        """Сервер ответил на запрос с ключом: запомнить его (один раз за жизнь клиента)."""
        if self.auth and not self._seen:
            self._seen = True
            if not server_pin(self.secret_prefix, self._env or {}):
                remember_origin(self.secret_prefix, self.base, self.root)

    def get(self, path: str) -> dict:
        self._count_call()
        started = time.monotonic()
        with _safe_span(getattr(self, "tracer", None), getattr(self, "service", ""),
                        "call", "http.get", operation="get") as sp:
            try:
                req = urllib.request.Request(self._url(path), headers={
                    "Authorization": self.auth, "Accept": "application/json",
                    "User-Agent": self.agent})
                with safe_urlopen(req, timeout=60) as r:
                    status = _response_status(r)
                    self._ok()
                    raw = r.read()
                    self._count_bytes(len(raw))
                    _span_body(sp, len(raw))
                    data = json.loads(raw)
                    _span_ok(sp, status, len(raw), started)
                    return data
            except BaseException as e:
                _span_fail(sp, e, started, leaf_bytes=True)
                raise

    def fetch(self, url: str, max_bytes: int | None = None) -> bytes:
        """Сырое тело по адресу: вложения (схемы, диаграммы) — не JSON.

        `max_bytes` — предел размера: сервер объявил больше — отказ до чтения тела, иначе
        читается на байт больше предела, и превышение даёт `FileTooLarge`. Без аргумента
        читается всё, как раньше."""
        self._count_call()
        started = time.monotonic()
        status = 0
        with _safe_span(getattr(self, "tracer", None), getattr(self, "service", ""),
                        "call", "http.fetch", operation="fetch") as sp:
            try:
                req = urllib.request.Request(self._url(url), headers={"Authorization": self.auth,
                                                                      "User-Agent": self.agent})
                with safe_urlopen(req, timeout=120) as r:
                    status = _response_status(r)
                    self._ok()
                    if max_bytes is None:
                        data = r.read()
                    else:
                        try:
                            declared = int(r.headers.get("Content-Length") or 0)
                        except (TypeError, ValueError, AttributeError):
                            declared = 0
                        if declared > max_bytes:
                            raise FileTooLarge("файл больше предела")
                        data = r.read(max_bytes + 1)
                        if len(data) > max_bytes:
                            self._count_bytes(len(data))
                            raise FileTooLarge("файл больше предела")
                    self._count_bytes(len(data))
                    _span_body(sp, len(data))
                    _span_ok(sp, status, len(data), started)
                    return data
            except BaseException as e:
                _span_fail(sp, e, started, http_status=status, leaf_bytes=True)
                raise

    def send(self, method: str, path: str, body=None, files: dict | None = None,
             timeout: float = 30, tries: int = 3):
        """Запись в источник: POST/PUT с JSON или файлом (multipart). → ответ JSON или {}.

        Повторяем только то, что лечится ожиданием: обрыв сети, 5xx и 429 — до трёх раз с
        растущей паузой. Внятный отказ сервера (400, 403, 404) повтором не лечится и
        уходит вызывающему как есть, с телом ответа: в нём причина.
        """
        import urllib.error
        self._count_call()
        started = time.monotonic()
        attempts = 0
        tracer, service = getattr(self, "tracer", None), getattr(self, "service", "")
        with _safe_span(tracer, service, "call", "http.send", operation="send") as call:
            try:
                url = self._url(path)
                headers = {"Authorization": self.auth, "Accept": "application/json",
                           "User-Agent": self.agent}
                if files:
                    # Jira Server принимает вложение только с этим заголовком (защита от XSRF).
                    boundary = "aurora" + os.urandom(12).hex()
                    parts = []
                    for name, (filename, content) in files.items():
                        parts.append(f"--{boundary}\r\nContent-Disposition: form-data; name=\"{name}\"; "
                                     f"filename*=UTF-8''{urllib.parse.quote(filename)}\r\n"
                                     f"Content-Type: application/octet-stream\r\n\r\n".encode("utf-8")
                                     + content + b"\r\n")
                    data = b"".join(parts) + f"--{boundary}--\r\n".encode()
                    headers.update({"Content-Type": f"multipart/form-data; boundary={boundary}",
                                    "X-Atlassian-Token": "no-check"})
                else:
                    data = json.dumps(body if body is not None else {},
                                      ensure_ascii=False).encode("utf-8")
                    headers["Content-Type"] = "application/json"
                last = None
                for attempt in range(tries):
                    attempts += 1
                    att_started = time.monotonic()
                    att_status = 0
                    try:
                        with _safe_span(tracer, service, "attempt", "http.send",
                                        operation="send", attempt=attempt + 1) as att:
                            try:
                                req = urllib.request.Request(url, data=data, method=method,
                                                             headers=headers)
                                with safe_urlopen(req, timeout=timeout) as r:
                                    att_status = _response_status(r)
                                    self._ok()
                                    raw = r.read()
                                    self._count_bytes(len(raw))
                                    _span_body(att, len(raw))
                                    result = json.loads(raw) if raw.strip() else {}
                                _span_ok(att, att_status, len(raw), att_started)
                                _span_ok(call, att_status, None, started)
                                call.metrics["retries"] = max(0, attempts - 1)
                                return result
                            except BaseException as e:
                                _span_fail(att, e, att_started, http_status=att_status,
                                           leaf_bytes=True)
                                raise
                    except urllib.error.HTTPError as e:
                        if e.code not in (429, 500, 502, 503, 504) or attempt == tries - 1:
                            raise
                        last = e
                    except (urllib.error.URLError, TimeoutError, OSError) as e:
                        if attempt == tries - 1:
                            raise
                        last = e
                    time.sleep(2 ** attempt)
                raise last  # pragma: no cover — цикл выше всегда возвращает или бросает
            except BaseException as e:
                _span_fail(call, e, started)
                call.metrics["retries"] = max(0, attempts - 1)
                raise


# ------------------------------------------------------------------ зеркало

# Папка со схемами страницы: `<имя страницы>_assets/…` — содержимое зеркала, но не запись
# состояния. Совпадает и в корне, и на любой глубине.
ASSET_DIR_RE = re.compile(r"(^|/)[^/]+_assets/")


def nfc(path: str) -> str:
    """Пути в единую нормализацию Unicode.

    macOS отдаёт имена файлов в NFD («и» + диакритика раздельно), а состояние синка
    писалось откуда придётся — одна и та же страница выглядит и как пропавшая, и как
    лишняя одновременно. Сравнивать пути без нормализации на macOS нельзя.
    """
    return unicodedata.normalize("NFC", path)


class Mirror:
    """Папка зеркала: где лежит, как пишется состояние, что в ней лишнее.

    Наследники (`WikiMirror`, `BoardMirror`) задают схему состояния и раскладку
    файлов. Как наливается содержимое — дело модуля источника.
    """

    state_name = ""      # имя файла состояния рядом с зеркалом
    banner = ""          # комментарий в шапке файла состояния
    count_label = ""     # что считаем: Pages, Issues…
    columns: tuple = ()  # колонки таблицы состояния
    flat = False         # плоское зеркало (файл на запись) или дерево
    private_dir_prefixes: tuple = ()

    def __init__(self, out: str):
        self.out = out.rstrip("/")

    @property
    def state_path(self) -> str:
        return os.path.join(self.out, self.state_name)

    def state_rows(self) -> list:
        """Строки таблицы состояния (без шапки). Реализует наследник."""
        raise NotImplementedError

    def write_state(self) -> None:
        rows = self.state_rows()
        head = [f"<!-- {self.banner} -->",
                f"**Sync Date:** {TODAY}",
                f"**{self.count_label}:** {len(rows)}",
                "",
                "| " + " | ".join(self.columns) + " |",
                "|" + "---|" * len(self.columns)]
        os.makedirs(self.out, exist_ok=True)
        with open(self.state_path, "w", encoding="utf-8") as f:
            f.write("\n".join(head + rows) + "\n")

    def state_cells(self) -> list:
        """Разобранные строки состояния: список списков ячеек (шапка и разделитель отброшены)."""
        out = []
        if not os.path.isfile(self.state_path):
            return out
        for line in open(self.state_path, encoding="utf-8", errors="ignore"):
            line = line.rstrip("\n")
            if not line.startswith("|") or line.startswith("|---"):
                continue
            cells = [c.strip() for c in line.strip().strip("|").split("|")]
            if cells and cells != [c.strip() for c in self.columns]:
                out.append(cells)
        return out

    def disk_rels(self, only_md: bool = True) -> list:
        """Файлы зеркала (кроме служебных) относительными путями.

        `only_md=False` возвращает и всё прочее: `.md_COLLISION`, `.bak`, копии от прежних
        синк-скиллов. Зеркало — машинная выгрузка, и файл в нём, за которым не стоит
        страница, — мусор по определению. Пока чистка смотрела только на `.md`, такой
        мусор был невидим и для `--prune`, и для аудита: папка с шестью `.md_COLLISION`
        пережила и `--force`, и `--prune`, и читалась человеком как дубль каталога."""
        out = []
        if not os.path.isdir(self.out):
            return out
        if self.flat:
            names = [f for f in os.listdir(self.out) if os.path.isfile(os.path.join(self.out, f))]
            pairs = [(f, f) for f in names]
        else:
            pairs = []
            for dirpath, dirs, files in os.walk(self.out):
                if self.private_dir_prefixes:
                    dirs[:] = [d for d in dirs if not d.startswith(self.private_dir_prefixes)]
                for f in files:
                    rel = os.path.relpath(os.path.join(dirpath, f), self.out).replace("\\", "/")
                    pairs.append((f, rel))
        for name, rel in pairs:
            if name.startswith(".") or name == self.state_name or SERVICE_RE.search(name):
                continue      # служебное синка и точечные файлы ОС трогать не наше дело
            if name.endswith(".md") or not only_md:
                out.append(rel)
        return sorted(out)

    def extra_files(self, known) -> list:
        """Файлы зеркала, за которыми в состоянии синка ничего не стоит.

        Так в зеркале остаются следы прежних выгрузок: та же задача под старым именем
        читается как живая, хотя давно не обновляется. Различие только в регистре или
        в нормализации Unicode — не повод: это тот же файл, и удалять его нельзя.
        """
        known_n = {nfc(k) for k in known}
        known_ci = {k.casefold() for k in known_n}
        out = []
        for rel in self.disk_rels(only_md=False):
            # Схемы страницы лежат рядом с ней в `<страница>_assets/`. В состоянии синка
            # их нет — там страницы, — но зеркалу они принадлежат: без этого правила
            # чистка сносила ровно то, что синк только что скачал. Принадлежат, пока есть
            # сама страница: схемы страницы, которой в состоянии нет, — след прежней
            # раскладки. PRJ-B 29.09.2026: папка прежней раскладки от 12.08 держала три
            # `_assets/` без единой страницы, и путь одного из них в 205 знаков doctor
            # звал на починку, а ни синк, ни аудит, ни `kb_names` его не видели.
            n = nfc(rel)
            if n in known_n or n.casefold() in known_ci:
                continue      # запись состояния — страница, даже если лежит в `X_assets/`
            m = ASSET_DIR_RE.search(rel)
            if m:
                page = rel[:m.end() - len("_assets/")]
                owners = {nfc(page + ".md"), nfc(page + "/index.md")}
                if owners & known_n or {o.casefold() for o in owners} & known_ci:
                    continue
                out.append(rel)
                continue
            out.append(rel)
        return sorted(out)

    def prune(self, rels, keep=()) -> int:
        """Удалить перечисленное, кроме `keep`. → сколько удалено."""
        gone = 0
        for rel in rels:
            if rel in keep:
                continue
            try:
                os.remove(os.path.join(self.out, rel))
                gone += 1
            except OSError as e:
                print(f"  ! не удалить {rel}: {e}", file=sys.stderr)
        return gone


class WikiMirror(Mirror):
    """Дерево страниц: папки по иерархии, `index.md` у страницы с детьми."""

    state_name = "sync_state.md"
    count_label = "Pages"
    columns = ("#", "Page ID", "Title", "Local Path", "Status")

    def __init__(self, out: str):
        super().__init__(out)
        self.records: list = []   # (page_id, rel, title, статус)
        self.recased: list = []   # папки, которым выправили регистр

    def state_rows(self) -> list:
        return [f"| {i} | {pid} | {title.replace('|', '/')} | {rel} | {status} |"
                for i, (pid, rel, title, status)
                in enumerate(sorted(self.records, key=lambda r: r[1]), 1)]

    def keep_unvisited(self) -> int:
        """Страницы прежнего состояния, до которых обход не дошёл, — остаются. → сколько.

        Обход с ошибками связи доходит не до всех веток: у PRJ-A 28.09.2026 из 1068 страниц
        обошлось 229 (таймауты сервера). Состояние же писалось по обойдённым, и 839 страниц
        выпадали из него — база считала их чужими зеркалу, а маршрут закоммитил бы это.
        Страница, чей файл на месте и до которой просто не дошли, остаётся прежней записью.
        """
        seen = {str(r[0]) for r in self.records}
        kept = 0
        for cells in self.state_cells():
            if len(cells) < 5 or not cells[1].isdigit() or cells[1] in seen:
                continue
            pid, title, rel, status = cells[1], cells[2], cells[3], cells[4]
            if os.path.isfile(os.path.join(self.out, rel)):
                self.records.append((pid, rel, title, status))
                seen.add(pid)
                kept += 1
        return kept

    def align_case(self, rel: str) -> None:
        """Привести регистр папок зеркала к тому, что сейчас в заголовках страниц.

        Страницу переименовали «Core_аналитический» → «Core_Аналитический». На macOS и
        Windows файловая система к регистру нечувствительна: запись по новому пути молча
        попадает в старую папку. Дальше состояние синка говорит одно, диск показывает
        другое, аудит считает это потерей страницы, а `--prune` норовит удалить только что
        записанный файл. Чиним в одном месте: перед записью выравниваем регистр
        каталогов — переименование сработает и там, где регистр не различают.
        """
        cur = self.out
        for part in os.path.dirname(rel).split("/"):
            if not part:
                continue
            want = os.path.join(cur, part)
            if not os.path.isdir(cur):
                return
            same = next((n for n in os.listdir(cur)
                         if n != part and n.casefold() == part.casefold()), None)
            if same:
                try:
                    os.rename(os.path.join(cur, same), want)
                    self.recased.append(f"{same} → {part}")
                except OSError as e:
                    print(f"  ! регистр папки не поправить: {same} → {part}: {e}", file=sys.stderr)
            cur = want


class BoardMirror(Mirror):
    """Плоская доска: файл на задачу, состояние копится между прогонами."""

    state_name = "update_log.md"
    count_label = "Issues"
    columns = ("Issue Key", "Updated", "Status", "Local Path")
    flat = True
    key_re = re.compile(r"^[A-Z][A-Z0-9]+-\d+$")

    def __init__(self, out: str):
        super().__init__(out)
        self.rows: list = []      # (ключ, updated, статус, путь) — то, что выгрузили сейчас
        self.merged: dict = {}    # ключ → строка состояния после слияния с прошлым

    def previous(self) -> dict:
        """{ключ: (ключ, updated, статус, путь)} из прошлого прогона."""
        prev = {}
        for cells in self.state_cells():
            if len(cells) >= 4 and self.key_re.match(cells[0]):
                prev[cells[0]] = (cells[0], cells[1], cells[2], cells[3])
        return prev

    def state_rows(self) -> list:
        return [f"| {key} | {updated} | {status} | {path} |"
                for key, updated, status, path in sorted(self.merged.values())]

    def write_state(self) -> dict:
        """Слить с прежним состоянием: прогон по узкому запросу не должен терять остальное."""
        merged = self.previous()
        for key, updated, status, rel in self.rows:
            merged[key] = (key, updated, status, rel)
        # осиротевшие записи (файла нет) в состоянии не держим
        self.merged = {k: v for k, v in merged.items()
                       if os.path.isfile(os.path.join(self.out, v[3]))}
        super().write_state()
        return self.merged


class SiteMirror(Mirror):
    """Зеркало-дерево web-страниц: папка страницы, `index.md`, `_files` и дети.

    Состояние — общий журнал `update_log.md` (ADR-069: это отчёт, а не локальное
    состояние). Единица учёта — папка с `index.md`; вложения и `manifest.json` ей
    принадлежат и сиротами не считаются. Шапка читается только через `file_head`
    и `real_inside`: ссылка наружу страницей не становится.
    """

    state_name = "update_log.md"
    count_label = "Pages"
    columns = ("#", "ID", "URL", "Query", "Trusted", "Depth", "Parent", "Local Path", "Status")
    flat = False
    private_dir_prefixes = (WEB_PRUNE_QUARANTINE,)

    def __init__(self, out: str):
        super().__init__(out)
        self.rows: list = []          # словари: id, url, query, trusted, depth, parent, rel, status
        self.merged: dict = {}        # id/path -> строка после слияния с прошлым журналом
        self._tree = None
        self._scan_root_id = self._scan_assets_id = None
        self._scan_ancestors = []
        self._scan_leaves = {}

    # ---------------------------------------------------------------- дерево
    def page_dirs(self) -> list:
        """Папки страниц: каталог, в котором лежит `index.md` (включая вложенные)."""
        out = []
        if not os.path.isdir(self.out):
            return out
        for dirpath, dirs, files in os.walk(self.out):
            dirs[:] = sorted(d for d in dirs
                             if d != "_files" and not d.startswith("."))
            if "index.md" in files:
                rel = os.path.relpath(dirpath, os.path.abspath(self.out)).replace("\\", "/")
                out.append("" if rel == "." else rel)
        return sorted(out)

    def _matches_entry(self, folder, entry, canonical):
        """Не склеивать отдельные имена по регистру: решение принимает сам том."""
        if entry.name == canonical:
            return True
        if (entry.name.isascii() and entry.name.lower() != canonical
                and getattr(entry, "short", "").lower() != canonical):
            return False
        return self._same_entry(folder, entry.name, canonical)

    @staticmethod
    def _win_scan_path(folder):
        path = os.path.normpath(folder)
        if path.startswith("\\\\?\\"):
            return path
        if path.startswith("\\\\"):
            return "\\\\?\\UNC\\" + path[2:]
        return "\\\\?\\" + path

    @staticmethod
    def _leaf_stat(folder, parent, name):
        if os.name == "nt":
            # WinFS держит всю цепочку каталогов без SHARE_DELETE.
            return os.lstat(os.path.join(SiteMirror._win_scan_path(folder), name))
        return os.lstat(name, dir_fd=parent)

    @staticmethod
    def _darwin_link_id(parent, name):
        """Имя записи APFS, а не общий для всех её жёстких ссылок inode."""
        import ctypes as C
        import struct

        # sys/attr.h: ATTR_BIT_MAP_COUNT=5, ATTR_CMNEXT_LINKID=0x10.
        attrs = struct.pack("=HHIIIII", 5, 0, 0, 0, 0, 0, 0x10)
        result = C.create_string_buffer(12)
        get = C.CDLL(None, use_errno=True).getattrlistat
        # FSOPT_NOFOLLOW | FSOPT_ATTR_CMN_EXTENDED. Возвращает длину и uint64_t.
        if get(parent, os.fsencode(name), attrs, result, C.c_size_t(len(result)), C.c_ulong(0x21)):
            err = C.get_errno()
            raise OSError(err, os.strerror(err), name)
        size, link_id = struct.unpack("=IQ", result.raw)
        if size != len(result) or not link_id:
            raise OSError(f"не подтверждён идентификатор имени {name}")
        return link_id

    def _same_entry(self, folder, name, canonical):
        with self._diagnostic_directory(folder) as parent:
            listed = self._leaf_stat(folder, parent, name)
            try:
                other = self._leaf_stat(folder, parent, canonical)
            except FileNotFoundError:
                return False
            if not os.path.samestat(listed, other):
                return False
            if sys.platform == "darwin" and other.st_nlink > 1 and not stat.S_ISDIR(other.st_mode):
                return self._darwin_link_id(parent, name) == self._darwin_link_id(parent, canonical)
            return True

    def _check_page_barrier(self, folder, parent):
        try:
            self._leaf_stat(folder, parent, WEB_PUBLICATION_PENDING)
        except FileNotFoundError:
            return
        raise OSError("незавершённая публикация")

    def _directory_identity(self, handle, expected, *, root=False):
        if os.name == "nt":
            actual = self._diag_win.identity(handle)
            match = expected is None or self._diag_win.stat_identity_matches(handle, actual, expected)
        else:
            info = os.fstat(handle)
            actual = info.st_dev, info.st_ino
            match = expected is None or expected == actual
        if not match:
            raise OSError("изменился каталог зеркала")
        if root:
            self._scan_root_id = actual

    def _listed_directory(self, folder, entry):
        if os.name == "nt":
            info = os.lstat(os.path.join(self._win_scan_path(folder), entry.name))
            if not entry.file_id or entry.file_id != (info.st_ino & 0xffffffffffffffff):
                raise OSError(f"заменена запись каталога {entry.name}")
        else:
            info = entry.stat(follow_symlinks=False)
            if entry.inode() != info.st_ino:
                raise OSError(f"заменена запись каталога {entry.name}")
        if not stat.S_ISDIR(info.st_mode):
            raise OSError(f"изменился каталог {entry.name}")
        return info.st_dev, info.st_ino

    @contextlib.contextmanager
    def _diagnostic_directory(self, folder):
        """Проверяем каждый компонент при входе, не только при перечислении родителя."""
        rel = os.path.relpath(folder, os.path.abspath(self.out))
        parts = [] if rel == "." else rel.split(os.sep)
        if parts and parts[0] == "..":
            raise OSError(f"каталог вне зеркала: {folder}")
        def expected(depth):
            if depth < len(self._scan_ancestors):
                return self._scan_ancestors[depth]
            if depth == len(self._scan_ancestors) and parts[depth] == ASSET_DIR_NAME:
                return self._scan_assets_id
            raise OSError("нет подтверждённого родительского каталога")

        if os.name == "nt":
            # WinFS открывает саму reparse-точку и отказывает, если это не обычный
            # каталог. До конца перечисления все предки открыты без SHARE_DELETE.
            if not hasattr(self, "_diag_win"):
                from web_winfs import WinFS
                self._diag_win = WinFS()
            with contextlib.ExitStack() as held:
                drive, tail = os.path.splitdrive(self._win_scan_path(os.path.abspath(self.out)))
                cur = drive + os.sep
                handle = held.enter_context(self._diag_win.directory(cur))
                for component in tail.split(os.sep):
                    if component:
                        cur = os.path.join(cur, component)
                        handle = held.enter_context(self._diag_win.directory(cur))
                self._directory_identity(handle, self._scan_root_id, root=True)
                for depth, name in enumerate(parts):
                    cur = os.path.join(cur, name)
                    handle = held.enter_context(self._diag_win.directory(cur))
                    self._directory_identity(handle, expected(depth))
                yield handle
            return

        flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
        fd = os.open(self.out, flags)
        try:
            self._directory_identity(fd, self._scan_root_id, root=True)
            for depth, name in enumerate(parts):
                parent = fd
                fd = os.open(name, flags, dir_fd=parent)
                os.close(parent)
                self._directory_identity(fd, expected(depth))
            yield fd
        finally:
            os.close(fd)

    class _WinEntry:
        __slots__ = ("name", "short", "file_id", "attributes", "changed")

        def __init__(self, name, short, file_id, attributes, changed):
            self.changed = changed
            self.name, self.short, self.file_id, self.attributes = name, short, file_id, attributes

        def is_dir(self, *, follow_symlinks):
            if not follow_symlinks and self.attributes & stat.FILE_ATTRIBUTE_REPARSE_POINT:
                return False
            return bool(self.attributes & stat.FILE_ATTRIBUTE_DIRECTORY)

        def is_file(self, *, follow_symlinks):
            if not follow_symlinks and self.attributes & stat.FILE_ATTRIBUTE_REPARSE_POINT:
                return False
            return not (self.attributes & stat.FILE_ATTRIBUTE_DIRECTORY)

    @classmethod
    def _win_records(cls, data):
        """FILE_ID_BOTH_DIR_INFO: ID и оба имени взяты из одной записи NTFS."""
        import struct

        pos = 0
        while True:
            if pos + 104 > len(data):
                raise OSError("оборванная запись каталога Windows")
            step, attrs, size, short_size, file_id = struct.unpack_from("<I52xII4xB27xQ", data, pos)
            end = pos + 104 + size
            if (not size or size % 2 or end > len(data) or short_size > 24 or short_size % 2
                    or step and (step % 8 or pos + step < end)):
                raise OSError("повреждённая запись каталога Windows")
            name = data[pos + 104:end].decode("utf-16-le", "surrogatepass")
            if name not in (".", ".."):
                short = data[pos + 70:pos + 70 + short_size].decode("utf-16-le", "surrogatepass")
                changed, = struct.unpack_from("<q", data, pos + 32)
                yield cls._WinEntry(name, short, file_id, attrs, changed)
            if not step:
                return
            pos += step

    def _win_entries(self, handle):
        import ctypes as C

        data = C.create_string_buffer(65536)
        kind = 11  # FileIdBothDirectoryRestartInfo
        while self._diag_win._query(handle, kind, data, len(data)):
            yield from self._win_records(data)
            kind = 10  # FileIdBothDirectoryInfo
        code = self._diag_win._last_error()
        if code != 18:  # ERROR_NO_MORE_FILES
            raise self._diag_win._error("FileIdBothDirectoryInfo", code)

    @contextlib.contextmanager
    def _scan_directory(self, folder):
        with self._diagnostic_directory(folder) as handle:
            # На Windows DirEntry.inode() сам повторяет поиск по имени. Сверяем
            # версию открытого родителя до и после получения всех дочерних ID.
            def version():
                if os.name == "nt":
                    return self._diag_win.change_time(handle)
                return os.fstat(handle).st_ctime_ns

            before = version()
            if os.name == "nt":
                yield self._win_entries(handle)
            else:
                with os.scandir(handle) as entries:
                    yield entries
            if version() != before:
                raise OSError(f"каталог изменён во время перечисления: {folder}")

    @staticmethod
    def _leaf_version(info):
        return info.st_ino, info.st_ctime_ns

    @contextlib.contextmanager
    def _diagnostic_file(self, rel):
        """Открываем только лист относительно защищённого каталога, без повторного разрешения пути."""
        folder, name = os.path.split(os.path.join(os.path.abspath(self.out), rel))
        _, listed = self._scan_leaves.get(name, (None, None))
        if not listed or not listed[0]:
            raise OSError(f"нет подтверждённой записи: {rel}")
        with self._diagnostic_directory(folder) as parent:
            if os.name == "nt":
                from web_winfs import FILE_GENERIC_READ
                handle = self._diag_win.open_at(parent, name, FILE_GENERIC_READ)
                try:
                    _, file_id = self._diag_win.identity(handle, directory=False)
                    if (file_id & 0xffffffffffffffff, self._diag_win.change_time(handle)) != listed:
                        raise OSError(f"заменён файл: {rel}")
                    fd = self._diag_win.adopt(handle, os.O_RDONLY)
                except BaseException:
                    self._diag_win.close(handle)
                    raise
            else:
                before = self._leaf_stat(folder, parent, name)
                if not stat.S_ISREG(before.st_mode):
                    raise OSError(f"не обычный файл: {rel}")
                if self._leaf_version(before) != listed:
                    raise OSError(f"заменён файл: {rel}")
                # Darwin не имеет O_REGULAR. На APFS открываем уже проверенный
                # объект по ID тома и файла, а не имя возможной подмены. Если
                # файловая система не разрешает такой доступ, обход неполный.
                flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_NOCTTY
                if sys.platform == "darwin":
                    fd = os.open(f"/.vol/{before.st_dev}/{before.st_ino}", flags)
                else:
                    fd = os.open(name, flags, dir_fd=parent)
            try:
                info = os.fstat(fd)
                if sys.platform == "darwin":
                    named = self._leaf_stat(folder, parent, name)
                    if not os.path.samestat(before, info) or not os.path.samestat(info, named):
                        raise OSError(f"заменён файл: {rel}")
                if not stat.S_ISREG(info.st_mode) or (os.name != "nt" and self._leaf_version(info) != listed):
                    raise OSError(f"не обычный файл: {rel}")
                if name == "index.md":
                    self._check_page_barrier(folder, parent)
                yield fd
                current = ((listed[0], self._diag_win.fd_change_time(fd)) if os.name == "nt"
                           else self._leaf_version(os.fstat(fd)))
                if current != listed:
                    raise OSError(f"файл изменился во время чтения: {rel}")
                if name == "index.md":
                    self._check_page_barrier(folder, parent)
            finally:
                os.close(fd)

    def _scan_entries(self, folder, *, check_barrier=False):
        leaf = "index.md" if check_barrier else "manifest.json"
        self._scan_leaves.pop(leaf, None)
        marker_alias = None
        page = False
        with self._scan_directory(folder) as entries:
            for entry in entries:
                if check_barrier:
                    if entry.name == WEB_PUBLICATION_PENDING:
                        # web_recovery_path: точное имя блокирует и каталог без страницы.
                        raise OSError(f"незавершённая публикация: {entry.name}")
                    if self._matches_entry(folder, entry, WEB_PUBLICATION_PENDING):
                        marker_alias = entry.name
                linked = (entry.attributes & stat.FILE_ATTRIBUTE_REPARSE_POINT
                          if os.name == "nt" else entry.is_symlink())
                if self._matches_entry(folder, entry, leaf):
                    if entry.name == leaf or leaf not in self._scan_leaves:
                        if os.name == "nt":
                            version = entry.file_id, entry.changed
                            regular = not (entry.attributes & (stat.FILE_ATTRIBUTE_DIRECTORY | stat.FILE_ATTRIBUTE_DEVICE))
                        else:
                            info = entry.stat(follow_symlinks=False)
                            regular = stat.S_ISREG(info.st_mode)
                            version = self._leaf_version(info)
                            if version[0] != entry.inode():
                                raise OSError(f"заменён файл: {entry.name}")
                        self._scan_leaves[leaf] = entry.name, version
                        page = check_barrier and not linked and regular
                elif linked:
                    continue
                yield entry
            # web_page_blocked проверяет наличие по физическому имени,
            # но только у страницы. Порядок записей каталога произволен.
            if marker_alias and page:
                raise OSError(f"незавершённая публикация: {marker_alias}")

    def _canonical_name(self, folder, names, canonical):
        """Выбор имени сделан при перечислении. Исчезновение не отменяет обязательное чтение."""
        observed = self._scan_leaves.get(canonical)
        if observed:
            name, _ = observed
            if name not in names:
                raise OSError(f"потеряна запись {name}")
            if name != canonical:
                names[names.index(name)] = canonical
        else:
            # На чувствительном томе отдельное имя в другом регистре — обычный файл.
            for name in names:
                if name.lower() == canonical:
                    with self._diagnostic_directory(folder) as parent:
                        self._leaf_stat(folder, parent, name)

    def iter_scan_folders(self, *, recovery_only=False):
        """Диагностика: каталог, файлы и наличие настоящего `_files` либо ошибка.

        Сортируем имена одного каталога. Ошибку отдаём на её месте, до следующей
        папки: на недоступном дереве не собирается список всех отказов.
        """
        root = os.path.abspath(self.out)
        # Один кадр на предка. Полный путь собираем лишь при входе в каталог,
        # а не для всех ещё не посещённых соседей широкой ветки.
        stack = [("", [("", None)])]
        while stack:
            parent, pending = stack[-1]
            name, identity = pending.pop()
            depth = parent.count("/") + 1 if parent else 0
            del self._scan_ancestors[depth:]
            if identity is not None:
                self._scan_ancestors.append(identity)
            self._scan_assets_id = None
            if not pending:
                stack.pop()
            rel = f"{parent}/{name}" if parent else name
            names, children = [], []
            assets = False
            try:
                folder = os.path.join(root, rel) if rel else root
                for entry in self._scan_entries(folder, check_barrier=True):
                    name = entry.name
                    if recovery_only:
                        # Как в web_recovery_path: никакой классификации
                        # страниц и вложений. Даже index.md может стать
                        # каталогом после основного прохода.
                        if (not name.startswith(".") and name != ASSET_DIR_NAME
                                and entry.is_dir(follow_symlinks=False)):
                            children.append((name, self._listed_directory(folder, entry)))
                    elif self._scan_leaves.get("index.md", (None,))[0] == name:
                        names.append(name)
                    elif name.startswith("."):
                        continue
                    elif entry.is_dir(follow_symlinks=False):
                        if self._matches_entry(folder, entry, ASSET_DIR_NAME):
                            assets = True
                            self._scan_assets_id = self._listed_directory(folder, entry)
                        else:
                            children.append((name, self._listed_directory(folder, entry)))
                    elif entry.is_file(follow_symlinks=False):
                        names.append(name)
                if names:
                    self._canonical_name(folder, names, "index.md")
            except OSError as exc:
                yield rel, (), False, exc
                continue
            names.sort()
            yield rel, names, assets, None
            if children:
                children.sort(reverse=True)
                stack.append((rel, children))

    def page_record(self, page_dir, *, diagnostic=False):
        """Запись одной страницы из шапки `index.md`; `None`, если файл вне зеркала.

        Одна запись, а не всё дерево: потоковому обходу (`diagnose_tree`) незачем
        держать в памяти записи всех страниц сразу. `load_tree` собирает из них
        словарь, поэтому форма записи здесь одна, а не две параллельных копии.
        Повреждённая шапка — запись без id.

        Чужой файл вне зеркала и ссылку наружу не читаем: граница — `real_inside`.
        `status: incomplete` остаётся в дереве: журнал и merge её видят, база — нет
        (проверку статуса делают `build_plan`/`kb_trust`/`sync_audit`).
        """
        from aurora_common import file_head, head_scalar, head_trust, real_inside, web_page_blocked
        # При диагностике граница — каталог с удерживаемым дескриптором.
        rel = (page_dir + "/index.md") if page_dir else "index.md"
        if diagnostic:
            blocked = False
            # Общий head_text превращает ошибку чтения в пустую шапку.
            # Для диагностики сохраняем его окно и хвост, но передаём OSError
            # вызывающему коду. Дескриптор остаётся у _diagnostic_file.
            from aurora_common import file_head_text
            with self._diagnostic_file(rel) as fd, \
                    open(fd, encoding="utf-8", errors="ignore", closefd=False) as stream:
                text = stream.read(4000)
                if text.startswith("---"):
                    end = text.find("\n---", 3)
                    if end == -1:
                        text += stream.read(262144 - 4000)
                        end = text.find("\n---", 3)
                    if end != -1 and len(text) - end < 600:
                        text += stream.read(600)
                head, state = file_head_text(text)
        else:
            full = real_inside(self.out, "./" + rel if os.sep == "/" and rel.startswith("\\") else rel)
            if not full:
                return None
            blocked = web_page_blocked(full)
            head, state = (None, "blocked") if blocked else file_head(full)
            if not blocked and web_page_blocked(full):
                head, state, blocked = None, "blocked", True
        head = head or ""
        pid = head_scalar(head, "id") or ""
        url = (head_scalar(head, "url") or "").split(" ")[0]
        return {
            "id": pid,
            "rel": (page_dir + "/index.md") if page_dir else "index.md",
            "dir": page_dir,
            "url": url,
            "query": (head_scalar(head, "query_sha256") or
                      head_scalar(head, "requested_query_sha256") or
                      head_scalar(head, "seed_query_sha256") or ""),
            "trusted": not blocked and state == "ok" and head_trust(head) is True,
            "depth": (head_scalar(head, "depth") or ""),
            "parent": head_scalar(head, "parent_id") or "",
            "status": ("incomplete" if blocked else head_scalar(head, "status"))
            or ("complete" if state == "ok" else "incomplete"),
            "title": head_scalar(head, "title") or "",
            "seed": (head_scalar(head, "seed") or "").split(" ")[0],
            "source_kind": head_scalar(head, "source_kind") or "",
        }

    def load_tree(self) -> dict:
        """{id: запись страницы} из шапок `index.md`.

        Собирается по одной записи на страницу (`page_record`). Вызывающему, кому
        нужен обход без словаря всех страниц, дешевле идти по `page_dirs()`.
        """
        tree = {}
        for page_dir in self.page_dirs():
            rec = self.page_record(page_dir)
            if rec is None:
                continue
            tree[rec["id"] or f"path:{rec['rel']}"] = rec
        self._tree = tree
        return tree

    # ------------------------------------------------------------- состояние
    def row_cells(self, rec) -> list:
        """Восемь ячеек строки журнала после номера: тот же состав и порядок."""
        query = (rec.get("query") or "-")[:16]
        return [str(rec.get("id", "")), str(rec.get("url", "")), query,
                "yes" if rec.get("trusted") else "no", str(rec.get("depth", "")),
                str(rec.get("parent") or "-"), str(rec.get("rel", "")),
                str(rec.get("status", ""))]

    def merge_cells(self) -> list:
        """Ячейки без номера, в том порядке, что пишет `state_rows`.

        Допуск отчёта (RFC 0020 §4.2) обязан считать ровно те строки, что потом пишутся,
        поэтому порядок и содержимое задаёт один источник, а не два параллельных.
        """
        return [self.row_cells(rec) for rec in
                sorted(self.rows, key=lambda r: r.get("rel", ""))]

    def state_rows(self) -> list:
        return [self.data_row([str(n), *cells])
                for n, cells in enumerate(self.merge_cells(), start=1)]

    def data_row(self, cells) -> str:
        """Строка данных журнала.

        Штатный вид — ячейки через ` | `. Компактный (RFC 0020 §4.2, `--compact-report`)
        меняет только внешнюю отбивку разделителей: `|`. Состав и порядок ячеек те же,
        усечения и подстановок нет: отказ вместо усечения решает `ReportBudget`.
        """
        if getattr(self, "compact", False):
            return "|" + "|".join(cells) + "|"
        return "| " + " | ".join(cells) + " |"

    def previous(self) -> dict:
        """{id или путь: строка прошлого журнала} — чтобы слияние не теряло kept/stale."""
        prev = {}
        for cells in self.state_cells():
            if len(cells) < 9 or cells[0] == "#":
                continue
            key = cells[1] or f"path:{cells[7]}"
            prev[key] = {"id": cells[1], "url": cells[2], "query": cells[3],
                         "trusted": cells[4].lower() in ("yes", "true", "да"),
                         "depth": cells[5], "parent": "" if cells[6] == "-" else cells[6],
                         "rel": cells[7], "status": cells[8]}
        return prev

    def state_merge(self) -> list:
        """Слить прогон с прошлым журналом: строки, которые попадут в отчёт.

        Запись, чей файл исчез, в журнале не держим. Порядок и содержимое задаёт
        `state_rows`; разделение слияния и сериализации нужно допуску отчёта
        (RFC 0020 §4.2): он считает те же строки, что потом пишутся.
        """
        merged = self.previous()
        for rec in self.rows:
            key = rec.get("id") or f"path:{rec.get('rel', '')}"
            merged[key] = dict(rec)
        self.merged = {k: v for k, v in merged.items()
                       if os.path.isfile(os.path.join(self.out, v.get("rel", "")))}
        self.rows = list(self.merged.values())
        return self.rows

    def state_head(self, count) -> list:
        """Шапка журнала: тот же текст, что считает допуск отчёта (RFC 0020 §4.2)."""
        return [f"<!-- {self.banner} -->", f"**Sync Date:** {TODAY}",
                f"**{self.count_label}:** {count}"]

    def state_parts(self):
        self.state_merge()
        rows = self.state_rows()
        head = self.state_head(len(rows))
        table = ["", "| " + " | ".join(self.columns) + " |", "|" + "---|" * len(self.columns), *rows]
        return head, table

    def state_text(self, extra=()) -> str:
        head, table = self.state_parts()
        return "\n".join([*head, *extra, *table]) + "\n"

    def write_state(self, extra=()) -> dict:
        import tempfile
        from aurora_common import real_inside

        text = self.state_text(extra)
        os.makedirs(self.out, exist_ok=True)
        target = real_inside(self.out, self.state_name)
        if not target or os.path.islink(self.state_path):
            raise OSError("unsafe web report path")
        fd, temp = tempfile.mkstemp(prefix=".web-report-", suffix=".part", dir=self.out)
        try:
            with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as file:
                file.write(text)
            os.replace(temp, target)
        finally:
            if os.path.exists(temp):
                os.unlink(temp)
        return self.merged

    # ---------------------------------------------------------------- лишнее
    def extra_files(self, known) -> list:
        """Файлы зеркала, за которыми не стоит ни страница, ни её вложение, ни манифест.

        `known` — пути, которые прогон считает своими (index.md, manifest.json, тела
        вложений, promoted). Служебное дерево (`_files/**`, `index.md`, `manifest.json`)
        в лишнее не попадает: у него есть владелец-папка, а не строка журнала.
        """
        known_n = {nfc(k) for k in known}
        known_ci = {k.casefold() for k in known_n}
        out = []
        for rel in self.disk_rels(only_md=False):
            n = nfc(rel)
            if n in known_n or n.casefold() in known_ci:
                continue
            parts = n.split("/")
            if n == "index.md" or parts[-1] in ("index.md", "manifest.json"):
                continue
            if "_files" in parts:
                continue
            out.append(rel)
        return sorted(out)

    # ---------------------------------------------------------------- карточки
    def cited_index(self) -> set:
        """Пути зеркала, упомянутые карточками через `source:` — одним проходом базы.

        Возвращает относительные пути (`<slug>/index.md`, `_files/<файл>`, promoted).
        Квадратичный перебор «каждый лишний файл против каждой карточки» (R-41) заменён
        одним чтением: ищем префикс зеркала и разбираем путь после него.
        """
        kb = os.path.normpath(os.path.join(os.path.dirname(os.path.dirname(
            self.out.rstrip("/"))) or ".", KB_ROOT))
        if not os.path.isdir(kb):
            kb = KB_ROOT
        if not os.path.isdir(kb):
            return set()
        prefix = mirror_prefix(self.out) + "/"
        out: set = set()
        stop = set(" \t\r\n)]}\"'`,;:<>")
        for dirpath, dirs, files in os.walk(kb):
            dirs[:] = [d for d in dirs if d != "meta" and not d.startswith(".")]
            for f in files:
                if not f.endswith(".md"):
                    continue
                try:
                    text = open(os.path.join(dirpath, f), encoding="utf-8", errors="ignore").read()
                except OSError:
                    continue
                start = 0
                while True:
                    i = text.find(prefix, start)
                    if i < 0:
                        break
                    j = i + len(prefix)
                    while j < len(text) and text[j] not in stop:
                        j += 1
                    rel = text[i + len(prefix):j].strip("/")
                    if rel:
                        out.add(rel)
                    start = j
        return out

    def keep_set(self, live=(), stale=(), foreign=(), cited=()) -> set:
        """Что `--prune` не трогает: живые страницы, их предки, stale со ссылкой карточки,
        страницы с FOREIGN/неучтёнными файлами, манифесты, вложения и shared-корень."""
        keep = set()
        for rel in list(live) + list(stale):
            if rel not in cited:
                continue
            keep.add(rel)
            keep.add(os.path.dirname(rel))
        for rel in live:
            keep.add(rel)
            keep.add(os.path.dirname(rel))
            # предки живого пути — папки страниц
            parts = rel.split("/")
            for i in range(1, len(parts)):
                keep.add("/".join(parts[:i]))
        for rel in foreign:
            page = os.path.dirname(rel)
            keep.add(page)
            keep.add(os.path.dirname(page))
        return keep

    def _prune_target(self, rel, *, secure):
        full = real_inside(self.out, rel)
        if secure:
            literal = os.path.abspath(os.path.join(self.out, rel))
            if not full or os.path.normcase(full) != os.path.normcase(literal):
                raise OSError(f"не подтверждён путь удаления: {literal}")
        return full

    def prune(self, rels, keep=(), dry: bool = False, *, unlink=None) -> int:
        """Удалить перечисленное, кроме `keep`; сначала файлы, потом пустые папки снизу вверх.

        Каждый путь проходит `real_inside`: ссылка наружу не удаляется никогда. Папка
        `_files` удаляется только целиком пустой и только вместе с папкой страницы.
        С проверяющим `unlink` вход содержит только классифицированные файлы:
        подменённую запись нельзя заново классифицировать как папку для очистки.
        """
        gone = 0
        files = []
        dirs = set()
        for rel in sorted(set(rels), key=lambda r: r.count("/"), reverse=True):
            if rel in keep or any(rel == k or rel.startswith(k.rstrip("/") + "/") for k in keep):
                continue
            full = self._prune_target(rel, secure=unlink is not None)
            if not full:
                continue
            if unlink is not None:
                gone += 1 if dry else bool(unlink(full))
                continue
            if os.path.isdir(full) and not os.path.islink(full):
                dirs.add(rel)
                continue
            if os.path.islink(full) or os.path.isfile(full):
                files.append(rel)
        for rel in files:
            full = self._prune_target(rel, secure=False)
            if not full or os.path.isdir(full):
                continue
            if dry:
                gone += 1
                continue
            try:
                os.remove(full)
                gone += 1
            except OSError as e:
                print(f"  ! не удалить {rel}: {e}", file=sys.stderr)
        for rel in sorted(dirs, key=lambda r: r.count("/"), reverse=True):
            full = self._prune_target(rel, secure=False)
            if not full or not os.path.isdir(full):
                continue
            try:
                here = os.listdir(full)
            except OSError:
                continue
            if [n for n in here if not n.startswith(".")]:
                continue
            for junk in here:
                try:
                    os.remove(os.path.join(full, junk))
                except OSError:
                    pass
            if dry:
                gone += 1
                continue
            try:
                os.rmdir(full)
                gone += 1
            except OSError:
                pass
        return gone


WebMirror = SiteMirror


# ------------------------------------------------------------ связь с базой

def mirror_prefix(mirror_dir: str) -> str:
    """Как зеркало называется в карточках: путь от корня проекта (`Sources/JIRA`)."""
    p = mirror_dir.replace("\\", "/").rstrip("/")
    i = p.find("Sources/")
    return p[i:] if i >= 0 else os.path.basename(p)


def cited_by_cards(mirror_dir: str, rels) -> set:
    """Какие файлы зеркала упоминаются карточками базы через `source:`.

    `source:` — единственная нить от знания к доказательству. Удалить файл, на который
    ссылается карточка, значит оборвать её провенанс: такие файлы `--prune` не трогает,
    а называет — сначала перенацелить ссылки, потом убирать.
    """
    rels = list(rels)
    if not rels:
        return set()
    kb = os.path.normpath(os.path.join(os.path.dirname(os.path.dirname(
        mirror_dir.rstrip("/"))) or ".", KB_ROOT))
    if not os.path.isdir(kb):
        kb = KB_ROOT
    if not os.path.isdir(kb):
        return set()
    prefix = mirror_prefix(mirror_dir)
    # Сверяем ровно путь, а не подстроку: карточка, где просто упомянут номер задачи,
    # ссылкой на файл не является — иначе защита не даёт удалить вообще ничего.
    want = {rel: f"{prefix}/{rel}" for rel in rels}
    hit = set()
    for dirpath, _, files in os.walk(kb):
        if os.path.basename(dirpath) == "meta":
            continue
        for f in files:
            if not f.endswith(".md"):
                continue
            try:
                text = open(os.path.join(dirpath, f), encoding="utf-8", errors="ignore").read()
            except OSError:
                continue
            if prefix not in text:
                continue
            for rel, ref in want.items():
                if rel not in hit and ref in text:
                    hit.add(rel)
    return hit


# ---------------------------------------------------------- гейт детерминизма

def verify(run, skip=(), admit=None) -> int:
    """Выгрузить дважды во временные папки и сверить побайтово. → код возврата.

    Смысл гейта: пока markdown писала модель, один и тот же текст выгружался
    по-разному и git показывал правку там, где её нет. Проверяем это машинно.

    `admit(temp_root) -> причина` — допуск по месту до создания temp (RFC 0020 §4.3):
    корень temp известен заранее (`tempfile.gettempdir()`), поэтому томы и границы
    сверяются до первой записи, а не после того, как каталог уже создан. Пустая
    причина или `None` — допуск пройден; иначе temp не создаётся и возвращается 2.
    """
    temp_root = os.path.abspath(tempfile.gettempdir())
    if admit is not None:
        refused = admit(temp_root)
        if refused:
            print(f"❌ Допуск по месту не пройден: {refused}")
            return 2
    with tempfile.TemporaryDirectory() as td:
        one, two = os.path.join(td, "a"), os.path.join(td, "b")
        run(one)
        run(two)
        diff, total = [], 0
        for dirpath, _, files in os.walk(one):
            for f in sorted(files):
                if f in skip:
                    continue
                p1 = os.path.join(dirpath, f)
                rel = os.path.relpath(p1, one)
                total += 1
                p2 = os.path.join(two, rel)
                if not os.path.isfile(p2) or not filecmp.cmp(p1, p2, shallow=False):
                    diff.append(rel)
        if diff:
            print(f"❌ Детерминизм нарушен: {len(diff)} из {total} файлов различаются между прогонами")
            for d in sorted(diff)[:10]:
                print("   ", d)
            return 1
        print(f"✅ Детерминизм подтверждён: {total} файлов, два прогона совпали побайтово")
        return 0


# ------------------------------------------------------------------ вывод

def drop_empty_dirs(root: str) -> int:
    """Убрать каталоги, в которых после чистки не осталось ничего, кроме мусора ОС.

    Пустая папка от переименованной страницы выглядит дублем каталога и читается человеком
    как «синк развалился». Удаляем снизу вверх; `.DS_Store` и подобное — не содержимое.
    """
    gone = 0
    if root_link_escapes(root):       # зеркало — ссылка наружу проекта: чужое не чистим
        return gone
    for dirpath, _dirs, _files in os.walk(root, topdown=False):
        if os.path.abspath(dirpath) == os.path.abspath(root):
            continue
        # список из os.walk снят до удаления вложенных: спрашиваем файловую систему
        try:
            here = os.listdir(dirpath)
        except OSError:
            continue
        if [n for n in here if not n.startswith(".")]:
            continue
        for junk in here:
            try:
                os.remove(os.path.join(dirpath, junk))
            except OSError:
                pass
        try:
            os.rmdir(dirpath)
            gone += 1
        except OSError:
            pass
    return gone


def is_promoted_document(path: str, *, stream=None) -> bool:
    """Файл зеркала — расшифровка скачанного документа, поднятая из вложений, а не страница.

    У такой расшифровки нет строки в состоянии синка: её не выгружали, а подняли. Считать
    её лишней значило звать закон и приказ мусором, а `--prune` снёс бы каждый, на который
    ещё не сослалась карточка. Признак ставит сам подъём — `source_kind: web-document`.
    """
    if not path.endswith(".md"):
        return False
    try:
        if stream is None:
            with open(path, encoding="utf-8", errors="ignore") as file:
                head = file.read(1500)
        else:
            head = stream.read(1500)
    except OSError:
        return False
    # Признак — поле шапки, а не подстрока: заголовок страницы с этими словами не должен
    # делать её «расшифровкой документа», защищённой от `--prune`.
    return head_scalar(split_frontmatter(head)[0] or "", "source_kind") == "web-document"


def report_stale(kind: str, extra: list, out_dir: str) -> None:
    """Одинаковый рассказ про лишние файлы: их всегда сначала показывают, потом удаляют."""
    print(f"\nЛишние файлы в зеркале ({len(extra)}) — {kind}:")
    for s in extra[:20]:
        print(f"  - {s}")
    if len(extra) > 20:
        print(f"  … ещё {len(extra) - 20}")


def no_access(script: str, prefix: str) -> str:
    return (f"{script}: нет доступа. Положите в {ENV_LOCAL} (он в .gitignore):\n"
            f"  {prefix}_PAT=<персональный токен>\n"
            f"либо {prefix}_USER= и {prefix}_PASSWORD=")


# ------------------------------------------------------------ операции коннектора

class OpFailure(Exception):
    """Отказ операции коннектора: вид (`kind`: auth, forbidden, not_found, bad_request, conflict, net, config,
    unsafe, failed) и текст причины. Вид ядро (`connector_ops`) называет человеку на его языке, текст едет рядом."""

    def __init__(self, kind: str, text: str):
        super().__init__(text)
        self.kind = kind


def http_why(e: Exception) -> str:
    """Причина сбоя словами сервера: тело ответа называет, что не так с запросом."""
    import urllib.error
    if isinstance(e, urllib.error.HTTPError):
        try:
            body = e.read().decode("utf-8", "replace")
        except Exception:  # noqa: BLE001
            body = ""
        try:
            data = json.loads(body)
            msgs = data.get("errorMessages") or []
            msgs += [f"{k}: {v}" for k, v in (data.get("errors") or {}).items()]
            if data.get("message"):
                msgs.append(str(data["message"]))
            if msgs:
                return f"HTTP {e.code}: " + "; ".join(map(str, msgs))[:300]
        except (ValueError, AttributeError):
            pass
        return f"HTTP {e.code}: {body[:200]}".strip()
    return f"{type(e).__name__}: {e}"[:300]


HTTP_KINDS = {400: "bad_request", 401: "auth", 403: "forbidden", 404: "not_found", 409: "conflict"}


def failure_of(e: BaseException) -> tuple:
    """Исключение запроса → (вид отказа, текст). Отказ сервера — по коду ответа, обрыв и таймаут — `net`."""
    import urllib.error
    if isinstance(e, OpFailure):
        return e.kind, str(e)
    if isinstance(e, UnsafeTarget):
        return "unsafe", str(e)
    if isinstance(e, urllib.error.HTTPError):
        return HTTP_KINDS.get(e.code, "net" if e.code >= 500 or e.code == 429 else "bad_request"), http_why(e)
    if isinstance(e, (urllib.error.URLError, TimeoutError, ConnectionError, OSError)):
        return "net", f"{type(e).__name__}: {getattr(e, 'reason', None) or e}"[:300]
    return "failed", f"{type(e).__name__}: {e}"[:300]


def serve_ops(handlers: dict) -> int:
    """Скрипт операций коннектора: запрос `{"op", "params", "project"}` со stdin → ответ одной строкой JSON в stdout.

    Удача — `{"ok": true, "result": …}`, отказ — `{"ok": false, "kind": …, "error": …}` (и `status` — код ответа
    сервера, если отказал сервер, а не связь); код выхода 0 в обоих случаях
    (отказ — это ответ, а не падение). `handlers` — {имя операции: функция(params, project) → result}; функция
    сообщает об отказе исключением (`OpFailure` или сбоем запроса — вид выводит `failure_of`). Ответ — чистый ASCII
    (`\\uXXXX`), чтобы его не испортила кодовая страница трубы на Windows."""
    try:
        req = json.loads(sys.stdin.read() or "{}")
    except ValueError as e:
        req = str(e)
    if not isinstance(req, dict):
        out = {"ok": False, "kind": "bad_request", "error": f"вход — не объект JSON: {req if isinstance(req, str) else ''}"}
    else:
        op, params = str(req.get("op") or ""), req.get("params")
        fn = handlers.get(op)
        if fn is None:
            out = {"ok": False, "kind": "unsupported", "error": f"операции «{op}» нет; есть: {', '.join(handlers)}"}
        else:
            try:
                out = {"ok": True, "result": fn(params if isinstance(params, dict) else {},
                                                str(req.get("project") or "."))}
            except Exception as e:  # noqa: BLE001 — отказ операции — ответ вызывающему, а не трейсбек
                kind, text = failure_of(e)
                out = {"ok": False, "kind": kind, "error": text}
                code = getattr(e, "code", None)
                if isinstance(code, int) and not isinstance(code, bool):
                    out["status"] = code            # код ответа сервера: по нему вызывающий отличает отказ от обрыва
    sys.stdout.write(json.dumps(out) + "\n")
    sys.stdout.flush()
    return 0

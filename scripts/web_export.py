#!/usr/bin/env python3
"""web_export.py — модуль источника: веб-страницы → зеркало вида board («Аврора»).

Список адресов задаёт человек в `aurora.config.yaml`, блок `web:`. Каждая страница
читается по HTTP и сохраняется в кеш проекта отдельным файлом — рядом с зеркалами
Confluence и Jira, но **отдельным блоком настроек**: страница из интернета и страница
корпоративной вики приходят из разных мест и доверяются по разным правилам.

  python3 .aurora/scripts/web_export.py                # выгрузить по списку
  python3 .aurora/scripts/web_export.py --verify       # гейт детерминизма
  python3 .aurora/scripts/web_export.py --prune        # убрать файлы снятых ссылок

Доверие объявляется НА КАЖДУЮ ССЫЛКУ, а не на модуль целиком: закон и национальный
стандарт доверены, чужой блог с пересказом — нет. Галочка человека уходит в шапку
сохранённого файла полем `trusted`, и `kb:trust` читает её оттуда. Так доверие
остаётся свойством источника, а не вычисляется по совпадению пути.

Стабильность по построению: в шапке файла нет даты выгрузки, имя файла выводится из
адреса, и одна и та же страница даёт байт-в-байт один файл. Иначе git показывал бы
правки там, где их нет, а `sync:audit` не мог бы проверить состояние.

Панель: `sync:web`
В отчётах называйте команду так, как она названа в панели, — человек нажимает кнопку,
а не набирает python3.
"""
from __future__ import annotations

import argparse
import codecs
import errno
import gzip
import hashlib
import hmac
import http.client
import io
import json
import os
import re
import secrets
import signal
import socket
import ssl
import stat
import sys
import threading
import time
import zlib
from collections import OrderedDict
from contextlib import closing, contextmanager, nullcontext
from datetime import date, timedelta
from functools import lru_cache
from itertools import chain
import urllib.parse
import urllib.error
import urllib.request

import aurora_common as _common
from web_winfs import (DELETE, DIRECTORY_LIST, FILE_GENERIC_READ, FILE_GENERIC_WRITE,
                       READ_CONTROL, TRAVERSE, WinFS, WinFSError,
                       local_volume as _windows_local_volume, user_sid as _windows_user_sid)
from aurora_common import http_mapping as _http_mapping
from aurora_common import body as body_of
from aurora_common import (WEB_PRUNE_QUARANTINE, WEB_PUBLICATION_PENDING, WEB_RECOVERY_REQUIRED,
                           allow_cleartext, cleartext_secret_problem, config_hosts,
                           file_head, guarded_urlopen, head_scalar, head_trust, head_value,
                           is_loopback_host, is_public_suffix, portable_name,
                           psl_available, psl_matches, psl_warning, public_suffix,
                           real_inside, registrable_domain,
                           same_origin, url_origin, utc_today, web_page_blocked,
                           web_recovery_path)
import tempfile
from sources_core import (SiteMirror, block, config_text, loss_summary, lose_path,
                          path_overflow, path_probe, read_env, is_promoted_document,
                          origin_text, remember_hosts, trusted_hosts, verify)

DEFAULT_OUT = "Sources/Web"
PATH_MODEL = "site"         # папка страницы: index.md, _files, дети — для `path_budget`
# Корневой `_files` — общие вложения после миграции; `page/_files` — вложения страницы.
SHARED_ASSET_DIR = "_files"
# Служебные каталоги локального состояния и кэша (ADR-069): не git, не база.
STATE_DIR = os.path.join(".aurora", "state")
CACHE_DIR = os.path.join(".aurora", "cache")
SEEDS_CACHE = os.path.join(CACHE_DIR, "web_seeds.json")
QUERY_KEY = os.path.join(STATE_DIR, "web_query.key")
LOCK_FILE = os.path.join(STATE_DIR, "web-sync.lock")
MIGRATION_JOURNAL = os.path.join(STATE_DIR, "web-migration.jsonl")
MIGRATION_MAP = os.path.join(STATE_DIR, "web-migration.map.jsonl.gz")
MIGRATION_TMP = os.path.join(STATE_DIR, "web-migration.tmp")
# План переноса пишется потоком в служебный файл и читается по одной строке: список
# на 100 000 страниц в памяти съедал бы заметную долю предела `max_rss_kb` (§3.11).
MIGRATION_PLAN = os.path.join(STATE_DIR, "web-migration.plan.jsonl")
MIGRATION_ROLLBACK_TMP = MIGRATION_MAP + ".rollback.tmp"
# Страница, которую сервер назвал неизменной (304), заново не качается и не разбирается.
# Кэш лежит в проекте рядом с кэшем Confluence. Изменили `to_markdown` так, что меняется
# вывод, — поднимите CONVERTER: кэш сбросится, и следующий прогон пройдёт всё зеркало.
CONVERTER = 4   # 4: дерево страниц, редакция URL и manifest; 3: ссылки только своего источника
PAGE_CACHE = os.path.join(".aurora", "cache", "web_pages.json")
# Вложение страницы версию страницы не меняет, поэтому раз в неделю проходим всё заново.
CACHE_FRESH_DAYS = 7
NOT_MODIFIED = "304"
TIMEOUT = 30
# Внутренние адреса, на которые конфиг источника разрешил ходить (`allow_private` в блоке `web:`).
# По умолчанию пусто: частные, петлевые и link-local адреса запрещены (BL-SEC-17). Ставит `run()`.
# Разрешение не расширяет привязку токена: хост по-прежнему должен быть в списке токена.
ALLOW_PRIVATE: list = []
# Файлы, которые не поместились в путь этой системы (Windows без длинных путей): синк идёт дальше,
# потеря названа строкой и счётчиком в сводке. Список прогона; сбрасывает `run()`.
PATH_LOST: list = []
# Вложению — своё окно. Страница отдаётся за секунды, а приказ на десять мегабайт по
# медленному каналу не успевает и за полминуты: на живой выгрузке так потерялись два
# PDF из десяти. Один общий таймаут либо теряет документы, либо заставляет ждать
# страницу, которой давно нет.
ASSET_TIMEOUT = 180
# Предел тела ответа (BL-SEC-17). Чужой сервер вправе отдать гигабайт или лить байт в секунду:
# без предела `read()` съедал память и держал прогон сколько угодно. Страница — текст, пяти
# мегабайт ей хватает с запасом; вложение — приказ, акт, архив, и ему отведено больше.
# Отказ — строка в отчёте, повтор не помогает: сервер ответит тем же.
PAGE_MAX_BYTES = 5 * 1024 * 1024
ASSET_MAX_BYTES = 50 * 1024 * 1024
ROBOTS_MAX_BYTES = 512 * 1024
# Кэш страниц (PERF-002). Ссылок на живой странице списка бывает десять тысяч, а кэш
# перечитывается каждым прогоном целиком: полный список в нём стоил десятков мегабайт и
# секунд на разбор. В кэш пишется не больше `CACHE_LINKS_MAX` ссылок на страницу, а
# `links_truncated` честно говорит, что список урезан. Весь файл кэша ограничен
# `CACHE_MAX_BYTES`: при превышении убираются самые старые записи, и прогон это говорит.
CACHE_LINKS_MAX = 2000
CACHE_MAX_BYTES = 100 * 1024 * 1024
# Единый allowlist вложений (RFC §3.5). Расширение решает ДО запроса, Content-Type — после.
ASSET_ALLOWED = frozenset((
    ".pdf", ".docx", ".xlsx", ".pptx", ".txt", ".csv", ".doc", ".xls", ".ppt", ".odt",
    ".ods", ".odp", ".rtf", ".zip", ".png", ".jpg", ".jpeg", ".gif", ".webp", ".mp4",
    ".webm", ".mp3"))
ASSET_DENIED = frozenset((
    ".docm", ".dotm", ".xlsm", ".xltm", ".pptm", ".potm", ".ppam", ".sldm", ".svg",
    ".html", ".htm", ".xhtml", ".xml", ".hta", ".jar", ".msi", ".scr", ".vbs", ".wsf",
    ".lnk", ".url", ".reg", ".ps1", ".py", ".js", ".css", ".woff", ".woff2", ".ttf",
    ".otf", ".eot"))
DENIED_TYPES = frozenset((
    "text/html", "application/xhtml+xml", "image/svg+xml", "application/xml", "text/xml",
    "application/java-archive", "application/x-msdownload", "application/x-msi",
    "application/vnd.ms-word.document.macroenabled.12",
    "application/vnd.ms-excel.sheet.macroenabled.12",
    "application/vnd.ms-powerpoint.presentation.macroenabled.12"))
ATTACHMENT_ONLY = frozenset((".doc", ".xls", ".ppt", ".odt", ".ods", ".odp", ".rtf", ".zip", ".csv"))
PROMOTABLE = frozenset((".docx", ".xlsx", ".pptx", ".txt"))
# Общий срок на один запрос — во столько раз больше таймаута: таймаут считается на каждый
# `recv`, и сервер, отдающий байт в секунду, укладывался бы в него бесконечно.
TOTAL_TIMEOUT_FACTOR = 2
_CHUNK = 64 * 1024
_now = time.monotonic        # подменяется в тестах: сроки проверяются без ожидания
# Обрыв связи — не отсутствие страницы. Сайт сбрасывает соединение при частых запросах,
# и без повтора страница пропадает из базы молча: в отчёте строка «ошибка», а человек
# видит только, что знания нет.
RETRIES = 3
RETRY_WAIT = 5
AGENT = "aurora-web-export/1.0"
# Потолок страниц на один адрес списка. Раздел с постраничной навигацией ссылается сам
# на себя бесконечно; без потолка обход выкачивает сайт целиком и никогда не кончается.
MAX_PAGES = 60
PAUSE = 0.4                  # пауза между запросами: чужой сервер нам ничего не должен
# Вложения: что скачиваем рядом со страницей. Картинка и документ — часть знания, а не
# оформление: акт, форма отчётности, приказ приходят файлом, и ссылка на них с чужого
# сайта живёт ровно до его перестройки.
# Отдельного списка расширений больше нет: он оказывался уже `ASSET_ALLOWED` и терял
# `pptx`, `txt`, `odt`, `mp4`, `webm`, `mp3` (QA-07). Решает один allowlist §3.5.
ASSET_EXT = tuple(sorted(ASSET_ALLOWED - ASSET_DENIED))
# Разрешённые расширения страницы. `.html` стоит в `ASSET_DENIED` как вложение, но
# страницы с таким расширением — обычное дело; остальные запрещённые расширения
# (`.docm`, `.css`, `.js`, `.woff`) в обход не берутся вообще (§3.6).
PAGE_EXT = frozenset((".html", ".htm", ".xhtml"))
ASSET_DIR = "_files"         # с подчёркивания: движок не считает это карточками
PRE_TREE = ".pre-tree"       # старое плоское зеркало после миграции: отчёт и вложения
RSS_MAX_KB = 262144          # RFC 0019 §3.11: предел памяти миграции, КБ
_MIGRATION_RSS_GATE = __name__ == "__main__"  # пик процесса (VmHWM/ru_maxrss) — судим только свой
MIGRATION_CHUNK = 64 * 1024  # потоковое чтение страницы/вложений
MIGRATION_LINE_MAX = 8 * 1024 * 1024  # строка без перевода строки: держать в памяти не больше
MIGRATION_MAP_MAX_BYTES = 120 * 1024 * 1024  # §3.11: предел сжатой карты
MIGRATION_CHECKPOINT = 1000  # §3.11: fsync пакетом и чекпоинт каждые N записей
# Слова в адресе, по которым раздел опознаётся как ЛЕНТА: новости, пресс-релизы, блог.
# Лента — поток событий, а не свод знания: «Встреча делегации» и «Назначен заместитель»
# сущностями предметной области не являются. Признак угадывается по адресу и может быть
# переопределён в конфиге (`feed: true|false` у страницы): у каждого сайта свои слова.
FEED_WORDS = ("/news", "/novosti", "/press", "/pressa", "/blog", "/smi", "/anons",
              "/sobytiya", "/events")

# Сколько знаков имени файла берём от заголовка страницы. Остальное — хвост хеша адреса:
# два разных адреса нередко дают одинаковый заголовок («Главная», «Документация»), и без
# хвоста они молча писались бы в один файл.
NAME_CHARS = 60


# --------------------------------------------------------------- замеры прогона (timing)
# Контракт v2: публичные сигнатуры не меняются, трассер живёт в приватном `_TRACER`,
# который `run(a)` ставит на время прогона и снимает в `finally`.
_TRACER = None
_VERIFY = False
_RUN_STATS: dict = {"calls_total": 0, "bytes_total": 0, "pages": 0, "attachments": 0}



# Абсолюты прогона (RFC 0020 §4.3): ноль в настроенном пределе снимает только настройку,
# а не границу прогона. Источник ограничивает независимо своим остатком; абсолют — потолок
# всего прогона и не расширяется настройкой.
ABS_PAGES = 200_000            # страниц на один прогон
ABS_NETWORK_MB = 10_240        # сетевых МиБ на один прогон (тела, вложения, robots, повторы)
ABS_MINUTES = 360              # минут на один прогон
ABS_REQUESTS = 1_000_000       # запросов на прогон: прежний hard cap 0019, настройка его не снимает
# Допуск отчёта (RFC 0020 §4.2, AC-4, решение владельца 1A): 20 000 000 байт UTF-8 и
# 100 000 строк данных — строгий предел допуска компактной записи независимо от геометрии.
# Считаются оба устанавливаемых образа: с `Continuation` и с подтверждённым `Next`.
REPORT_ROWS_MAX = 100_000
REPORT_BYTES_MAX = 20_000_000
# Порог допуска по диску (RFC 0020 §4.3): обычный прогон требует только этот запас.
DISK_ADMIT_RESERVE_MIB = 256
# Не покрытый вкладышами Dᵢ запас для `--verify`: staging, параллельно занятые temp,
# округление блоков и метаданные (RFC 0020 §4.3, Uᵥ).
DISK_VERIFY_RESERVE_MIB = 128
# Разрядность, которой резервируются счётчики и номер строки: верхняя граница разряда
# допустимого отчёта (RFC 0020 §4.2: «разрядность номеров и счётчиков»). В резерве номер
# и счётчики считаются максимально широкими, фактический итог проверяется перед мутацией.
REPORT_DIGITS = len(str(REPORT_ROWS_MAX))
# Верхняя граница ячеек, неизвестных до конца единицы работы. Номер резервируется
# максимально широким, `Next` — длиной предельного адреса, статус — длиной самого
# длинного исхода вместе с причиной Stop. Резерв обязателен (RFC 0020 §4.2): он
# покрывает все обязательные исходы единицы, а фактические значения сверяются перед
# мутацией, поэтому завышение безопасно, а занижение — отказ.
REPORT_STATUS_MAX = 64          # статус плюс « · причина Stop»
REPORT_NEXT_MAX = 2048          # **Next:** — предельная длина seed-адреса
# `Local Path` — путь внутри зеркала: (глубина + 1) папок по `path_budget.SITE_SLUG`
# плюс `index.md`. Глубина ограничена геометрией `path_budget`, а не числом страниц.
REPORT_LOCAL_MAX = 64 * (80 + 1) + len("index.md")
REPORT_SKIP_MAX = 3 * 1024 * 1024   # блок пропущенных вложений одной страницы
# Сохранённая ячейка `Query` переживает ровно столько знаков, сколько пишет
# `SiteMirror.row_cells` (обрезка `[:16]`). Длиннее — значит молчаливая потеря при
# перечитывании прежнего журнала, поэтому она непредставима, а не усекается.
REPORT_QUERY_MAX = 16
REPORT_HEAD_MAX = 4096              # **Stop:** с причиной и **Attachments:**

def _new_tracer():
    try:
        import timing as T
        return T.Tracer()
    except Exception:  # noqa: BLE001 — старая копия кита без timing не ломает выгрузку
        return None


class _Span:
    """Необязательный спан: без трассера — пустышка, сбой замера не доходит до работы."""

    def __init__(self, tracer, kind: str, name: str, **kw):
        self._cm = None
        self._span = None
        if tracer is None:
            return
        try:
            self._cm = tracer.span(kind, name, **kw)
            self._span = self._cm.__enter__()
        except Exception:  # noqa: BLE001 — замер не имеет права ронять выгрузку
            self._cm = self._span = None

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        if self._cm is not None:
            try:
                self._cm.__exit__(exc_type, exc, tb)
            except Exception:  # noqa: BLE001, S110
                pass  # noqa: S110 — замер не имеет права ронять выгрузку
        return False

    def note(self, **metrics) -> None:
        try:
            if self._span is not None:
                self._span.metrics.update({k: v for k, v in metrics.items() if v is not None})
        except Exception:  # noqa: BLE001, S110
            pass  # noqa: S110 — замер не имеет права ронять выгрузку

    def finish(self, status: str = "", reason: str = "", dur_ms=None) -> None:
        try:
            if self._span is None:
                return
            if status:
                self._span.status = status
            self._span.reason = reason or ""
            if dur_ms is not None:
                self._span.dur_ms = round(max(0.0, float(dur_ms)), 3)
        except Exception:  # noqa: BLE001, S110
            pass  # noqa: S110 — замер не имеет права ронять выгрузку


def _transport_mapping(exc) -> tuple:
    reason = getattr(exc, "reason", None)
    text = str(reason or exc or "").lower()
    name = type(exc).__name__
    if isinstance(exc, http.client.IncompleteRead) or "incompleteread" in name.lower() \
            or "incomplete read" in text:
        return "unavailable", "incomplete"
    if isinstance(exc, (TimeoutError, socket.timeout)) or name in ("timeout", "timedout") \
            or "timed out" in text or "timeout" in text:
        return "timeout", "timeout"
    if isinstance(exc, socket.gaierror) or "name or service" in text \
            or "nodename nor" in text or "getaddrinfo" in text:
        return "unavailable", "dns"
    if isinstance(exc, ssl.SSLError) or "certificate" in text or "ssl" in text:
        return "unavailable", "tls"
    if "proxy" in text:
        return "unavailable", "proxy"
    if "reset" in text or "disconnect" in text or "connection aborted" in text \
            or "broken pipe" in text or "remote end closed" in text \
            or "closed connection" in text:
        return "unavailable", "reset"
    return "unknown", "unknown"


def _timed_info(info: dict, started: float) -> dict:
    info["latency_ms"] = round(max(0.0, (_now() - started) * 1000.0), 3)
    return info


@contextmanager
def _closing_response(response):
    try:
        yield response
    finally:
        failing = sys.exc_info()[0] is not None
        try:
            response.close()
        except OSError:
            if not failing:
                raise


def _attempt(req, timeout: int, limit: int, meta: dict | None,
             conditional: bool, resolve=None, context=None) -> tuple:
    """Одна физическая попытка. → (байты, кодировка, ошибка, приватный замер)."""
    started = _now()
    info = {"http_status": 0, "bytes": None, "status": "unknown",
            "reason": "unknown", "retry": False, "latency_ms": 0.0}
    try:
        extra = {"resolve": resolve} if resolve is not None else {}
        if context is not None:
            extra["context"] = context
        response = guarded_urlopen(req, timeout=timeout, allow_private=ALLOW_PRIVATE, **extra)
        with (_closing_response(response) if context is not None else response) as r:
            if context is not None:
                context.check()
            code = getattr(r, "status", None)
            if not code and hasattr(r, "getcode"):
                code = r.getcode()
            info["http_status"] = int(code or 0)
            ctype = (r.headers.get("Content-Type") or "").split(";")[0].strip().lower()
            if context is not None:
                staged = context.staged_body
                rejected = staged is not None and bool(_asset_format(staged.ext, ctype)[1])
                data, received = _read_network_body(r, limit, context, rejected=rejected)
                context.check()
            if meta is not None:
                meta["etag"] = r.headers.get("ETag") or ""
                meta["modified"] = r.headers.get("Last-Modified") or ""
                meta["final_url"] = r.geturl() or req.full_url
                meta["content_type"] = ctype
            if context is None:
                data = _read_body(r, limit, started + TOTAL_TIMEOUT_FACTOR * timeout)
                received = len(data)
            info.update(bytes=received, bytes_basis="response",
                        status=_http_mapping(info["http_status"])[0],
                        reason=_http_mapping(info["http_status"])[1])
            return data, (r.headers.get_content_charset() or ""), "", _timed_info(info, started)
    except urllib.error.HTTPError as e:
        if context is not None:
            with _closing_response(e):
                context.check()
        info["http_status"] = int(e.code)
        if e.code == 304 and conditional:
            if context is not None and meta is not None:
                meta["final_url"] = e.geturl() or req.full_url
            info.update(bytes=0, bytes_basis="response", status="ok", reason="")
            return b"", "", NOT_MODIFIED, _timed_info(info, started)
        info["status"], info["reason"] = _http_mapping(int(e.code))
        return b"", "", f"HTTP {e.code}", _timed_info(info, started)
    except (Stop, _UnknownResponse, _NetworkDeadline, _AssetStageIO):
        raise
    except _RobotsDeferred as exc:
        info.update(status="unavailable", reason=exc.code.replace("-", "_"))
        return b"", "", exc.code, _timed_info(info, started)
    except _common.EgressRefused as e:
        info.update(status="error", reason="egress_refused")
        return b"", "", f"запрещено границами коннектора: {e}", _timed_info(info, started)
    except _BodyRefused as e:
        text = str(e)
        if text.startswith(BODY_REFUSED_PREFIXES[0]):
            info.update(status="error", reason="body_too_large")
        else:
            info.update(status="timeout", reason="body_deadline")
        return b"", "", text, _timed_info(info, started)
    except Exception as e:  # noqa: BLE001 — причина уходит в отчёт словами
        info["status"], info["reason"] = _transport_mapping(e)
        if context is None:
            info["retry"] = True
            error = f"{type(e).__name__}: {e}"
        else:
            info["retry"] = info["reason"] in ("timeout", "reset", "dns", "incomplete")
            error = f"ошибка сетевого ответа ({info['reason']})"
        return b"", "", error, _timed_info(info, started)


def settings_from_config(text: str) -> dict:
    """Настройки обхода из блока `web:`: глубина, вложения, потолок страниц.

    Глубина 1 — берём ровно перечисленные адреса. Больше — идём по внутренним ссылкам
    ТОГО ЖЕ хоста: раздел новостей или документов сам по себе почти пуст, знание лежит
    на подчинённых страницах. Чужие домены не трогаем никогда: список адресов — это
    решение человека о том, чему он доверяет, и обход не вправе его расширять.

    Потолок страниц — не оптимизация, а предохранитель: раздел с постраничной навигацией
    ссылается сам на себя бесконечно, и обход без потолка выкачивает сайт целиком.

    `allow_private: [wiki.example.com, localhost]` — внутренние адреса, на которые ходить
    можно. Без него частные, петлевые и link-local адреса запрещены на каждом переходе.
    """
    # Ищем ключ и в самом начале файла: `block` берёт его по «\nweb:», и конфиг, где
    # блок стоит первой строкой, читался бы как пустой — молча, без единого слова.
    body = block("\n" + text, "\nweb:", "\nprivacy:", "\natlassian:", "\nsources:",
                 "\nknowledge:", "\nproject:", "\npaths:")
    def num(key, default):
        m = re.search(rf"^\s*{key}\s*:\s*(\d+)", body, re.M)
        return int(m.group(1)) if m else default
    def flag(key, default):
        m = re.search(rf"^\s*{key}\s*:\s*(\S+)", body, re.M)
        return (_common.truthy(m.group(1)) if m else default)
    return {"depth": max(1, num("depth", 1)),
            "max_pages": max(1, num("max_pages", MAX_PAGES)),
            "assets": flag("assets", True),
            "allow_private": [h.strip().strip("\"'") for h in config_hosts(body, "allow_private")
                              if h.strip().strip("\"'")]}


def pages_from_config(text: str) -> list:
    """[(url, доверять)] из блока `web:` конфига.

    Формат человекочитаемый и правится руками не реже, чем панелью:

        web:
          pages:
            - url: https://example.org/zakon
              trusted: true
            - url: https://example.org/blog
              trusted: false
    """
    # «\n» + текст: `block` ищет ключ по «\nweb:», и конфиг, где блок стоит первой
    # строкой, читался бы как пустой — молча, без единого слова.
    body = block("\n" + text, "\nweb:", "\nprivacy:", "\natlassian:", "\nsources:",
                 "\nknowledge:", "\nproject:", "\npaths:")
    def yes(v: str) -> bool:
        return v.strip().strip("\"'").lower() in ("true", "yes", "да")

    out, url, trust, feed = [], "", False, None
    def flush():
        if url:
            out.append((url, trust, is_feed(url, feed)))
    for line in body.splitlines():
        s = line.strip()
        m = re.match(r"^-\s*url\s*:\s*(\S+)", s)
        if m:
            flush()
            url, trust, feed = m.group(1).strip().strip("\"'"), False, None
            continue
        m = re.match(r"^-?\s*trusted\s*:\s*(\S+)", s)
        if m and url:
            trust = yes(m.group(1))
            continue
        m = re.match(r"^-?\s*feed\s*:\s*(\S+)", s)
        if m and url:
            # Явное указание сильнее догадки по адресу: у каждого сайта свои слова
            # для новостного раздела, и угадать их все нельзя.
            feed = yes(m.group(1))
    flush()
    return out


def slug(url: str, title: str) -> str:
    """Имя файла: понятная часть от заголовка плюс хвост от адреса.

    Хвост обязателен. Заголовки страниц повторяются («Главная», «Документация»), и без
    него две разные страницы писались бы в один файл — причём молча, а вторая выгрузка
    затирала бы первую.
    """
    base = re.sub(r"[^\w\- .()]+", "-", (title or "").strip(), flags=re.U)
    base = re.sub(r"[-\s]+", "-", base).strip("-. ")[:NAME_CHARS]
    if not base:
        base = urllib.parse.urlparse(url).netloc or "page"
    tail = hashlib.sha1(url.encode("utf-8")).hexdigest()[:8]
    # Правила трёх систем разом: NFC, имена вроде CON, длина в байтах (`portable_name`).
    from aurora_common import portable_name
    return portable_name(base, ext=f"-{tail}.md") or f"page-{tail}.md"


# ---------------------------------------------------------------- URL и секреты
#
# В index.md, manifest.json, update_log.md, отчётах и stdout остаётся только
# `scheme://host/path`: query отбрасывается целиком, вместо неё HMAC-SHA256.
# Полный URL живёт только в `.aurora/cache/web_seeds.json` и кэше страниц.

_DEF_PORTS = {"http": 80, "https": 443}


def _canon_host(host: str) -> str:
    host = (host or "").strip().rstrip(".").lower()
    try:
        return host.encode("idna").decode("ascii")
    except (UnicodeError, UnicodeDecodeError):
        return host


def normalize_url(url: str, keep_query: bool = True) -> str:
    """Канонический URL: строчные схема/хост, без default-порта, фрагмента и userinfo."""
    try:
        sp = urllib.parse.urlsplit((url or "").strip())
    except ValueError:
        return ""
    if sp.scheme.lower() not in _DEF_PORTS or not sp.hostname:
        return ""
    if sp.username or sp.password:
        return ""
    host = _canon_host(sp.hostname)
    try:
        port = sp.port
    except ValueError:
        # `:abc` и `:99999` — враждебная ссылка, а не поломка прогона: адрес невалиден.
        return ""
    netloc = host if not port or port == _DEF_PORTS[sp.scheme.lower()] else f"{host}:{port}"
    if ":" in host and not host.startswith("["):
        netloc = f"[{host}]" + (f":{port}" if port and port != _DEF_PORTS[sp.scheme.lower()] else "")
    path = sp.path or "/"
    if not path.startswith("/"):
        path = "/" + path
    out = urllib.parse.urlunsplit((sp.scheme.lower(), netloc, path, sp.query if keep_query else "", ""))
    return out


def redact_url(url: str) -> str:
    """`scheme://host/path` без query, userinfo и фрагмента. Невалидный — пусто."""
    full = normalize_url(url, keep_query=False)
    if not full:
        return ""
    sp = urllib.parse.urlsplit(full)
    return urllib.parse.urlunsplit((sp.scheme, sp.netloc, sp.path or "/", "", ""))


def url_port(url: str) -> int:
    """Порт адреса для границы домена; кривой или отсутствующий — 0.

    `sp.port` бросает `ValueError` на `:abc` и `:99999`. Проверки границы домена
    стояли на пути каждого найденного ссылки и вложения, поэтому одна враждебная
    ссылка роняла весь прогон (AC-16: враждебная ссылка прогон не роняет).
    """
    try:
        return urllib.parse.urlsplit(url or "").port or 0
    except ValueError:
        return 0


def url_hint(url: str) -> str:
    """Безопасный префикс адреса для отчёта: `scheme://host` без userinfo и query.

    `redact_url` отказывает на адресе с логином — он и не должен сохраняться. Но
    невалидный seed всё равно нужно о чём-то назвать человеку в отчёте, а печать
    исходного `raw` уносила пароль и query в stdout и журнал (§3.4, AC-17).
    """
    try:
        sp = urllib.parse.urlsplit((url or "").strip())
    except ValueError:
        return ""
    host = (sp.hostname or "").lower()
    scheme = sp.scheme.lower()
    if not host:
        return ""
    try:
        port = sp.port
    except ValueError:
        port = None
    if port:
        host = f"{host}:{port}"
    return f"{scheme}://{host}" if scheme else host


def url_query(url: str) -> str:
    try:
        return urllib.parse.urlsplit(url).query
    except ValueError:
        return ""


def page_id(url: str) -> str:
    """Идентичность страницы: sha256 полного нормализованного конечного URL (query входит)."""
    full = normalize_url(url, keep_query=True)
    return hashlib.sha256(full.encode("utf-8")).hexdigest() if full else ""


def legacy_id(url: str, query_key: bytes = b"") -> str:
    """id старой плоской страницы: `legacy:` + sha256(`redacted#query_sha256` или `#-`)."""
    red = redact_url(url)
    q = query_sha256(url, query_key)
    return "legacy:" + hashlib.sha256(f"{red}#{q or '-'}".encode("utf-8")).hexdigest()


def query_sha256(url: str, key: bytes) -> str:
    q = url_query(url)
    if not q:
        return ""
    return hmac.new(key, q.encode("utf-8"), hashlib.sha256).hexdigest()


def seed_hash(value) -> str:
    """`seed_query_sha256` из конфига или шапки: только 64 hex.

    Панель пишет `null` для seed без query (QA-01). Любое другое значение — не хеш,
    а опечатка или чужие данные: принимать его за хеш нельзя, иначе sync требует
    полный адрес из кэша и отказывает как на потерянном секрете.
    """
    word = str(value if value is not None else "").strip().strip("\"'")
    return word if re.fullmatch(r"[0-9a-fA-F]{64}", word) else ""


@contextmanager
def _local_state_write(path, *, area, binary=False):
    path = os.path.abspath(path)
    tmp = f"{path}.{secrets.token_hex(8)}.tmp"
    if area:
        area.check(path)
        area.check(tmp)
        area.ensure_dir(os.path.dirname(path))
        area.check(tmp)
    else:
        os.makedirs(os.path.dirname(path), mode=0o700, exist_ok=True)
    fd = (area.open if area else os.open)(tmp, os.O_CREAT | os.O_EXCL | os.O_WRONLY | getattr(os, "O_BINARY", 0), 0o600)
    failed = False
    try:
        mode = "wb" if binary else "w"
        with os.fdopen(fd, mode, encoding=None if binary else "utf-8") as f:
            yield f
        (area.replace if area else os.replace)(tmp, path)
    except BaseException:
        failed = True
        raise
    finally:
        try:
            (area.unlink if area else os.unlink)(tmp)
        except FileNotFoundError:
            pass
        except (OSError, KeyboardInterrupt):
            if not failed:
                raise
            print("web_export: временное состояние не очищено, исходная ошибка сохранена")


def _local_state_error(exc, area):
    if area and (_disk_full(exc) or exc.errno == errno.EXDEV or isinstance(exc, (_UnsafePublicationPath, WinFSError))):
        raise exc


def load_query_key(create: bool = True, *, area=None) -> bytes:
    """32 случайных байта из `.aurora/state/web_query.key`; POSIX 0600, каталог 0700.

    Ошибка доступа/создания — пустой ключ: вызывающий выдаёт `seed-secret-missing`.
    Ключ не попадает в git, API, UI и отчёты.
    """
    path = QUERY_KEY
    if area:
        area.check(os.path.abspath(path))
    try:
        with open(path, "rb") as f:
            data = f.read()
        if len(data) == 32:
            return data
    except OSError:
        pass
    if not create:
        return b""
    try:
        data = secrets.token_bytes(32)
        with _local_state_write(path, area=area, binary=True) as f:
            f.write(data)
        return data
    except OSError as exc:
        _local_state_error(exc, area)
        return b""


def load_seeds() -> dict:
    """{`redacted#query_sha256|-`: полный seed} — единственное место полного seed."""
    try:
        with open(SEEDS_CACHE, encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def save_seeds(data: dict, *, area=None) -> None:
    try:
        with _local_state_write(SEEDS_CACHE, area=area) as f:
            json.dump(data, f, ensure_ascii=False, indent=1)
    except OSError as exc:
        _local_state_error(exc, area)


def seed_key(url: str, key: bytes) -> str:
    return f"{redact_url(url)}#{query_sha256(url, key) or '-'}"


def resolve_seed(redacted: str, qhash: str, key: bytes, seeds: dict) -> str:
    """Полный seed из кэша. Пусто — `seed-secret-missing`: sync не угадывает URL."""
    if not qhash:
        return redacted
    full = seeds.get(f"{redacted}#{qhash}", "")
    if full and redact_url(full) == redacted and query_sha256(full, key) == qhash:
        return full
    return ""


# ---------------------------------------------------------------- slug из URL

_SLUG_EXT = re.compile(r"\.(?:html?|xhtml|php|asp|aspx|jsp|cgi)$", re.I)


def slug_from_url(url: str) -> str:
    """Понятное имя папки из конечного URL (RFC §3.3), без хеша коллизии."""
    path = urllib.parse.urlsplit(url).path or "/"
    segment = ""
    for part in reversed([p for p in path.split("/") if p]):
        segment = part
        break
    if not segment:
        segment = urllib.parse.urlsplit(url).hostname or "page"
    try:
        segment = urllib.parse.unquote(segment, errors="replace")
    except Exception:
        pass
    segment = _SLUG_EXT.sub("", segment)
    # Cf (zero-width, bidi, isolates) и управляющие — вон; пробелы становятся дефисом.
    segment = "".join(ch for ch in segment if ord(ch) >= 32 and ord(ch) != 127
                      and __import__("unicodedata").category(ch) != "Cf")
    segment = re.sub(r"[\s]+", "-", segment).strip("-.")
    if segment[:1] in (".", "_"):
        segment = "p-" + segment
    out = portable_name(segment, sep="-", max_chars=80)
    if not out or out in (".", ".."):
        out = "page"
    return out


def unique_slug(base: str, page: str, taken: set) -> str:
    """Свободное имя в наборе родителя; занятое получает хвост id 8/12/16 hex."""
    cand = base
    if cand.casefold() not in taken:
        taken.add(cand.casefold())
        return cand
    for n in (8, 12, 16):
        tail = page[:n].lower()
        cand = portable_name(f"{base}-{tail}", sep="-", max_chars=80) or f"page-{tail}"
        if cand.casefold() not in taken:
            taken.add(cand.casefold())
            return cand
    tail = hashlib.sha1(page.encode()).hexdigest()[:16]
    cand = f"{base}-{tail}"[:80]
    taken.add(cand.casefold())
    return cand


_MAX_NETWORK_MINUTES = int(sys.float_info.max) // 60


def _network_minutes(value):
    match = re.fullmatch(r"([+-]?)(\d+)", value)
    if match is None:
        return int(value)
    sign, digits = match.groups()
    digits = digits.lstrip("0") or "0"
    if len(digits) > len(str(_MAX_NETWORK_MINUTES)):
        return -1 if sign == "-" else _MAX_NETWORK_MINUTES + 1
    return int(sign + digits)


def web_config(text: str) -> dict:
    """Разобранный блок `web:`: глобальные лимиты, схема и записи страниц.

    Старый конфиг (без `schema: 2`) остаётся совместимым: depth уменьшается на единицу,
    width = max_pages, domain = same_origin, лимиты источника 60/500/512/60.
    """
    body = block("\n" + text, "\nweb:", "\nprivacy:", "\natlassian:", "\nsources:",
                 "\nknowledge:", "\nproject:", "\npaths:")

    def val(key: str, default: str = "") -> str:
        m = re.search(rf"^\s{{0,2}}{key}\s*:\s*(\S.*?)\s*$", body, re.M)
        return m.group(1).strip().strip("\"'") if m else default

    def num(key: str, default: int) -> int:
        m = re.search(rf"^\s{{0,2}}{key}\s*:\s*(-?\d+)", body, re.M)
        if not m:
            return default
        try:
            return (_network_minutes if key == "max_minutes" else int)(m.group(1))
        except ValueError:
            return default

    def flag(key: str, default: bool) -> bool:
        v = val(key, "")
        if not v:
            return default
        return v.strip().lower() in ("true", "yes", "да", "1")

    def hosts(key: str) -> list:
        return [h.strip().strip("\"'") for h in config_hosts(body, key) if h.strip().strip("\"'")]

    schema = val("schema", "")
    new = schema == "2"
    entries, cur = [], None

    def flush():
        if cur and cur.get("url"):
            entries.append(cur)

    for line in body.splitlines():
        s = line.strip()
        if re.match(r"^-\s*url\s*:", s):
            flush()
            cur = {"url": re.sub(r"^-\s*url\s*:\s*", "", s).strip().strip("\"'"),
                   "trusted": False, "feed": None, "depth": None, "width": None,
                   "domain": "", "max_pages": None, "max_assets": None,
                   "max_total_mb": None, "max_disk_mb": None, "max_minutes": None,
                   "extra": {}}
            continue
        if cur is None:
            continue
        m = re.match(r"^-?\s*(\w+)\s*:\s*(.*)$", s)
        if not m:
            continue
        k, v = m.group(1), m.group(2).strip().strip("\"'")
        if k in ("max_disk_mb", "max_minutes", "max_total_mb") and len(line) - len(line.lstrip()) <= 2:
            continue
        if k == "trusted":
            cur["trusted"] = v.lower() in ("true", "yes", "да", "1")
        elif k == "feed":
            cur["feed"] = v.lower() in ("true", "yes", "да", "1")
        elif k in ("depth", "width", "max_pages", "max_assets", "max_total_mb",
                   "max_disk_mb", "max_minutes"):
            try:
                cur[k] = max(0, (_network_minutes if k == "max_minutes" else int)(v))
            except ValueError:
                pass
        elif k == "domain":
            cur["domain"] = v
        elif k == "seed_query_sha256":
            # `null`/пусто/не-хеш — «query нет»: конфиг панели читается как есть.
            digest = seed_hash(v)
            if digest:
                cur["extra"][k] = digest
        elif k != "url":
            cur["extra"][k] = v
    flush()

    old_depth = num("depth", 1)
    old_pages = num("max_pages", MAX_PAGES)
    if new:
        limits = {"max_pages": num("max_pages", 1000),
                  "max_assets": num("max_assets", 5000),
                  "max_total_mb": num("max_total_mb", 2048),
                  "max_minutes": num("max_minutes", 120),
                  "max_requests": min(1_000_000, num("max_requests", 5000)),
                  "max_disk_mb": num("max_disk_mb", 16384)}
    else:
        limits = {"max_pages": 1000, "max_assets": 5000, "max_total_mb": 2048,
                  "max_minutes": 120, "max_requests": 5000, "max_disk_mb": 16384}

    pages = []
    for e in entries:
        if new:
            depth = e["depth"] if e["depth"] is not None else 0
            width = e["width"] if e["width"] is not None else 0
            domain = e["domain"] or "registrable"
            src = {"max_pages": e["max_pages"] if e["max_pages"] is not None else 200,
                   "max_assets": e["max_assets"] if e["max_assets"] is not None else 2000,
                   "max_total_mb": e["max_total_mb"] if e["max_total_mb"] is not None else 512,
                   "max_minutes": e["max_minutes"] if e["max_minutes"] is not None else 60,
                   "max_disk_mb": e["max_disk_mb"] if e["max_disk_mb"] is not None else 16384}
        else:
            depth = max(0, old_depth - 1)
            width = min(999, old_pages)
            domain = "same_origin"
            src = {"max_pages": min(60, old_pages), "max_assets": 500,
                   "max_total_mb": 512, "max_minutes": 60, "max_disk_mb": 16384}
        pages.append({"url": e["url"], "trusted": e["trusted"], "feed": e["feed"],
                      "depth": min(999, depth), "width": min(999, width), "domain": domain,
                      "limits": src, "extra": e["extra"]})
    return {"schema": 2 if new else 1, "new": new, "depth": old_depth,
            "width": min(999, old_pages), "max_pages": old_pages,
            "assets": flag("assets", True),
            "allow_private": hosts("allow_private"),
            "allow_proxy": flag("allow_proxy", False),
            "run": limits,
            "fixed": {"max_unpacked_mb": 200, "max_memory_mb": 512, "max_crawl_delay": 5,
                      "max_convert_files": 500, "max_convert_minutes": 30},
            "pages": pages}


# ---------------------------------------------------------------- robots.txt

ROBOTS_UA = "AuroraStudio/1.0 (+local knowledge base)"
ROBOTS_TTL = 3600
MAX_CRAWL_DELAY = 5.0


def _robots_octets(text):
    """Normalize UTF-8 and unreserved escapes; %2F stays distinct from '/'."""
    def normalize(match):
        char = chr(int(match[1], 16))
        return char if char.isascii() and (char.isalnum() or char in "-._~") else match[0].upper()

    escaped = urllib.parse.quote(text, safe="/%:?#[]@!$&'()*+,;=")
    return re.sub(r"%([0-9A-Fa-f]{2})", normalize, escaped)


def _robots_regex(pattern: str):
    """Шаблон robots (`*`, `$`) → регулярное выражение по пути с query."""
    anchored = pattern.endswith("$")
    if anchored:
        pattern = pattern[:-1]
    rx = ""
    for ch in pattern:
        rx += ".*" if ch == "*" else re.escape(ch)
    return re.compile("^" + rx + ("$" if anchored else ""))


def parse_robots(text: str) -> dict:
    """{agent: {"rules": [(allow, pattern)], "delay": float}} — группы по User-Agent."""
    groups: dict = {}
    agents, rules, delay = [], [], 0.0

    def flush():
        nonlocal agents, rules, delay
        for a in agents or ["*"]:
            g = groups.setdefault(a, {"rules": [], "delay": 0.0})
            g["rules"].extend(rules)
            if delay:
                g["delay"] = max(g["delay"], delay)
        agents, rules, delay = [], [], 0.0

    for raw in (text or "").splitlines():
        line = raw.split("#", 1)[0].strip()
        if not line or ":" not in line:
            continue
        key, value = line.split(":", 1)
        key, value = key.strip().lower(), value.strip()
        if key == "user-agent":
            if rules or delay:            # новая группа после правил
                flush()
            agents.append(value.lower())
        elif key in ("allow", "disallow"):
            if not agents:
                continue
            if value:
                rules.append((key == "allow", _robots_octets(value)))
        elif key == "crawl-delay":
            try:
                delay = max(0.0, float(value.replace(",", ".")))
            except ValueError:
                pass
    if agents or rules or delay:
        flush()
    return groups


def robots_allows(groups: dict, path: str):
    """(allow, delay). Longest match; Allow побеждает на равной длине."""
    chosen = groups.get(ROBOTS_UA.lower()) or groups.get("aurorastudio") or groups.get("*")
    if not chosen:
        return True, 0.0
    path = _robots_octets(path)
    best = None
    for allow, pattern in chosen["rules"]:
        if _robots_regex(pattern).match(path):
            key = (len(pattern), allow)
            if best is None or key > best[0]:
                best = (key, allow)
    return (True if best is None else best[1]), float(chosen.get("delay") or 0)


class _RobotsDeferred(Exception):
    """A retryable policy decision, never permission to omit an asset."""

    def __init__(self, code="robots-unavailable"):
        super().__init__(code)
        self.code = code


class Robots:
    """Кэш robots на прогон: origin → (правила, загружено по `_now`)."""

    def __init__(self):
        self.cache = OrderedDict()
        self.rules = 0

    def fetch(self, origin, fetch_fn, policy, profile) -> dict | None:
        deny = {"*": {"rules": [(False, "/")], "delay": 0.0}}
        hit = self.cache.get(origin)
        if (hit and _now() - hit[1] < ROBOTS_TTL and hit[3] == profile
                and all(policy(*o[1:]) for o in hit[2])):
            self.cache.move_to_end(origin)
            return hit[0]
        groups: dict = {}
        data, err, operation, meta = fetch_fn(origin.rstrip("/") + "/robots.txt")
        if err in ("HTTP 401", "HTTP 403"):
            groups = deny
        elif err not in ("HTTP 404", "HTTP 410"):
            if err:
                print(f"     ! robots {origin} — {err}")
                return None
            try:
                body = data.decode("utf-8-sig")
            except UnicodeError:
                body = "\x00"
            ctype = meta.get("content_type", "").split(";")[0].strip().lower()
            if (meta.get("_http_status") != 200 or ctype == "text/html"
                    or (ctype and not ctype.startswith("text/")) or "\x00" in body
                    or body.lstrip().startswith("<")):
                print(f"     ! robots {origin} — ошибка сетевого ответа (не текст robots)")
                return None
            groups = parse_robots(body)
        count = sum(len(g["rules"]) for g in groups.values())
        if count > 1000:
            print(f"     ! robots {origin} — превышен предел правил")
            return None
        operation.check()
        old = self.cache.pop(origin, None)
        self.rules += count - (old[4] if old else 0)
        self.cache[origin] = (groups, _now(), operation.origins, profile, count)
        while len(self.cache) > 10_000 or self.rules > 100_000:
            self.rules -= self.cache.popitem(last=False)[1][4]
        return groups

    def check(self, url, fetch_fn, policy, profile, *, require_rules=False) -> tuple:
        """(allow, delay) для URL; origin берётся из него."""
        o = url_origin(url)
        if not o:
            return False, 0.0
        origin = origin_text(o)
        groups = self.fetch(origin, fetch_fn, policy, profile)
        if groups is None:
            if require_rules:
                raise _RobotsDeferred
            return False, 0.0
        sp = urllib.parse.urlsplit(url)
        path = (sp.path or "/") + (("?" + sp.query) if sp.query else "")
        return robots_allows(groups, path)


class Stop(Exception):
    """Прогон остановлен лимитом; `reason` — `source-*`/`run-*`/`disk-budget`."""

    def __init__(self, reason: str):
        super().__init__(reason)
        self.reason = reason


class _AssetCountStop(Stop):
    """This isolated limit stops attachments, not the rest of the crawl."""


class Budget:
    """Счётчики прогона и источника. Один Stop на прогон; побеждает первый исчерпанный."""

    def __init__(self, run: dict, source: dict, allow_private=(), start=None):
        self.run = dict(run)
        self.source = dict(source)
        self.pages = self.assets = self.requests = 0
        self.bytes = 0
        self.robots_bytes = 0
        self.unknown_response = False
        self.network_interrupted = False
        self.cancelled = False
        self.response_error_status = "error"
        self.src_pages = self.src_assets = 0
        self.src_bytes = 0
        self.t0 = start if start is not None else _now()
        self.src_t0 = self.t0
        self.allow_private = list(allow_private)
        self.stop = ""
        self.first_stop = ""

    def defer_sigint(self, *_):
        self.cancelled = True

    def _hit(self, reason: str):
        self.first_stop = self.first_stop or self.stop or reason
        self.stop = self.first_stop
        raise Stop(self.stop)

    @staticmethod
    def _bound(configured, absolute):
        """Меньшая положительная граница: настроенная и абсолютная (RFC 0020 §4.3).

        Ноль снимает только свою границу: `0` у прогона не отменяет независимого предела
        источника, а абсолют не расширяется настройкой.
        """
        bounds = [b for b in (configured, absolute) if b and b > 0]
        return min(bounds) if bounds else 0

    def page(self, source: bool = True):
        self.pages += 1
        self.src_pages += 1
        lim = self.source.get("max_pages", 0)
        if source and lim and self.src_pages > lim:
            self._hit("source-pages")
        lim = self.run.get("max_pages", 0)
        if lim and self.pages > lim:
            self._hit("run-pages")
        if self.pages > ABS_PAGES:
            self._hit("abs-pages")

    def asset(self, source: bool = True):
        self.assets += 1
        self.src_assets += 1
        lim = self.source.get("max_assets", 0)
        if source and lim and self.src_assets > lim:
            self.first_stop = self.first_stop or "source-assets"
            raise _AssetCountStop(self.first_stop)
        lim = self.run.get("max_assets", 0)
        if lim and self.assets > lim:
            self.first_stop = self.first_stop or "run-assets"
            raise _AssetCountStop(self.first_stop)

    def request_check(self):
        configured = self.run.get("max_requests", 0)
        lim = self._bound(configured, ABS_REQUESTS)
        if lim and self.requests >= lim:
            self._hit("run-requests" if configured and configured <= ABS_REQUESTS else "abs-requests")

    def deadlines(self):
        reasons = [(start + limits["max_minutes"] * 60, reason) for start, limits, reason in
                   ((self.src_t0, self.source, "source-time"), (self.t0, self.run, "run-time"))
                   if limits.get("max_minutes")]
        reasons.append((self.t0 + ABS_MINUTES * 60, "abs-time"))
        return reasons

    def time_check(self):
        if self.stop:
            raise Stop(self.stop)
        first = min(self.deadlines(), key=lambda item: item[0], default=None)
        if first and _now() >= first[0]:
            self._hit(first[1])

    def byte_room(self):
        caps = [(limits["max_total_mb"] * 1024**2 - used, reason) for limits, used, reason in
                ((self.source, self.src_bytes, "source-bytes"), (self.run, self.bytes, "run-bytes"))
                if limits.get("max_total_mb")]
        caps.append((ABS_NETWORK_MB * 1024**2 - self.bytes, "abs-bytes"))
        return min(caps, key=lambda item: item[0], default=(float("inf"), ""))

    def new_source(self, limits: dict):
        self.source = dict(limits)
        self.src_pages = self.src_assets = self.src_bytes = 0
        self.src_t0 = _now()


class _NetworkDeadline(Exception):
    pass


class _UnknownResponse(Exception):
    """No demonstrable payload count for one admitted read; the run cannot continue."""


_UNKNOWN_RESPONSE = "ошибка сетевого ответа: расход байтов неизвестен"
# Ровно эта строка заменяет `**Next:**` в неподтверждённом образе (ADR-070 п. 11).
_CONTINUATION_MARKER = "**Continuation:** не подтверждено этим отчётом"
# The accepted QA-02 report form is enabled for this integration. Without it,
# unknown response consumption must leave the previous report untouched.
_NETWORK_CONTINUATION_REPORT = True


class _NetworkOperation:
    def __init__(self, budget, timeout, *, robots=False, parent=None, policy=None, redirect=None):
        self.budget = budget
        self.robots = robots
        self.policy = policy
        self.redirect = redirect
        self.staged_body = None
        self.relative = timeout
        self.origins = set()
        reasons = budget.deadlines()
        if parent is not None:
            reasons.append((parent.deadline, parent.reason))
        reasons.append((_now() + (timeout if robots else TOTAL_TIMEOUT_FACTOR * timeout),
                        "robots-timeout" if robots else "body-deadline"))
        self.deadline, self.reason = min(reasons, key=lambda item: item[0])

    def check(self):
        if self.budget.cancelled:
            raise KeyboardInterrupt
        if self.budget.unknown_response:
            raise _UnknownResponse(_UNKNOWN_RESPONSE)
        if self.budget.stop:
            raise Stop(self.budget.stop)
        left = self.deadline - _now()
        if left <= 0:
            if self.reason in ("source-time", "run-time"):
                self.budget._hit(self.reason)
            raise _NetworkDeadline(self.reason)
        return left

    def timeout(self, relative):
        return min(self.check(), self.relative if relative is None else relative)

    def room(self):
        left, reason = self.budget.byte_room()
        if left <= 0:
            self.budget._hit(reason)
        return left

    def preflight(self):
        self.check()
        self.room()
        self.budget.request_check()

    def admit_send(self):
        self.preflight()
        self.budget.requests += 1

    def count(self, size, room, reason):
        self.budget.bytes += size
        self.budget.src_bytes += size
        if self.robots:
            self.budget.robots_bytes += size
        room -= size
        if room < 0:
            self.budget._hit(reason)
        return room

    def check_url(self, url):
        self.check()
        origin = url_origin(url)
        if not origin or (self.policy and not self.policy(*origin[1:])):
            raise _common.EgressRefused("forbidden-domain")
        self.origins.add(origin)

    def before_redirect(self, url):
        if self.redirect:
            self.redirect(url, self)

    def pause(self, seconds):
        if self.check() <= seconds:
            return False
        if seconds:
            with _interruptible_network_pause(self.budget):
                time.sleep(seconds)
            self.check()
        return True


class Lock:
    """Один писатель: `.aurora/state/web-sync.lock` (PID, хост, время); старый > 6 ч снимается."""

    def __init__(self, path: str = LOCK_FILE):
        self.path = path
        self.held = False
        self.area = None
        self.identity = None

    def acquire(self) -> bool:
        path = os.path.abspath(self.path)
        try:
            before = _physical_lstat(path)
        except FileNotFoundError:
            pass
        else:
            if time.time() - before.st_mtime < 6 * 3600:
                return False
            if self.area:
                if not self.area.unlink(path, expected=_file_identity(before)):
                    return False
            else:
                try:
                    os.unlink(path)
                except OSError:
                    return False
        if self.area:
            self.area.ensure_dir(os.path.dirname(path))
            open_flag = self.area.open
        else:
            # Вне конвейера публикации (перенос зеркала) staging-обвязки нет:
            # тот же lock, но обычным атомарным create.
            os.makedirs(os.path.dirname(path), exist_ok=True)
            open_flag = os.open
        try:
            fd = open_flag(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
        except FileExistsError:
            return False
        self._write_lock(fd)
        return True

    def _write_lock(self, fd):
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            self.identity = (self.area.win.fd_identity(f.fileno()) if self.area and self.area.win
                             else _file_identity(os.fstat(f.fileno()))[:2])
            self.held = True
            json.dump({"pid": os.getpid(), "host": socket.gethostname(),
                       "at": int(time.time())}, f)
        self.held = True

    def release(self) -> None:
        if self.held:
            path = os.path.abspath(self.path)
            if self.area:
                removed = (self.area._win_unlink(path, None, None, native_id=self.identity)
                           if self.area.win
                           else self.area.unlink(path, expected=self.identity))
                if not removed:
                    raise _UnsafePublicationPath("изменился ID файла lock")
            else:
                try:
                    if _file_identity(os.lstat(path))[:2] != self.identity:
                        raise _UnsafePublicationPath("изменился ID файла lock")
                    os.unlink(path)
                except FileNotFoundError:
                    pass
            self.held = False


# ---------------------------------------------------------------- дерево и транзакция

def _stored_kind(src: str, dst: str) -> str:
    """`link`, если байты общие (один inode), иначе `copy`: манифест не должен врать."""
    try:
        return "link" if os.path.samefile(src, dst) else "copy"
    except OSError:
        return "copy"


def _atomic_write(root: str, rel: str, data, binary: bool = False) -> bool:
    """temp+`os.replace` внутри `root`; перед create/replace — `real_inside`."""
    full = real_inside(root, rel)
    if not full:
        return False
    try:
        os.makedirs(os.path.dirname(full), exist_ok=True)
    except OSError as exc:
        if _disk_full(exc):
            raise
        return False
    if not real_inside(root, rel):
        return False
    tmp = full + ".part"
    try:
        if binary:
            with open(tmp, "wb") as f:
                f.write(data)
        else:
            with open(tmp, "w", encoding="utf-8", newline="\n") as f:
                f.write(data)
        os.replace(tmp, full)
        return True
    except OSError as exc:
        try:
            os.remove(tmp)
        except OSError:
            pass
        if _disk_full(exc):
            raise
        return False


def _disk_full(exc):
    return exc.errno == errno.ENOSPC or getattr(exc, "winerror", None) in (39, 112)


class _UnsafePublicationPath(OSError):
    pass


class _MovedPublicationDirectory(_UnsafePublicationPath):
    pass


class _AssetDownloadError(OSError):
    pass


class _AssetStageIO(Exception):
    def __init__(self, error):
        self.error = error


class _DiskLimit(Stop):
    def __init__(self):
        super().__init__("disk-budget")
class _ReportRefusal(Stop):
    """Отчёт не проходит допуск (RFC 0020 §4.2): прежний журнал и курсор неизменны, RC2."""

    def __init__(self, reason: str):
        super().__init__(reason)
        self.reason = reason
class _DiskVolumeUnverified(OSError):
    """Том или его привязка не подтверждены: допуска нет, а не нулевой оценки."""

    def __init__(self, code="disk-volume-unverified"):
        super().__init__(code)
        self.code = code
def volume_available(path):
    """Свободные байты тома `path`; None — остаток невозможно измерить.

    `f_bavail` (не `f_bfree`): это то, чем реально может воспользоваться обычный
    пользователь, а не всё, что осталось включая резерв root.

    Пробел платформы: `os.statvfs` есть только на POSIX. На нативной Windows остаток
    надо брать из `GetDiskFreeSpaceExW` удерживаемого каталога, а цепь тома — из
    reparse-данных junction; на macOS это не проверяется и синтетикой не подменяется
    (RFC 0020 AC-7, ревью 0cf002fe B04).
    """
    try:
        usage = os.statvfs(path)
    except OSError:
        return None
    block = usage.f_frsize or usage.f_bsize
    if not block:
        return None
    return int(usage.f_bavail) * int(block)
def volume_bind(path):
    """Физическая привязка тома: `(st_dev, st_ino)` ближайшего существующего предка.

    Цель ещё может не существовать: проверяется ближайший существующий предок и
    названный хвост отсутствующих компонентов. Пробных объектов нет, ссылки и
    junction не раскрываются: `os.stat` идёт с `follow_symlinks=False` там, где объект
    уже есть, а имя тома как доказательство не используется.
    """
    target = os.path.abspath(path)
    tail = []
    here = target
    while not os.path.lexists(here):
        parent = os.path.dirname(here)
        if parent == here:
            raise _DiskVolumeUnverified()
        tail.append(os.path.basename(here))
        here = parent
    if os.path.islink(here) and here == target:
        raise _DiskVolumeUnverified()
    try:
        info = os.lstat(here)
    except OSError:
        raise _DiskVolumeUnverified() from None
    # `dev` — номер тома, а не путь: два пути на одном томе делят одно свободное место,
    # и их вклады обязаны складываться, а не считаться независимыми томами.
    return {"path": here, "bind": (info.st_dev, info.st_ino), "dev": info.st_dev,
            "missing_tail": list(reversed(tail))}
def disk_admission(targets, *, reserve_mib=DISK_ADMIT_RESERVE_MIB, copies=(), extra=()):
    """Допуск по свободному месту для каждого задействованного тома (RFC 0020 §4.3).

    `targets` — пути, на которых прогон пишет; `copies` — `(путь, верхняя граница байтов
    физически занятого места копии на её пике)` для `--verify`; `extra` — `(путь, байты)`
    не покрытого `copies` запаса `Uᵥ` (staging, параллельно занятые temp, округление
    блоков, метаданные): добавляется к порогу того тома, куда указывает путь.

    Порог тома: `256 МиБ + Σ Dᵢ + Uᵥ`. На одном томе вклады двух копий складываются,
    запас считается один раз. Возвращает список записей по томам: порог, измеренный
    остаток, исход (`ok`, `disk-low`, `disk-volume-unverified`, `disk-space-unverified`).
    Сетевые байты за дисковые не подставляются: для копии без доказанной границы допуска нет.
    """
    volumes: dict = {}

    def entry(path):
        key = os.path.normcase(os.path.abspath(path))
        if key in volumes:
            return volumes[key]
        row = {"path": path, "verified": False, "available": None, "copies": 0, "extra": 0}
        try:
            bind = volume_bind(path)
            row["verified"] = True
            row["bind"] = bind["bind"]
            row["dev"] = bind["dev"]
            row["anchor"] = bind["path"]
            row["missing_tail"] = bind["missing_tail"]
            row["available"] = volume_available(bind["path"])
        except _DiskVolumeUnverified:
            pass
        volumes[key] = row
        return row

    for path in targets:
        entry(path)
    for path, bound in copies:
        row = entry(path)
        if not isinstance(bound, int) or bound < 0:
            row["copies_unbounded"] = True
        row["copies"] += max(0, bound if isinstance(bound, int) else 0)
    for path, mib in extra:
        entry(path)["extra"] += max(0, int(mib)) * 1024**2
    reserve = reserve_mib * 1024**2
    # Группировка по фактическому тому, а не по строке пути: цель, кэш, temp и state
    # почти всегда лежат на одном томе и делят один остаток. Без привязки к устройству
    # один и тот же остаток засчитывается несколько раз как независимые тома (B04).
    merged: dict = {}
    rows: list = []
    for row in volumes.values():
        key = row.get("dev") if row.get("dev") is not None else ("path:" + str(row["path"]))
        keep = merged.get(key)
        if keep is not None:
            keep["copies"] += row["copies"]
            keep["extra"] += row["extra"]
            if row.get("copies_unbounded"):
                keep["copies_unbounded"] = True
            continue
        merged[key] = row
        rows.append(row)
    for row in rows:
        row["reserve"] = reserve + row["extra"]
        row["threshold"] = row["reserve"] + row["copies"]
        if not row["verified"]:
            row["result"] = "disk-volume-unverified"
        elif row["available"] is None or row.get("copies_unbounded"):
            row["result"] = "disk-space-unverified"
        elif row["available"] < row["threshold"]:
            row["result"] = "disk-low"
        else:
            row["result"] = "ok"
    return rows
def disk_admission_report(rows) -> str:
    """Сообщение допуска: порог и измеренный остаток при нехватке, отдельная причина при
    неизвестном. Чужой том не раскрывается: названа только причина и числа."""
    parts = []
    for row in rows:
        if row["result"] == "ok":
            continue
        if row["result"] == "disk-low":
            parts.append(f"{row['result']}: свободно {row['available']} Б, требуется не меньше "
                         f"{row['threshold']} Б (запас {row['reserve']} Б)")
        else:
            parts.append(f"{row['result']}: том или остаток не подтверждены — допуска нет")
    return "; ".join(parts)
def disk_admission_bindings(rows) -> dict:
    """Физические привязки допуска: `{нормализованный путь: (привязка тома, привязка цели)}.

    Повторная проверка под владением сравнивает именно их: изменившаяся цель допуск
    не наследует.
    """
    out = {}
    for row in rows:
        target = os.path.normcase(os.path.abspath(row["path"]))
        goal = volume_bind(row["path"]) if row["verified"] else None
        out[target] = (row.get("bind"), None if goal is None else goal["bind"])
    return out
def disk_admission_recheck(rows, bind=None) -> str:
    """Расхождение физической привязки после допуска (RFC 0020 §4.3): пустая строка — совпало.

    Сверяется якорь допуска — ближайший существовавший на момент допуска каталог. Цель после
    допуска вправе появиться: это не расхождение. Расхождение — когда сам якорь перестал быть
    тем же объектом (перемонтирован, заменён ссылкой или исчез): изменившаяся цель допуск
    не наследует.

    `bind` — способ получить привязку по пути (по умолчанию `volume_bind`); параметр нужен
    проверкам, которые моделируют смонтированный иначе том без перемонтирования настоящего.
    """
    probe = bind or volume_bind
    for row in rows:
        try:
            goal = probe(row.get("anchor") or row["path"])
        except _DiskVolumeUnverified:
            return "disk-volume-unverified"
        if goal["bind"] != row.get("bind"):
            return "disk-volume-unverified"
    return ""
def verify_copy_bound(opt):
    """Консервативная граница `Dᵢ` физически занятого места одной копии `--verify` на пике.

    Выведена из применимого `max_disk_mb` прогона: учёт диска (`DiskBudget.record`) покрывает
    установленные байты зеркала и артефактов, включая отчёт. `0` снимает run-квоту диска —
    доказуемой конечной границы нет, а не нулевая оценка (RFC 0020 §4.3).
    """
    cap = ((opt or {}).get("run") or {}).get("max_disk_mb")
    if not isinstance(cap, int) or isinstance(cap, bool) or cap <= 0:
        return None
    return cap * 1024**2
def verify_disk_admission(opt, out, temp_root=None):
    """Допуск `--verify`: физические места обеих копий и их temp проверяются до
    `TemporaryDirectory`, отдельно от штатной цели (RFC 0020 §4.3).

    Обе копии удерживаются до сравнения и лежат в одном temp: на temp-томе их вклады
    складываются, `Uᵥ` считается один раз. Штатная цель проверяется отдельно и только на
    запас: `verify` пишет в temp, а не в неё. При общем томе вклады те же и запас один раз.

    `temp_root` — корень temp, который будет использован (CLI передаёт его заранее, чтобы
    допуск случился до создания каталога). Без него берётся `tempfile.gettempdir()`.
    """
    temp_root = os.path.abspath(temp_root or tempfile.gettempdir())
    bound = verify_copy_bound(opt)
    rows = disk_admission([out, STATE_DIR, CACHE_DIR, os.path.dirname(LOCK_FILE), temp_root],
                          copies=[(temp_root, bound), (temp_root, bound)],
                          extra=[(temp_root, DISK_VERIFY_RESERVE_MIB)])
    return disk_admission_report(rows), rows


class _PriorReportTooLarge(OSError):
    pass


class _PriorReportRowsExceeded(OSError):
    pass


class _PriorRowUnrepresentable(OSError):
    pass


class _BoundedPriorStream(io.RawIOBase):
    """Счётчик фактически прочитанных байтов прежнего журнала.

    Ограничение держит именно прочитанное, а не заявленный `st_size`: размер может
    разойтись с потоком. Больше `REPORT_BYTES_MAX + 1` байт не читается никогда.
    """

    def __init__(self, stream):
        super().__init__()
        self._stream = stream
        self.read_total = 0

    def readable(self):
        return True

    def readinto(self, view):
        room = REPORT_BYTES_MAX + 1 - self.read_total
        if room <= 0:
            raise _PriorReportTooLarge(self.read_total)
        data = self._stream.read(min(len(view), room))
        size = len(data)
        if size:
            view[:size] = data
            self.read_total += size
            if self.read_total > REPORT_BYTES_MAX:
                raise _PriorReportTooLarge(self.read_total)
        return size


class _BoundedReportMirror(SiteMirror):
    def __init__(self, out, area):
        super().__init__(out)
        self.area = area
        # Промежуточный образ установлен и подтверждён этим же прогоном: перечитывать
        # журнал ради финального образа нельзя (см. `state_merge`).
        self.image_installed = False

    @staticmethod
    def split_row(line):
        """Ячейки строки журнала: снимается ровно один внешний разделитель с каждой стороны.

        `line.strip().strip("|")` убирает все подряд идущие `|`, поэтому пустое ведущее
        или замыкающее поле компактной строки теряется: байты
        `|1|id|https://site.example/a|b|1234567890123456|no|0|-|p/index.md||`
        разбирались девятью полями вместо десяти. `cells[3]` переставал быть `Query`,
        правило длины `Query` сдвиг не видело, и отказ по числу полей не звучал.
        Внешние отбивки — структурные, а не содержательные: их ровно по одной,
        а пустое крайнее поле обязано дойти до проверки числа полей.

        Обычная отбивка (`| a | b |`) читается как раньше: после `strip()` строка
        начинается и заканчивается пробелом вокруг одного `|`, поэтому разбор не
        меняется. Строки прежнего плоского журнала и адреса с `%7C` — тоже.
        """
        text = line.strip()
        if text.startswith("|"):
            text = text[1:]
        if text.endswith("|"):
            text = text[:-1]
        return [c.strip() for c in text.split("|")]

    def state_merge(self):
        """Слияние финального образа без перечитывания уже установленного образа.

        ADR-070 п. 11: успех — ровно две атомарные замены. Между ними установлен
        промежуточный образ, поэтому перечитывать журнал ради финального образа —
        значит перечитывать байты, которые этот же прогон только что записал. Итоговые
        строки от этого не меняются (база слияния уже свёрнута допуском), а проверка
        сохранённой строки прозвучала бы уже после подтверждения курсора: буквальный
        `|` в только что записанном `URL` был бы обнаружен как нечитаемый слишком
        поздно, когда откатить подтверждённый курсор нельзя. Поэтому после установки
        подтверждённого образа базой слияния служит множество строк, принятое допуском.

        До установки (начальный допуск и промежуточный образ) база — прежний журнал
        с диска: строки `kept`/`stale` обязаны пережить прогон как раньше.
        """
        if not self.image_installed:
            return super().state_merge()
        merged = dict(self.merged)
        for rec in self.rows:
            merged[rec.get("id") or f"path:{rec.get('rel', '')}"] = dict(rec)
        self.merged = {k: v for k, v in merged.items()
                       if os.path.isfile(os.path.join(self.out, v.get("rel", "")))}
        self.rows = list(self.merged.values())
        return self.rows

    def state_cells(self):
        # Count the entire on-disk image before parsing lines. The table parser
        # intentionally ignores diagnostics; they still occupy physical bytes.
        path = self.area.check(self.state_path)
        try:
            stream = self.area.read(path, binary=True)
        except FileNotFoundError:
            return []
        with stream:
            size = os.fstat(stream.fileno()).st_size
            if size > REPORT_BYTES_MAX:
                raise _PriorReportTooLarge(size)
            # Потоковое чтение вместо снимка всего файла: промежуточный образ второго
            # прохода держит диагностический блок пропущенных вложений, и его байты не
            # обязаны становиться пиком памяти. Ограничение фактического чтения, проверка
            # размера, отсутствие перехода по ссылкам и разделение строк сохранены.
            reader = _BoundedPriorStream(stream)
            columns = [c.strip() for c in self.columns]
            rows = []
            # Keep Mirror.state_cells' legacy whitespace and UTF-8 semantics.
            with io.TextIOWrapper(io.BufferedReader(reader),
                                  encoding="utf-8", errors="ignore") as lines:
                for line in lines:
                    if line.startswith("|") and not line.startswith("|---"):
                        cells = self.split_row(line)
                        if cells != columns:
                            # Физическая строка журнала считается до дедупликации по ID и
                            # до разбора остального файла: `previous()` сворачивает строки
                            # с одним ID в одну, а пишется журнал по физическим строкам
                            # слияния. 100 001 физическая строка — отказ до того, как
                            # строка добавлена: иначе допуск пропустил бы журнал, который
                            # нечем записать. Байты диагностических блоков учитываются
                            # отдельно: они не строки таблицы.
                            if len(rows) + 1 > REPORT_ROWS_MAX:
                                raise _PriorReportRowsExceeded(len(rows) + 1)
                            self._check_saved_row(cells)
                            rows.append(cells)
            return rows

    @staticmethod
    def _check_saved_row(cells):
        """Сохранённая строка прежнего журнала обязана пережить перечитывание без потерь.

        Две причины отказа. Лишних полей быть не может: буквальный `|` в сохранённых
        `URL` или `Local Path` сдвигает поля ещё до `previous()`, `cells[3]`
        перестаёт быть `Query`, и правило длины `Query` такую строку не увидело бы.
        Сдвиг определяется по числу полей, а не по одной ячейке. Строка прежнего
        формата (полей меньше) `previous()` не читает — её перечитывание штатно.
        Пустое ведущее поле при полном наборе — тот же сдвиг с другого края: номер
        строки пишется всегда (`state_rows` нумерует с 1), поэтому пустой `#` значит,
        что поля съехали влево, и `previous()` прочитал бы `URL` вместо `Page ID`.
        `Query` длиннее `REPORT_QUERY_MAX` — единственное поле, которое
        `SiteMirror.row_cells` усекает: молчаливое усечение потеряло бы различие двух
        страниц.

        Отказ — до дедупликации по ID, до сети, кэша и любых мутаций, в обычном и
        компактном режимах одинаково: это перечитывание прежнего образа, а не новое
        ограничение записи. Причина не раскрывает сохранённое значение.
        """
        if len(cells) > len(SiteMirror.columns):
            raise _PriorRowUnrepresentable()
        if len(cells) != len(SiteMirror.columns):
            return
        if not cells[0] or len(cells[3]) > REPORT_QUERY_MAX:
            raise _PriorRowUnrepresentable()


class ReportBudget:
    """Допуск отчёта (RFC 0020 §4.2, AC-4, решение владельца 1A).

    Единственный источник правды для отчёта: те же строки, что считает допуск, пишет
    `_write_journal`. Считает оба устанавливаемых образа: с `Continuation` и с
    подтверждённым `Next`. Порог строгий и не зависит от геометрии: до 100 000 строк
    данных и до 20 000 000 байт UTF-8 включительно в каждом образе, с учётом шапки,
    LF, счётчиков, диагностических блоков и сохранённых `kept`/`stale`.

    Дельты считаются по идентичности строки: сериализованный размер хранится на строку,
    весь отчёт на страницу не сериализуется. Усечения и подстановки значения нет:
    вместо них отказ. Резерв одной единицы работы берётся до её допуска верхней
    границей, фактические значения сверяются перед мутацией.
    """

    def __init__(self, mirror, *, compact=False, rows_max=None, bytes_max=None, digits=None):
        # Пороги читаются в момент вызова, а не в момент определения класса: тест сверяет
        # отказ на малых границах, не переписывая класс и не подменяя сам допуск.
        self.mirror = mirror
        self.compact = compact
        self.rows_max = REPORT_ROWS_MAX if rows_max is None else rows_max
        self.bytes_max = REPORT_BYTES_MAX if bytes_max is None else bytes_max
        self.digits = REPORT_DIGITS if digits is None else digits
        self.columns = mirror.columns
        self.rows: dict = {}      # идентичность строки -> байты сериализованной строки
        self.row_total = 0        # байты всех строк данных: свёрка допуска за O(1)
        self.head: list = []      # строки шапки (без счётчика страниц)
        self.extra: list = []     # **Attachments**, **Stop**
        self.skip_bytes = 0       # блоки пропущенных вложений
        self._skip_reserve = 0    # резерв байтов пропущенных вложений незакрытых единиц
        self._head_reserve = 0    # резерв строк вне таблицы, растущий с единицами работы
        self._reserves: dict = {}   # ключ резерва -> байты строки до резерва (None = строки не было)
        self.problem = ""
        self.initial_stop = ""
        self.exact = 0            # точные байты худшей формы после финальной сверки
        self.prior_rows = 0       # физических строк прежнего журнала при отказе по строкам

    # ------------------------------------------------------------- сериализация
    @staticmethod
    def line_bytes(text) -> int:
        """Байты строки вместе с LF: отчёт собирается построчно."""
        return len(str(text).encode("utf-8")) + 1

    def data_row(self, cells) -> str:
        """Строка данных: сериализация зеркала, а не своя копия (см. `SiteMirror.data_row`)."""
        return self.mirror.data_row(cells)

    @staticmethod
    def row_key(rec) -> str:
        """Идентичность строки: та же, что у слияния журнала."""
        return str(rec.get("id") or f"path:{rec.get('rel', '')}")

    def unrepresentable(self, cells) -> bool:
        """Строка непредставима, если ячейка разрушает таблицу: `|` или перевод строки.

        Только компактный режим (RFC 0020 §4.2, ADR-073 п. 3): в нём нет отбивки,
        поэтому ведущий или замыкающий пробел ячейки был бы потерян при разборе.
        Обычный режим остаётся как есть — RFC прямо запрещает переписывать его
        поведение, а отказ в обычном режиме был бы новым ограничением сверх
        утверждённого контракта.
        """
        if not self.compact:
            return False
        for cell in cells:
            text = str(cell)
            if any(ch in text for ch in ("|", "\n", "\r")):
                return True
            if text != text.strip():
                return True
        return False

    def row_bytes(self, cells) -> int:
        """Байты строки данных с номером максимальной ширины: резерв не зависит от позиции."""
        return self.line_bytes(self.data_row(["9" * self.digits,
                                               *[str(c) for c in cells]]))

    def _set_row(self, key, nbytes):
        self.row_total += nbytes - self.rows.get(key, 0)
        self.rows[key] = nbytes

    def _drop_row(self, key):
        self.row_total -= self.rows.pop(key, 0)

    # --------------------------------------------------------------- резерв
    def add(self, rec):
        """Фактическая строка: байты по её реальным ячейкам. Возвращает причину отказа.

        Ячейка, разрушающая таблицу, не станет представимой ни какой остановкой прогона,
        поэтому она отказ сразу (`problem`); перерасход объёма — только признак, его
        решает `final_check`.
        """
        self._add_row(rec)
        return self.check()

    def _add_row(self, rec):
        cells = self.mirror.row_cells(rec)
        if self.unrepresentable(cells):
            self.problem = self.problem or "report-row-unrepresentable"
        else:
            key = self.row_key(rec)
            self._set_row(key, self.row_bytes(cells))
            # Та же страница, что резервировалась, теперь принята: фактические байты
            # точнее верхней границы, и `release` обязан вернуть именно их, а не
            # значение до резерва (иначе принятая строка пропала бы из журнала).
            if key in self._reserves:
                self._reserves[key] = self.rows[key]

    def reserve(self, *, url, rel_max=None, status_max=None, depth="", parent=""):
        """Верхняя граница строк и байтов одной единицы работы до её допуска.

        Ячейки, неизвестные до конца единицы (итоговый адрес, путь, статус), резервируются
        верхней границей, поэтому резерв не зависит от исхода и не уменьшается при росте
        счётчика. Границы берутся из модульных констант в момент вызова, а не в момент
        определения: тест сверяет остановку на малых границах, не переписывая класс.
        Рядом резервируются байты вне таблицы, которые единица может добавить: блок
        пропущенных вложений и строку `Stop` с причиной. Возвращает причину перерасхода
        или пустую строку.

        `url` — адрес единицы работы целиком, а не обезличенный: резерв заводится по
        идентичности строки журнала (`page_id`), поэтому `add` той же страницы заменяет
        зарезервированную дельту, а не добавляет сверх неё вторую строку. При редиректе
        итоговый id отличается от запрошенного, и резерв остаётся отдельной строкой —
        это консервативное завышение, которое снимает `release`, а не недооценка.
        """
        rel_max = REPORT_LOCAL_MAX if rel_max is None else rel_max
        status_max = REPORT_STATUS_MAX if status_max is None else status_max
        cells = ["9" * 64, redact_url(url) or str(url), "9" * 16, "yes", str(depth),
                 parent or "-", "x" * rel_max, "x" * status_max]
        if self.unrepresentable(cells):
            self.problem = self.problem or "report-row-unrepresentable"
            return self.problem
        key = self.reserve_key(url)
        if key not in self._reserves:
            # Запоминается то, что было до резерва (для новой страницы — `None`),
            # чтобы `release` вернул ровно это, а не ноль и не чужую строку.
            self._reserves[key] = self.rows.get(key)
        self._set_row(key, self.row_bytes(cells))
        self._skip_reserve += REPORT_SKIP_MAX
        self._head_reserve += REPORT_HEAD_MAX
        return self.check()

    @staticmethod
    def reserve_key(url) -> str:
        """Ключ резерва: идентичность строки журнала для этого адреса.

        `row_key` принятой строки — её `id`, а `id` страницы считается из полного
        нормализованного адреса тем же `page_id`. Совпадение ключей и означает, что
        резерв — дельта существующего ID, а не соседняя строка.
        """
        return page_id(url)

    def release(self, url):
        """Закрыть резерв единицы: вернуть строке прежнее состояние.

        Если страница уже принята (`add` обновил сохранённое значение), возвращаются её
        фактические байты, а не значение до резерва. Если строки не было — она снимается.
        """
        key = self.reserve_key(url)
        if key in self._reserves:
            previous = self._reserves.pop(key)
            if previous is None:
                self._drop_row(key)
            else:
                self._set_row(key, previous)
        self._skip_reserve = max(0, self._skip_reserve - REPORT_SKIP_MAX)
        self._head_reserve = max(0, self._head_reserve - REPORT_HEAD_MAX)

    def skip_add(self, member):
        """Байты блока пропущенных вложений: в отчёт входит расжатое содержимое."""
        self.skip_bytes += int(member)

    def clear_reserves(self):
        """Снять незакрытые резервы: фактические значения уже посчитаны построчно.

        Каждая незакрытая единица возвращается к своему прежнему состоянию: новая
        строка снимается, замещённая — восстанавливается в принятых байтах.
        """
        for key, previous in list(self._reserves.items()):
            if previous is None:
                self._drop_row(key)
            else:
                self._set_row(key, previous)
        self._reserves.clear()
        self._skip_reserve = self._head_reserve = 0

    def load_previous(self):
        """Начальный образ: строки прошлого журнала (`kept`/`stale` включительно).

        Непроверяемое чтение — `report-read-failed`: нулевая оценка прошлого отчёта
        означала бы допуск без знания объёма. Превышение прошлого журнала — отказ
        сразу: работа ещё не начиналась, мутаций нет.
        """
        try:
            for rec in self.mirror.previous().values():
                self._add_row(rec)
                if self.problem:
                    return self.problem
            if not self.check():
                return ""
            # Верхняя оценка не допускает новую работу. Проверяем реальные образы
            # остановки: ни одной попытки seed, поэтому финальный хвост без Next.
            # state_parts применяет то же слияние, порядок и нумерацию, что запись.
            rows, merged = self.mirror.rows, self.mirror.merged
            try:
                head, table = self.mirror.state_parts()
            finally:
                self.mirror.rows, self.mirror.merged = rows, merged
        except _PriorReportTooLarge as exc:
            self.problem = "report-too-large"
            self.exact = exc.args[0]
            return self.problem
        except _PriorReportRowsExceeded as exc:
            self.problem = "report-too-large"
            self.prior_rows = exc.args[0]
            return self.problem
        except _PriorRowUnrepresentable:
            self.problem = "report-row-unrepresentable"
            return self.problem
        except OSError:
            self.problem = "report-read-failed"
            return self.problem
        extra = _journal_extra("report-budget", 0)
        tails = [[_CONTINUATION_MARKER], []]
        if not self.final_check(head=head, extra=extra, table=table,
                                skip_bytes=self.skip_bytes, tails=tails):
            self.initial_stop = "report-budget"
        return self.problem

    # ------------------------------------------------------------- образы
    def continuation_tail(self, requests=0, confirmed=0, robots=0, response="") -> list:
        # Счётчики резервируются максимально широими разрядами: `requests` — число запросов,
        # байтные счётчики — на 12 разрядов шире (терабайты). Умножать строку на `10**12`
        # нельзя: это попытка построить терабайтный текст, а не граница его длины.
        n = "9" * self.digits
        wide = "9" * (self.digits + 12)
        # Строки `Next` здесь нет: этот образ устанавливается и до кэша, seeds и
        # курсора (прерванный прогон), и до финального образа. `Next` обещал бы курсор,
        # который ещё не подтверждён, — продолжение названо числом подтверждённого.
        return ["**Continuation:** не подтверждено этим отчётом",
                f"**Requests:** {requests or n}",
                f"**Confirmed bytes:** {confirmed or wide}",
                f"**Robots bytes:** {robots or wide}",
                f"**Network response:** {response or 'x' * 8} · {_UNKNOWN_RESPONSE}"]

    def next_tail(self, next_seed="") -> list:
        return [f"**Next:** {next_seed or 'x' * REPORT_NEXT_MAX}"]

    def table_frame(self) -> list:
        return ["", "| " + " | ".join(self.columns) + " |", "|" + "---|" * len(self.columns)]

    def head_lines(self, count) -> list:
        return self.mirror.state_head(count)

    def final_check(self, *, head, extra, table, skip_bytes, tails) -> str:
        """Точный итог обеих устанавливаемых форм перед мутацией.

        Резерв консервативен, поэтому финальная сверка обязана сравнить фактические байты
        с порогом: пустая строка — обе формы помещаются, отказ выносится до записи.
        """
        rows = max(0, len(table) - 3)      # пустая строка, шапка колонок, разделитель
        fixed = (sum(self.line_bytes(line) for line in chain(head, extra, table))
                 + int(skip_bytes))
        self.exact = max(fixed + sum(self.line_bytes(line) for line in tail) for tail in tails)
        if rows > self.rows_max or self.exact > self.bytes_max:
            self.problem = self.problem or "report-too-large"
        return self.problem

    def form_bytes(self, tail) -> int:
        fixed = sum(self.line_bytes(line) for line in
                    chain(self.head_lines(len(self.rows)), self.extra, tail,
                          self.table_frame()))
        return (fixed + self.row_total + self.skip_bytes + self._skip_reserve
                + self._head_reserve)

    def forms(self) -> tuple:
        """Байты обоих устанавливаемых образов: (с `Continuation`, с подтверждённым `Next`)."""
        return (self.form_bytes(self.continuation_tail()),
                self.form_bytes(self.next_tail()))

    def check(self):
        """Признак перерасхода: пустая строка — оба образа помещаются.

        Это консервативная граница по ходу прогона, а не отказ: резерв завышен
        намеренно, поэтому перерасход резерва останавливает обход (`Stop`), а решение
        об отказе выносит только точная сверка `final_check` перед мутацией. Исключение
        — разрушающая таблица ячейка: её не исправит остановка, её помечает `add`.
        """
        if len(self.rows) > self.rows_max or (self.rows and max(self.forms()) > self.bytes_max):
            return "report-too-large"
        return self.problem

    def report(self) -> str:
        """Что сообщить: исход и числа. Причина одна, исходный значение не раскрывается."""
        if self.problem == "report-row-unrepresentable":
            return self.problem
        if self.problem == "report-read-failed":
            return self.problem
        # Отказ по физическим строкам прежнего журнала называет их число, а не число
        # строк после дедупликации: именно физические строки превысили порог.
        rows = max(len(self.rows), self.prior_rows)
        if self.exact:
            return (f"{self.problem}: строк {rows} из {self.rows_max}, "
                    f"байт {self.exact} из {self.bytes_max}")
        if self.prior_rows:
            return f"{self.problem}: строк {rows} из {self.rows_max}"
        cont, nxt = self.forms()
        return (f"{self.problem}: строк {rows} из {self.rows_max}, "
                f"байт {max(cont, nxt)} из {self.bytes_max} "
                f"(образы: Continuation {cont}, Next {nxt})")


@lru_cache(maxsize=1)
def _posix_mount_call():
    import ctypes as C

    libc = C.CDLL(None, use_errno=True)
    if sys.platform == "linux":
        return getattr(libc, "statx", None)
    return getattr(libc, "statfs$INODE64", libc.statfs)


def _local_volume(path):
    """Физическая область rename. st_dev одного недостаточно для Linux bind mount."""
    import ctypes as C
    import struct

    if sys.platform == "linux":
        buf = C.create_string_buffer(256)  # Linux struct statx ABI
        statx = _posix_mount_call()
        if (statx is None or statx(-100, os.fsencode(path), 0x100, 0x1000, C.byref(buf))
                or not struct.unpack_from("=I", buf)[0] & 0x1000):
            raise _UnsafePublicationPath("не подтверждён Linux mount ID")
        return struct.unpack_from("=Q", buf, 144)[0]
    if sys.platform == "darwin":
        buf = C.create_string_buffer(4096)  # Darwin struct statfs (64-bit inode ABI)
        statx = _posix_mount_call()
        if statx(os.fsencode(path), C.byref(buf)) or not struct.unpack_from("=I", buf, 64)[0] & 0x1000:
            raise _UnsafePublicationPath("не подтверждён локальный том macOS")
        return buf.raw[88:1112].split(b"\0", 1)[0]
    if os.name == "nt":
        try:
            return _windows_local_volume(path)
        except AttributeError as exc:
            raise WinFSError(errno.ENOTSUP, f"Windows volume API: {exc}") from exc
    raise _UnsafePublicationPath("не поддержана проверка локального тома")


def _require_local_linux(volume):
    if sys.platform == "linux":
        local = {"ext2", "ext3", "ext4", "xfs", "btrfs", "zfs", "f2fs", "bcachefs", "tmpfs", "overlay"}
        with open("/proc/self/mountinfo", encoding="utf-8", errors="surrogateescape") as f:
            if any(line.split(" ", 1)[0] == str(volume)
                   and line.partition(" - ")[2].split(" ", 1)[0] in local for line in f):
                return
        raise _UnsafePublicationPath("не подтверждена локальная файловая система Linux")


def _private_windows_sddl(text, sid):
    # ConvertSecurityDescriptorToStringSecurityDescriptor can abbreviate these principals.
    aliases = {"S-1-5-18": "SY", "S-1-5-19": "LS", "S-1-5-20": "NS"}
    if re.fullmatch(r"S-1-5-21(?:-\d+){3}-500", sid):
        aliases[sid] = "LA"          # встроенный Administrator
    if sid == "S-1-5-32-544":
        aliases[sid] = "BA"          # BUILTIN\Administrators
    principals = {sid, aliases.get(sid, sid)}
    return any(text == f"O:{owner}D:{flags}(A;OICI;FA;;;{ace})"
               for owner in principals for ace in principals for flags in ("P", "PAI"))


def _darwin_has_acl(path, *, fd=None):
    import ctypes as C

    libc = C.CDLL(None, use_errno=True)
    get_acl = libc.acl_get_file if fd is None else libc.acl_get_fd_np
    get_acl.restype = C.c_void_p
    acl = get_acl(os.fsencode(path) if fd is None else fd, 0x100)  # ACL_TYPE_EXTENDED
    if not acl:
        err = C.get_errno()
        if err == errno.ENOENT:  # Darwin reports no extended ACL as ENOENT.
            return False
        raise OSError(err, os.strerror(err), path)
    try:
        entry = C.c_void_p()
        result = libc.acl_get_entry(C.c_void_p(acl), 0, C.byref(entry))  # ACL_FIRST_ENTRY
        if result < 0:
            err = C.get_errno()
            if err != errno.EINVAL:  # Empty Darwin ACL.
                raise OSError(err, os.strerror(err), path)
        return result == 0  # Darwin returns 0 on success (entry found).
    finally:
        libc.acl_free(C.c_void_p(acl))


def _require_private_stage(path, *, fd=None):
    info = _physical_lstat(path) if fd is None else os.fstat(fd)
    if stat.S_ISDIR(info.st_mode):
        if (info.st_uid == os.geteuid() and stat.S_IMODE(info.st_mode) == 0o700
                and not (sys.platform == "darwin" and _darwin_has_acl(path, fd=fd))):
            return
    raise _UnsafePublicationPath(f"каталог staging не приватный: {path}")


def _physical_lstat(path):
    info = os.lstat(path)
    if (stat.S_ISLNK(info.st_mode)
            or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT):
        raise _UnsafePublicationPath(f"symlink/junction/reparse: {path}")
    return info


def _canonical_publication_root(out):
    """Физический корень зеркала: короткие имена Windows (`RUNNER~1`) и буква диска.

    Сначала проверяем литеральную цепочку на ссылки/junction, затем разрешаем
    псевдонимы ФС. Так 8.3-имя временного каталога не выглядит подменой пути,
    а настоящий reparse-точка по-прежнему отвергается до первой записи.
    """
    literal = os.path.abspath(out)
    cur = literal
    while True:
        try:
            _physical_lstat(cur)
        except FileNotFoundError:
            pass
        upper = os.path.dirname(cur)
        if upper == cur:
            break
        cur = upper
    return os.path.realpath(literal)


def _posix_fd_path(fd):
    if sys.platform == "darwin":
        import fcntl

        raw = fcntl.fcntl(fd, getattr(fcntl, "F_GETPATH", 50), bytes(1024))
        return os.fsdecode(raw.split(b"\0", 1)[0])
    if sys.platform == "linux":
        return os.readlink(f"/proc/self/fd/{fd}")
    raise OSError(errno.ENOTSUP, "путь закреплённого каталога не поддерживается")


def _posix_case_alias(expected, actual):
    """A different spelling is allowed only if the filesystem resolves both names."""
    if expected.casefold() != actual.casefold():
        return False
    while expected != actual:
        expected, left = os.path.split(expected)
        actual, right = os.path.split(actual)
        if left != right:
            a, b = os.path.join(expected, left), os.path.join(actual, right)
            if (not os.path.samestat(_physical_lstat(a), _physical_lstat(b))
                    or _local_volume(a) != _local_volume(b)):
                return False
    return True


@lru_cache(maxsize=1)
def _posix_rename_exclusive():
    """renameat with no-clobber semantics, including when restoring a FOREIGN entry."""
    import ctypes as C

    libc = C.CDLL(None, use_errno=True)
    name, flag = ('renameatx_np', 4) if sys.platform == 'darwin' else ('renameat2', 1)
    rename_call = getattr(libc, name, None)
    if rename_call is None:
        raise _UnsafePublicationPath(f"prune: {name} недоступен")
    rename_call.argtypes = (C.c_int, C.c_char_p, C.c_int, C.c_char_p, C.c_uint)
    rename_call.restype = C.c_int

    def rename(src_fd, src, dst_fd, dst):
        if rename_call(src_fd, os.fsencode(src), dst_fd, os.fsencode(dst), flag):
            error = C.get_errno()
            raise OSError(error, os.strerror(error), src, None, dst)

    return rename


def _finish_prune_cleanup(action, location):
    """Retry idempotent cleanup on SIGINT and preserve the primary failure."""
    primary = sys.exc_info()[0]
    interrupted = None
    result = None
    while True:
        try:
            result = action()
        except KeyboardInterrupt as exc:
            interrupted = exc
            continue
        except OSError as exc:
            message = f"prune: {WEB_RECOVERY_REQUIRED}; не завершена очистка: {location}: {exc}"
            if primary is None and interrupted is None:
                raise _UnsafePublicationPath(message) from exc
            print(f"web_export: {message}")
        break
    if interrupted is not None and primary is None:
        raise interrupted
    return result


_LEGACY_PRUNE_RECEIPT = '.preserved.json'
_PRUNE_ORIGIN = '.origin.json'
_PRUNE_RECORD_MAX = 32768
_PRUNE_METADATA_MAX = 16 * 1024**2


def _prune_receipt_key(physical_directory):
    return hashlib.sha256(os.fsencode(physical_directory)).hexdigest() + '.json'


@lru_cache(maxsize=1)
def _darwin_fd_mount_call():
    import ctypes as C

    libc = C.CDLL(None, use_errno=True)
    return getattr(libc, 'fstatfs$INODE64', libc.fstatfs)


def _darwin_ignores_ownership(path, fd):
    import ctypes as C
    import struct

    buf = C.create_string_buffer(4096)
    if _darwin_fd_mount_call()(fd, C.byref(buf)):
        err = C.get_errno()
        raise OSError(err, os.strerror(err), path)
    return bool(struct.unpack_from('=I', buf, 64)[0] & 0x00200000)  # MNT_IGNORE_OWNERSHIP


def _require_prune_parent_control(path, fd):
    info = os.fstat(fd)
    # On Linux the POSIX ACL write mask is reflected in the group mode bits.
    # Darwin extended ACLs and ownership-disabled mounts need separate checks.
    if (info.st_uid != os.geteuid() or info.st_mode & 0o022
            or (sys.platform == 'darwin' and (_darwin_ignores_ownership(path, fd)
                                              or _darwin_has_acl(path, fd=fd)))):
        raise _UnsafePublicationPath(f'не подтверждён исключительный контроль родителя карантина: {path}')


def _prune_receipt_snapshot(path, isolated, name):
    flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
    with os.fdopen(os.open(name, flags, dir_fd=isolated), 'rb') as stream:
        info = os.fstat(stream.fileno())
        if not stat.S_ISREG(info.st_mode) or not info.st_ino:
            raise _UnsafePublicationPath(f"неподтверждённый файл карантина: {path}")
        digest = _hash_open_asset(stream)
        current = os.stat(name, dir_fd=isolated, follow_symlinks=False)
        if (_file_identity(current) != _file_identity(info)
                or current.st_ctime_ns != info.st_ctime_ns):
            raise _UnsafePublicationPath(f"изменился файл карантина: {path}")
    return {'path': os.path.join(_posix_fd_path(isolated), name), 'dev': info.st_dev, 'inode': info.st_ino,
            'size': info.st_size, 'sha256': digest}, info


def _read_prune_receipt(directory, name):
    flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
    with os.fdopen(os.open(name, flags, dir_fd=directory), 'rb') as stream:
        info = os.fstat(stream.fileno())
        if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid()
                or stat.S_IMODE(info.st_mode) != 0o600):
            raise _UnsafePublicationPath("неподтверждённая запись карантина prune")
        try:
            data = stream.read(_PRUNE_RECORD_MAX + 1)
            if len(data) > _PRUNE_RECORD_MAX:
                raise ValueError("oversized prune receipt")
            proof = json.loads(data)
            if not isinstance(proof, dict):
                raise ValueError("invalid prune receipt")
            return proof, info
        except (ValueError, RecursionError) as exc:
            raise _UnsafePublicationPath("нечитаемая запись карантина prune") from exc


def _windows_publication_api():
    if os.name != "nt":
        return None
    try:
        return WinFS(sid=_windows_user_sid)
    except (AttributeError, ImportError, OSError) as exc:
        raise WinFSError(errno.ENOTSUP, f"Windows publication API: {exc}") from exc


@contextmanager
def _win_mutation():
    try:
        yield
    except FileNotFoundError as exc:
        raise WinFSError(errno.ENOENT, str(exc)) from exc


class _PublicationArea:
    """Read-only допуск и повторная проверка закреплённых родителей перед rename."""

    _dir_fd_supported = {os.open, os.stat, os.mkdir, os.rmdir, os.rename, os.link, os.unlink} <= os.supports_dir_fd

    def __init__(self, out):
        self.win = _windows_publication_api()
        if not self.win and (not self._dir_fd_supported or not hasattr(os, "O_NOFOLLOW")):
            raise _UnsafePublicationPath("платформа не подтверждает мутации через закреплённые каталоги")
        self.out = _canonical_publication_root(out)
        state = os.path.join(os.path.dirname(self.out), STATE_DIR) if _VERIFY else STATE_DIR
        self.base = os.path.abspath(os.path.join(state, "web-stage"))
        self.prune_receipts = os.path.abspath(os.path.join(state, 'web-preserved'))
        self.quarantine = os.path.abspath(os.path.join(state, 'web-quarantine'))
        self.prune_target = None
        self.work = None
        self.pins = {}
        self.win_pins = {}
        self.checked_ancestors = None
        near, info = self._nearest(self.base)
        self.device = info.st_dev
        self.volume = _local_volume(near)
        _require_local_linux(self.volume)
        self.check(self.out)
        # An alias must never make the private area part of the exported tree.
        for private, label in ((self.base, 'приватный staging'), (self.prune_receipts, 'приватное состояние'),
                               (self.quarantine, 'приватный карантин')):
            roots = tuple(os.path.normcase(p).casefold() for p in (self.out, private))
            if os.path.commonpath(roots) in roots:
                raise _UnsafePublicationPath(f'зеркало и {label} пересекаются')
        self.check(self.base)
        if not self.win:
            self.check(self.quarantine)
        if self.win:
            with self.directory(near, mutate=near != os.path.dirname(near)) as handle:
                self.win.require_volume(handle)
                self.win_volume = self.win_pins[os.path.normcase(near)][0]
            self.preflight(self.out)
        self.inventory = []
        self.prune_recovered = False
        self.prune_preserved = set()
        self.prune_metadata_bytes = None
        self.prune_entries = []
        self.prune_buckets = []
        self.prune_disk = None
        self.prune_limits = {}
        if os.path.lexists(self.base):
            self._require_private(self.base)

    def preflight(self, path):
        near, info = self._checked_nearest(path)
        if self.win:
            parent = near if stat.S_ISDIR(info.st_mode) else os.path.dirname(near)
            with self.directory(parent, mutate=parent != os.path.dirname(parent)):
                pass

    def admit(self):
        self.inventory = self._scan()

    @contextmanager
    def transaction(self):
        previous = self.checked_ancestors
        self.checked_ancestors = None if self.win else set()
        try:
            yield
        finally:
            self.checked_ancestors = previous

    def _nearest(self, path):
        nearest = None
        cur = path
        checked = self.checked_ancestors
        visited = []
        while True:
            try:
                info = _physical_lstat(cur)
            except FileNotFoundError:
                if os.path.normcase(cur) in self.pins or nearest is not None:
                    raise _UnsafePublicationPath(f"закреплённый путь исчез: {cur}") from None
            else:
                if nearest is None:
                    nearest = cur, info
                if cur != path and not stat.S_ISDIR(info.st_mode):
                    raise _UnsafePublicationPath(f"родитель не каталог: {cur}")
                if stat.S_ISDIR(info.st_mode):
                    self._pin(cur, info)
                    if checked is not None:
                        # Re-stat the nearest directory even on a cache hit; the leaf fd
                        # is independently verified immediately before each mutation.
                        if cur in checked:
                            break
                        visited.append(cur)
            upper = os.path.dirname(cur)
            if cur == upper:
                break
            cur = upper
        if checked is not None:
            checked.update(visited)
        return nearest

    def _pin(self, path, info):
        identity = info.st_dev, info.st_ino
        if not info.st_ino or self.pins.setdefault(os.path.normcase(path), identity) != identity:
            raise _UnsafePublicationPath(f"не подтверждена идентичность каталога: {path}")

    def _checked_nearest(self, path):
        near, info = self._nearest(path)
        if info.st_dev != self.device or _local_volume(near) != self.volume:
            raise _UnsafePublicationPath(f"другой том или область rename: {path}")
        return near, info

    def check(self, path):
        self._checked_nearest(path)
        return path

    def check_target(self, path):
        near, info = self._checked_nearest(path)
        parent = near if stat.S_ISDIR(info.st_mode) else os.path.dirname(near)
        with self.directory(parent) as fd:
            self._posix_verify(parent, fd)
        return path

    def _scan(self):
        self.check(self.base)
        if os.path.lexists(self.base):
            self._require_private(self.base)
            if os.listdir(self.base):
                raise _UnsafePublicationPath("требуется восстановление резерва")
        inventory = list(self._mirror_files())
        if not self.win:
            try:
                inventory.extend(self._quarantined_files())
            except OSError as exc:
                if WEB_RECOVERY_REQUIRED in str(exc):
                    raise
                raise _UnsafePublicationPath(f'prune: {WEB_RECOVERY_REQUIRED}: {self.quarantine}: {exc}') from exc
        return inventory

    def _mirror_files(self):
        if os.path.lexists(self.out) and not os.path.isdir(self.out):
            raise _UnsafePublicationPath("зеркало не каталог")
        stack = [self.out] if os.path.isdir(self.out) else []
        quarantines = []
        while stack:
            folder = stack.pop()
            with os.scandir(self.check(folder)) as entries:
                for entry in entries:
                    path = entry.path
                    if not self.win and self._is_prune_quarantine(entry.name):
                        quarantines.append((folder, path))
                        continue
                    if entry.name.startswith(".web-stage-") or entry.name == WEB_PUBLICATION_PENDING:
                        raise _UnsafePublicationPath("требуется восстановление резерва")
                    info = _physical_lstat(path)
                    if info.st_dev != self.device or _local_volume(path) != self.volume:
                        raise _UnsafePublicationPath(f"другой том или область rename: {path}")
                    is_dir = stat.S_ISDIR(info.st_mode)
                    if ((entry.name == ASSET_DIR and not is_dir) or
                            (is_dir and (entry.name == "index.md" or
                                         folder == self.out and entry.name == "update_log.md" or
                                         os.path.basename(folder) == ASSET_DIR and entry.name == "manifest.json"))):
                        raise _UnsafePublicationPath(f"ненадёжный тип пути зеркала: {path}")
                    if is_dir:
                        self._pin(path, info)
                        stack.append(path)
                    elif stat.S_ISREG(info.st_mode):
                        yield path, info
                    else:
                        raise _UnsafePublicationPath(f"необычный файл в зеркале: {path}")
        # All ordinary paths are admitted before any recovery mutation. Admission
        # runs under the Apply lock, and the returned paths describe the live bytes.
        for parent, path in quarantines:
            self._move_legacy_quarantine(parent, path)

    def _win_verify(self, path, handle, *, bind=False):
        identity = self.win.identity(handle)
        volume = getattr(self, 'win_volume', identity[0])
        key = os.path.normcase(path)
        if bind:
            self.win.require_local(handle)
            if not self.win.stat_identity_matches(handle, identity, self.pins[key]):
                raise _UnsafePublicationPath(f"изменился родитель Windows: {path}")
            self.win_pins.setdefault(key, identity)
        if identity[0] != volume or self.win_pins.get(key) != identity:
            raise _UnsafePublicationPath(f"не подтверждён том или file ID Windows: {path}")

    def _require_private(self, path):
        if not self.win:
            _require_private_stage(path)
        else:
            with self.directory(path, private=True):
                pass

    def _win_private(self, handle, path):
        actual = self.win.private_sddl(handle)
        if not _private_windows_sddl(actual, _windows_user_sid()):
            raise _UnsafePublicationPath(f"каталог staging не приватный: {path} ({actual})")

    def _posix_verify(self, path, fd):
        try:
            actual = _posix_fd_path(fd)
            info = _physical_lstat(path)
            same_path = actual == path or _posix_case_alias(path, actual)
        except OSError as exc:
            raise _MovedPublicationDirectory(f"не подтверждён путь закреплённого каталога: {path}") from exc
        if (not same_path or not stat.S_ISDIR(info.st_mode)
                or (info.st_dev, info.st_ino) != self.pins.get(os.path.normcase(path))):
            raise _MovedPublicationDirectory(f"изменился путь закреплённого каталога: {path}")

    @contextmanager
    def directory(self, parent, *, private=False, mutate=True):
        near, _ = self._checked_nearest(parent)
        if near != parent:
            raise FileNotFoundError(parent)
        if self.win:
            key, base = map(os.path.normcase, (parent, self.base))
            private = private or key == base or key.startswith(base + os.sep)
            with self.win.directory(parent, mutate=mutate, private=private) as handle:
                self._win_verify(parent, handle, bind=True)
                if private:
                    self._win_private(handle, parent)
                yield handle
                self._win_verify(parent, handle)
            return
        fd = os.open(parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            self._pin(parent, os.fstat(fd))
            yield fd
        finally:
            os.close(fd)

    def _mkdir(self, path, parent, private):
        with self.directory(parent) as fd:
            if self.win:
                self._win_mkdir(path, parent, fd, private)
            else:
                self._posix_verify(parent, fd)
                os.mkdir(os.path.basename(path), 0o700 if private else 0o777, dir_fd=fd)

    def ensure_dir(self, path, private=False):
        near, info = self._checked_nearest(path)
        if not stat.S_ISDIR(info.st_mode):
            raise _UnsafePublicationPath(f"путь не каталог: {near}")
        if near != path:
            parent = os.path.dirname(path)
            self.ensure_dir(parent)
            self._mkdir(path, parent, private)
            self.check(path)
        if private:
            self._require_private(path)
            self.check(path)
        return path

    def workdir(self):
        if self.work is None:
            self.ensure_dir(self.base, private=True)
            self.private_child(self.base, "run-", lambda path: setattr(self, "work", path))
        return self.work

    def private_child(self, parent, prefix, register):
        if not self.win:
            _require_private_stage(self.check(parent))
        name = prefix + secrets.token_hex(12)
        path = os.path.join(parent, name)
        with self.directory(parent, private=bool(self.win)) as fd:
            if self.win:
                self._win_private_child(path, parent, fd, register)
                return
            try:
                os.stat(name, dir_fd=fd, follow_symlinks=False)
            except FileNotFoundError:
                pass
            else:
                raise FileExistsError(path)
            try:
                self._posix_verify(parent, fd)
                os.mkdir(name, 0o700, dir_fd=fd)
                _require_private_stage(self.check(path))
                register(path)
            except KeyboardInterrupt:
                # Эксклюзивное случайное имя внутри уже приватного родителя.
                # rmdir не удалит ни чужую ссылку, ни каталог с резервом.
                try:
                    self._posix_verify(parent, fd)
                    os.rmdir(name, dir_fd=fd)
                    register(None)
                except (OSError, KeyboardInterrupt):
                    pass
                raise

    def close(self):
        if self.work:
            self.remove_stage(self.work, empty=True)

    def remove_stage(self, path, *, empty=False):
        parent = os.path.dirname(path)
        if not self.win and not empty:
            # Transaction staging is flat; never traverse an unexpected subdirectory.
            with self.directory(path) as fd:
                for name in os.listdir(fd):
                    self._posix_verify(path, fd)
                    os.unlink(name, dir_fd=fd)
        with self.directory(parent, private=bool(self.win)) as fd:
            if self.win:
                self._win_remove_stage(path, parent, fd, empty)
                return
            self._posix_rmdir(path, parent, fd, allow_nonempty=empty)

    def _posix_rmdir(self, path, parent, fd, *, allow_nonempty):
        name = os.path.basename(path)
        info = os.stat(name, dir_fd=fd, follow_symlinks=False)
        self._pin(path, info)
        self._posix_verify(parent, fd)
        try:
            os.rmdir(name, dir_fd=fd)
        except OSError as exc:
            if not allow_nonempty or exc.errno not in (errno.ENOTEMPTY, errno.EEXIST):
                raise
            return False
        return True

    def open(self, path, flags, mode=0o600):
        if self.win:
            return self._win_open(path, flags)
        parent = os.path.dirname(path)
        with self.directory(parent) as fd:
            if self.checked_ancestors is not None or flags & (os.O_CREAT | os.O_WRONLY | os.O_RDWR | os.O_TRUNC):
                self._posix_verify(parent, fd)
            return os.open(os.path.basename(path), flags | os.O_NOFOLLOW, mode, dir_fd=fd)

    def read(self, path, *, binary=False, errors=None):
        fd = self.open(path, os.O_RDONLY | getattr(os, "O_NONBLOCK", 0))
        file = os.fdopen(fd, "rb" if binary else "r", encoding=None if binary else "utf-8", errors=errors)
        if not stat.S_ISREG(os.fstat(file.fileno()).st_mode):
            file.close()
            raise _UnsafePublicationPath(f"чтение не обычного файла: {path}")
        return file

    @contextmanager
    def _pair(self, src, dst):
        self.check(src)
        self.check(dst)
        source, target = map(os.path.dirname, (src, dst))
        with self.directory(source) as src_fd:
            same = os.path.normcase(source) == os.path.normcase(target)
            with (nullcontext(src_fd) if same else self.directory(target)) as dst_fd:
                if not self.win:
                    self._posix_verify(source, src_fd)
                    if not same:
                        self._posix_verify(target, dst_fd)
                yield os.path.basename(src), os.path.basename(dst), {"src_dir_fd": src_fd, "dst_dir_fd": dst_fd}

    def replace(self, src, dst):
        installed = False

        def mark_installed():
            nonlocal installed
            installed = True

        try:
            if self.win:
                with _win_mutation():
                    self._win_transfer(src, dst, replace=True, on_install=mark_installed)
                    self.check(dst)
                return
            with self._pair(src, dst) as (old, new, fds):
                os.replace(old, new, **fds)
                installed = True
                self.check(dst)
        except (OSError, KeyboardInterrupt) as exc:
            # Do not change the error type used by publication and ENOSPC handling.
            if installed:
                exc.replacement_installed = True
            raise

    def link(self, src, dst):
        if self.win:
            with _win_mutation():
                self._win_transfer(src, dst, replace=False)
            return
        with self._pair(src, dst) as (old, new, fds):
            os.link(old, new, follow_symlinks=False, **fds)

    def unlink(self, path, *, expected=None, verified_ctime=None):
        self.check(path)
        if self.win:
            return self._win_unlink(path, expected, verified_ctime)
        parent = os.path.dirname(path)
        with self.directory(parent) as fd:
            name = os.path.basename(path)
            if verified_ctime is not None:
                opened = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=fd)
                try:
                    info = os.fstat(opened)
                    current = os.stat(name, dir_fd=fd, follow_symlinks=False)
                    if (not stat.S_ISREG(info.st_mode) or _file_identity(info) != expected
                            or info.st_ctime_ns != verified_ctime.get(expected)
                            or _file_identity(current) != expected or current.st_ctime_ns != info.st_ctime_ns):
                        return False
                    self._posix_verify(parent, fd)
                    os.unlink(name, dir_fd=fd)
                    after = os.fstat(opened)
                    if _file_identity(after) == expected and after.st_nlink == info.st_nlink - 1:
                        verified_ctime[expected] = after.st_ctime_ns
                finally:
                    os.close(opened)
                return True
            self._posix_verify(parent, fd)
            if expected is not None:
                info = os.stat(name, dir_fd=fd, follow_symlinks=False)
                if not stat.S_ISREG(info.st_mode) or _file_identity(info)[:len(expected)] != expected:
                    return False
            os.unlink(name, dir_fd=fd)
        return True

    def prune_file(self, path, expected):
        if self.win:
            return self.unlink(path, expected=expected)
        rename = _posix_rename_exclusive()
        parent, name = os.path.split(self.check(path))
        with self.directory(parent) as fd:
            self._posix_verify(parent, fd)
            _require_prune_parent_control(parent, fd)
            bucket = self._prune_bucket(parent)
            try:
                with self._private_quarantine_directory(bucket) as local, \
                        self._prune_quarantine(bucket, local) as (private, isolated):
                    return self._prune_isolated(parent, fd, name, private, isolated, expected, rename)
            finally:
                _finish_prune_cleanup(lambda: self._trim_prune_buckets(bucket), bucket)

    @contextmanager
    def _private_quarantine_directory(self, path):
        with self.directory(path) as fd:
            self._posix_verify(path, fd)
            _require_private_stage(path, fd=fd)
            _require_prune_parent_control(path, fd)
            yield fd

    def _prune_target_directory(self):
        if self.prune_target is None:
            nearest, info = self._checked_nearest(self.out)
            if not stat.S_ISDIR(info.st_mode):
                raise _UnsafePublicationPath(f'зеркало не каталог: {self.out}')
            with self.directory(nearest) as fd:
                self._posix_verify(nearest, fd)
                physical = os.path.normpath(os.path.join(_posix_fd_path(fd), os.path.relpath(self.out, os.path.abspath(nearest))))
            key = _prune_receipt_key(physical).removesuffix('.json')
            self.prune_target = os.path.join(self.quarantine, key)
        return self.prune_target

    def _prune_bucket(self, parent):
        # Mirror only the relative directory structure, never the files. The
        # entry directory itself maps an interrupted rename back to its parent.
        target = self._prune_target_directory()
        relative = os.path.relpath(parent, os.path.abspath(self.out))
        if relative == '..' or relative.startswith('..' + os.sep):
            raise _UnsafePublicationPath(f'карантин не относится к зеркалу: {parent}')
        parts = [] if relative == '.' else relative.split(os.sep)
        folder = self.quarantine
        for component in (os.path.basename(target), *parts):
            self.ensure_dir(folder, private=True)
            with self._private_quarantine_directory(folder):
                folder = os.path.join(folder, component)
        return self.ensure_dir(folder, private=True)

    @contextmanager
    def _prune_quarantine(self, bucket, fd):
        name = WEB_PRUNE_QUARANTINE + secrets.token_hex(12)
        path = os.path.join(bucket, name)
        self._posix_verify(bucket, fd)
        created = False
        try:
            try:
                os.mkdir(name, 0o700, dir_fd=fd)
                created = True
            except KeyboardInterrupt:
                # mkdir may have completed before Python delivered the signal.
                created = True
                raise
            with self._private_quarantine_directory(path) as isolated:
                try:
                    yield path, isolated
                finally:
                    _finish_prune_cleanup(lambda: self._drop_empty_prune_origin(path, isolated), path)
        finally:
            if created and path not in self.prune_preserved:
                _finish_prune_cleanup(lambda: self._clean_prune_quarantine(path, bucket, fd), path)

    def _clean_prune_quarantine(self, path, parent, fd, *, keep_nonempty=False):
        try:
            if path not in self.pins:
                # SIGINT can land after mkdir but before the initial pin.
                with self.directory(path) as isolated:
                    _require_private_stage(path, fd=isolated)
        except FileNotFoundError:
            pass  # Interrupted before creation, or no directory remains.
        else:
            self._posix_verify(parent, fd)
            _require_prune_parent_control(parent, fd)
            name = os.path.basename(path)
            expected = self.pins[os.path.normcase(path)]
            try:
                info = os.stat(name, dir_fd=fd, follow_symlinks=False)
                if not stat.S_ISDIR(info.st_mode) or (info.st_dev, info.st_ino) != expected:
                    raise _UnsafePublicationPath(f"изменился каталог карантина prune: {path}")
                os.rmdir(name, dir_fd=fd)  # Never removes a nonempty directory.
            except FileNotFoundError:
                pass
            except OSError as exc:
                if keep_nonempty and exc.errno in (errno.ENOTEMPTY, errno.EEXIST):
                    return False
                raise
        key = os.path.normcase(path)
        self.pins.pop(key, None)
        if self.checked_ancestors is not None:
            self.checked_ancestors.discard(key)
        return True

    def _trim_prune_buckets(self, bucket):
        while bucket != self.quarantine:
            parent = os.path.dirname(bucket)
            if os.path.lexists(bucket):
                with self._private_quarantine_directory(parent) as fd:
                    if not self._clean_prune_quarantine(bucket, parent, fd, keep_nonempty=True):
                        break
            bucket = parent

    def _quarantined_files(self):
        if os.path.lexists(self.quarantine):
            yield from self._prune_payload_files()
        if os.path.lexists(self.prune_receipts):
            with self._receipt_directory() as fd:
                for name in os.listdir(fd):
                    info = os.stat(name, dir_fd=fd, follow_symlinks=False)
                    if not stat.S_ISREG(info.st_mode):
                        raise _UnsafePublicationPath(f'неподтверждённое свидетельство карантина: {name}')
                    yield os.path.join(self.prune_receipts, name), info

    def _prune_payload_files(self):
        target = self._prune_target_directory()
        with self._private_quarantine_directory(self.quarantine):
            if not os.path.lexists(target):
                return
            stack = [(target, self.out)]
            while stack:
                bucket, parent = stack.pop()
                self.prune_buckets.append(bucket)
                with self._private_quarantine_directory(bucket) as fd:
                    for name in os.listdir(fd):
                        path = os.path.join(bucket, name)
                        if self._is_prune_quarantine(name):
                            self.prune_entries.append((parent, path, bucket))
                            with self._private_quarantine_directory(path) as isolated:
                                for entry in os.listdir(isolated):
                                    info = os.stat(entry, dir_fd=isolated, follow_symlinks=False)
                                    if not stat.S_ISREG(info.st_mode):
                                        raise _UnsafePublicationPath(f'неподтверждённый файл карантина: {path}/{entry}')
                                    yield os.path.join(path, entry), info
                        else:
                            stack.append((path, os.path.join(parent, name)))

    def recover_prune(self):
        for parent, path, bucket in self.prune_entries:
            with self._private_quarantine_directory(bucket) as fd:
                self._recover_prune_quarantine(parent, path, bucket, fd)
        for bucket in reversed(self.prune_buckets):
            parent = os.path.dirname(bucket)
            with self._private_quarantine_directory(parent) as fd:
                self._clean_prune_quarantine(bucket, parent, fd, keep_nonempty=True)

    def _record_prune_path(self, path, info):
        if self.prune_disk is not None:
            self.prune_disk.record(path, self.prune_limits.keys() - {None}, info)

    def _forget_prune_path(self, path):
        if self.prune_disk is not None:
            self.prune_disk.forget(path)

    def _move_legacy_quarantine(self, parent, path):
        try:
            bucket = self._prune_bucket(parent)
            name = os.path.basename(path)
            with self._private_quarantine_directory(bucket) as local, self.directory(parent) as source, \
                    self._private_quarantine_directory(path):
                self._posix_verify(bucket, local)
                self._posix_verify(parent, source)
                _require_prune_parent_control(parent, source)
                info = os.stat(name, dir_fd=source, follow_symlinks=False)
                if (info.st_dev, info.st_ino) != self.pins[os.path.normcase(path)]:
                    raise _UnsafePublicationPath(f'изменился каталог карантина prune: {path}')
                _posix_rename_exclusive()(source, name, local, name)
        except OSError as exc:
            raise _UnsafePublicationPath(f'prune: {WEB_RECOVERY_REQUIRED}: {path}: {exc}') from exc
        self.pins.pop(os.path.normcase(path), None)
        self.prune_recovered = True

    def _recover_prune_quarantine(self, parent, path, bucket, bucket_fd):
        try:
            with self._private_quarantine_directory(path) as isolated:
                self._recover_prune_entry(parent, path, bucket, bucket_fd, isolated)
        except OSError as exc:
            raise _UnsafePublicationPath(f"prune: {WEB_RECOVERY_REQUIRED}: {path}: {exc}") from exc

    @staticmethod
    def _is_prune_quarantine(name):
        return (name.startswith(WEB_PRUNE_QUARANTINE)
                and re.fullmatch(r'[0-9a-f]{24}', name[len(WEB_PRUNE_QUARANTINE):]) is not None)

    def _recover_prune_entry(self, parent, path, bucket, bucket_fd, isolated):
        names = os.listdir(isolated)
        origin = None
        if _PRUNE_ORIGIN in names:
            names.remove(_PRUNE_ORIGIN)
            if names:
                origin, _ = _read_prune_receipt(isolated, _PRUNE_ORIGIN)
        if not names:
            _finish_prune_cleanup(lambda: self._drop_empty_prune_origin(path, isolated), path)
            _finish_prune_cleanup(lambda: self._clean_prune_quarantine(path, bucket, bucket_fd), path)
            return
        legacy = _LEGACY_PRUNE_RECEIPT in names
        if legacy:
            names.remove(_LEGACY_PRUNE_RECEIPT)
        if len(names) != 1:
            raise _UnsafePublicationPath(f"неподтверждённое содержимое карантина: {path}")
        name = names[0]
        if not name.endswith('.md') or name.startswith('.') or name == 'index.md':
            raise _UnsafePublicationPath(f"неподтверждённое содержимое карантина: {path}")
        stored = os.path.join(path, name)
        if origin is not None:
            recorded_path = os.path.join(_posix_fd_path(isolated), name)
            if origin.pop('path', None) != recorded_path or set(origin) != {'mirror', 'parent'}:
                raise _UnsafePublicationPath(f'не подтверждена физическая цель карантина: {stored}')
        info = _physical_lstat(self.check(stored))
        if not stat.S_ISREG(info.st_mode):
            raise _UnsafePublicationPath(f"неподтверждённый файл карантина: {stored}")
        rename = _posix_rename_exclusive()

        def clean_if_empty():
            self._drop_empty_prune_origin(path, isolated)
            if not os.listdir(isolated):
                self._clean_prune_quarantine(path, bucket, bucket_fd)

        try:
            if origin is not None:
                try:
                    with self.directory(parent) as fd:
                        self._require_prune_origin(parent, fd, stored, origin)
                        saved = self._saved_prune_entry(parent, path, isolated, name, origin, legacy=legacy)
                        if saved:
                            self._require_prune_origin(parent, fd, stored, origin)
                        else:
                            self.prune_recovered = True
                            self._restore_or_preserve_prune(parent, fd, name, path, isolated, rename, origin)
                except FileNotFoundError as exc:
                    raise _UnsafePublicationPath(f'сменилась физическая цель карантина: {stored}') from exc
            else:
                saved = self._saved_prune_entry(parent, path, isolated, name, origin, legacy=legacy)
                if not saved:
                    raise _UnsafePublicationPath(f'не подтверждена физическая цель карантина: {stored}')
        finally:
            _finish_prune_cleanup(clean_if_empty, path)

    @contextmanager
    def _receipt_directory(self, *, create=False):
        directory = self.prune_receipts
        if create:
            self.ensure_dir(directory, private=True)
            parent = os.path.dirname(directory)
            with self.directory(parent) as fd:
                self._posix_verify(parent, fd)
                os.fsync(fd)  # Make the private directory entry durable before recording proof.
        with self._private_quarantine_directory(directory) as fd:
            yield fd

    def _legacy_prune_directory(self, parent, private):
        with self.directory(parent) as fd:
            return os.path.join(_posix_fd_path(fd), os.path.basename(private))

    def _local_prune_proof(self, key):
        try:
            with self._receipt_directory() as fd:
                return _read_prune_receipt(fd, key)
        except FileNotFoundError:
            return None

    def _saved_prune_entry(self, parent, private, isolated, name, origin, *, legacy):
        key = _prune_receipt_key(_posix_fd_path(isolated))
        proof = self._local_prune_proof(key)
        old_key = None
        old = None
        if legacy or proof is None:
            try:
                old_dir = self._legacy_prune_directory(parent, private)
                old_key = _prune_receipt_key(old_dir)
                if legacy:
                    old, _ = _read_prune_receipt(isolated, _LEGACY_PRUNE_RECEIPT)
                else:
                    previous = self._local_prune_proof(old_key)
                    if previous is not None:
                        old, _ = previous
            except FileNotFoundError:
                if legacy:
                    raise
            if old is None and proof is None:
                return None
        stored = os.path.join(private, name)
        if proof is not None and old is None:
            return self._confirm_prune_receipt(private, isolated, name, key, proof, origin)
        observed = _prune_receipt_snapshot(stored, isolated, name)
        if old is not None:
            expected = dict(observed[0], path=os.path.join(old_dir, name))
            if old != expected:
                raise _UnsafePublicationPath(f'старая запись карантина не совпадает с файлом: {stored}')
            if proof is None:
                proof = self._write_prune_proof(key, observed, origin)
        saved = self._confirm_prune_receipt(private, isolated, name, key, proof, origin, observed=observed)
        if legacy:
            self._posix_verify(private, isolated)
            self._remove_prune_receipt_temp(private, isolated, _LEGACY_PRUNE_RECEIPT, charged=True)
            self.prune_recovered = True
        elif old is not None:
            with self._receipt_directory() as fd:
                self._remove_prune_receipt_temp(self.prune_receipts, fd, old_key, charged=True)
            self.prune_recovered = True
        return saved

    def _confirm_prune_receipt(self, private, isolated, name, key, proof, origin, *, observed=None):
        stored = os.path.join(private, name)
        receipt, _ = proof
        info = os.stat(name, dir_fd=isolated, follow_symlinks=False)
        stamp = self._prune_stat_stamp(info)
        saved_stamp = receipt.get('stat')
        if observed is None and saved_stamp == stamp and stat.S_ISREG(info.st_mode):
            snapshot = dict(path=os.path.join(_posix_fd_path(isolated), name), dev=info.st_dev,
                            inode=info.st_ino, size=info.st_size, sha256=receipt.get('sha256'))
        else:
            snapshot, info = observed or _prune_receipt_snapshot(stored, isolated, name)
        expected = dict(snapshot, origin=origin) if origin is not None else snapshot
        digest = snapshot.get('sha256')
        if ({k: v for k, v in receipt.items() if k != 'stat'} != expected
                or not isinstance(digest, str) or not re.fullmatch(r'[0-9a-f]{64}', digest)
                or self._prune_stat_stamp(os.stat(name, dir_fd=isolated, follow_symlinks=False))
                != self._prune_stat_stamp(info)):
            raise _UnsafePublicationPath(f"запись карантина не совпадает с файлом: {stored}")
        if saved_stamp != self._prune_stat_stamp(info):
            self._write_prune_proof(key, (snapshot, info), origin, replace=True)
        self.prune_preserved.add(private)
        print(f"web_export: prune: сохранённый карантин: {snapshot['path']} (SHA-256 {snapshot['sha256']})")
        return ((stored, info),)

    @staticmethod
    def _prune_stat_stamp(info):
        return [info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns]

    def _write_prune_proof(self, key, observed, origin, *, replace=False):
        snapshot, info = observed
        proof = dict(snapshot, stat=self._prune_stat_stamp(info))
        if origin is not None:
            proof['origin'] = origin
        return self._write_prune_receipt(key, proof, replace=replace)

    def _write_prune_receipt(self, key, snapshot, *, replace=False):
        with self._receipt_directory(create=True) as fd:
            self._install_prune_receipt(fd, key, snapshot, replace=replace)
            return _read_prune_receipt(fd, key)

    def _reserve_prune_metadata(self, size):
        # The writer holds the run lock. Charge the temporary write alongside
        # the existing receipt, against both the private cap and the disk limits.
        if self.prune_metadata_bytes is None:
            self.prune_metadata_bytes = sum(self._prune_metadata_sizes())
        if size > _PRUNE_RECORD_MAX or self.prune_metadata_bytes + size > _PRUNE_METADATA_MAX:
            raise _UnsafePublicationPath(f'prune: {WEB_RECOVERY_REQUIRED}; исчерпан бюджет метаданных карантина')
        for scope, limit in self.prune_limits.items():
            if limit and self.prune_disk.bytes.get(scope, 0) + size > limit * 1024**2:
                budget = 'run' if scope is None else 'source'
                raise _UnsafePublicationPath(f'prune: {WEB_RECOVERY_REQUIRED}; disk-budget ({budget}): свидетельство карантина')
        self.prune_metadata_bytes += size

    def _prune_metadata_sizes(self):
        stack = [(root, root == self.prune_receipts) for root in (self.quarantine, self.prune_receipts)
                 if os.path.lexists(root)]
        while stack:
            folder, receipts = stack.pop()
            with self._private_quarantine_directory(folder) as fd:
                for name in os.listdir(fd):
                    path = os.path.join(folder, name)
                    info = os.stat(name, dir_fd=fd, follow_symlinks=False)
                    if not receipts and stat.S_ISDIR(info.st_mode):
                        stack.append((path, False))
                    elif receipts or name in (_PRUNE_ORIGIN, _LEGACY_PRUNE_RECEIPT) or name.startswith('.receipt-'):
                        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                            raise _UnsafePublicationPath(f'неподтверждённые метаданные карантина: {path}')
                        yield info.st_size

    def _release_prune_metadata(self, size):
        if self.prune_metadata_bytes is not None:
            self.prune_metadata_bytes -= size

    def _install_prune_receipt(self, local, key, snapshot, *, directory=None, replace=False):
        directory = directory or self.prune_receipts
        temp = '.receipt-' + secrets.token_hex(12)
        self._posix_verify(directory, local)
        data = json.dumps(snapshot, separators=(',', ':')).encode('utf-8')
        previous = os.stat(key, dir_fd=local, follow_symlinks=False).st_size if replace else 0
        self._reserve_prune_metadata(len(data))
        owned = True
        try:
            try:
                fd = os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
                             0o600, dir_fd=local)
            except FileExistsError:
                owned = False
                raise
            with os.fdopen(fd, 'wb') as stream:
                os.fchmod(stream.fileno(), 0o600)
                stream.write(data)
                stream.flush()
                os.fsync(stream.fileno())
                self._record_prune_path(os.path.join(directory, temp), os.fstat(stream.fileno()))
            self._posix_verify(directory, local)
            if replace or key == _PRUNE_ORIGIN:
                os.rename(temp, key, src_dir_fd=local, dst_dir_fd=local)
            else:
                _posix_rename_exclusive()(local, temp, local, key)
            os.fsync(local)
            self._record_prune_path(os.path.join(directory, key),
                                    os.stat(key, dir_fd=local, follow_symlinks=False))
            self._forget_prune_path(os.path.join(directory, temp))
            self._release_prune_metadata(previous)
        except BaseException:
            self.prune_metadata_bytes = None  # The next reservation re-inventories any committed name.
            raise
        finally:
            if owned:
                _finish_prune_cleanup(lambda: self._remove_prune_receipt_temp(directory, local, temp),
                                      snapshot['path'])

    def _remove_prune_receipt_temp(self, private, isolated, temp, *, charged=False):
        self._posix_verify(private, isolated)
        try:
            size = os.stat(temp, dir_fd=isolated, follow_symlinks=False).st_size if charged else 0
            os.unlink(temp, dir_fd=isolated)
            self._forget_prune_path(os.path.join(private, temp))
            self._release_prune_metadata(size)
        except FileNotFoundError:
            pass

    def _prune_origin(self, parent, fd):
        self._posix_verify(parent, fd)
        info = os.fstat(fd)
        with self.directory(self.out) as root:
            self._posix_verify(self.out, root)
            mirror = os.fstat(root)
        return {'mirror': [mirror.st_dev, mirror.st_ino], 'parent': [info.st_dev, info.st_ino]}

    def _require_prune_origin(self, parent, fd, stored, origin):
        try:
            if origin == self._prune_origin(parent, fd):
                return
        except OSError as exc:
            raise _UnsafePublicationPath(f'сменилась физическая цель карантина: {stored}') from exc
        raise _UnsafePublicationPath(f'сменилась физическая цель карантина: {stored}')

    def _drop_empty_prune_origin(self, private, isolated):
        if os.listdir(isolated) == [_PRUNE_ORIGIN]:
            self._remove_prune_receipt_temp(private, isolated, _PRUNE_ORIGIN, charged=True)

    def _restore_or_preserve_prune(self, parent, fd, name, private, isolated, rename, origin):
        try:
            os.stat(name, dir_fd=isolated, follow_symlinks=False)
        except FileNotFoundError:
            return None  # The forward rename did not happen or verified unlink committed.
        stored = os.path.join(private, name)
        key = _prune_receipt_key(_posix_fd_path(isolated))
        self._require_prune_origin(parent, fd, stored, origin)
        proof = self._local_prune_proof(key)
        if proof is not None:
            saved = self._confirm_prune_receipt(private, isolated, name, key, proof, origin)
            self._require_prune_origin(parent, fd, stored, origin)
            return saved
        self._posix_verify(private, isolated)
        _require_prune_parent_control(parent, fd)
        self._require_prune_origin(parent, fd, stored, origin)
        try:
            rename(isolated, name, fd, name)
        except FileExistsError:
            observed = _prune_receipt_snapshot(stored, isolated, name)
            proof = self._write_prune_proof(key, observed, origin)
            saved = self._confirm_prune_receipt(private, isolated, name, key, proof, origin, observed=observed)
            self._require_prune_origin(parent, fd, stored, origin)
            return saved
        self._prune_moved(stored, os.path.join(parent, name), fd, name)
        return None

    def _prune_isolated(self, parent, fd, name, private, isolated, expected, rename):
        origin = self._prune_origin(parent, fd)
        # The binding must already be durable if the first payload rename is interrupted.
        self._install_prune_receipt(isolated, _PRUNE_ORIGIN,
                                    dict(origin, path=os.path.join(_posix_fd_path(isolated), name)), directory=private)
        self._posix_verify(private, isolated)
        if origin != self._prune_origin(parent, fd):
            raise _UnsafePublicationPath(f'сменилась физическая цель карантина: {private}')
        _require_prune_parent_control(parent, fd)
        deleted = False
        try:
            rename(fd, name, isolated, name)
            self._prune_moved(os.path.join(parent, name), os.path.join(private, name), isolated, name)
            opened = None
            try:
                opened = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=isolated)
                info = os.fstat(opened)
                if stat.S_ISREG(info.st_mode) and _file_identity(info) == expected:
                    self._posix_verify(private, isolated)
                    os.unlink(name, dir_fd=isolated)
                    self._forget_prune_path(os.path.join(private, name))
                    deleted = True
            finally:
                if opened is not None:
                    os.close(opened)
        finally:
            saved = _finish_prune_cleanup(
                lambda: self._restore_or_preserve_prune(parent, fd, name, private, isolated, rename, origin),
                os.path.join(private, name))
        if saved:
            raise _UnsafePublicationPath(f'prune: {WEB_RECOVERY_REQUIRED}; сохранённый карантин: {saved[0][0]}')
        return deleted

    def _prune_moved(self, source, target, fd, name):
        if self.prune_disk is not None:
            self._record_prune_path(target, os.stat(name, dir_fd=fd, follow_symlinks=False))
            self._forget_prune_path(source)

    def _win_mkdir(self, path, parent, parent_fd, private):
        self._win_verify(parent, parent_fd)
        access = DELETE | DIRECTORY_LIST | TRAVERSE | (READ_CONTROL if private else 0)
        with _win_mutation():
            handle = self.win.open_at(parent_fd, os.path.basename(path), access,
                                      directory=True, create=True, private=private)
        with self.win.owned(handle):
            self.check(path)
            self._win_verify(path, handle, bind=True)
            if private:
                self._win_private(handle, path)

    def _win_private_child(self, path, parent, parent_fd, register):
        try:
            self._win_mkdir(path, parent, parent_fd, True)
            register(path)
        except KeyboardInterrupt:
            try:
                self._win_remove_stage(path, parent, parent_fd, True)
                register(None)
            except (OSError, KeyboardInterrupt):
                pass
            raise

    def _win_remove_stage(self, path, parent, parent_fd, empty, *, private=True):
        self._win_verify(parent, parent_fd)
        access = DELETE | DIRECTORY_LIST | TRAVERSE | (READ_CONTROL if private else 0)
        handle = self.win.open_at(parent_fd, os.path.basename(path), access,
                                  directory=True)
        with self.win.owned(handle):
            if os.path.normcase(path) not in self.pins:
                self.check(path)  # SIGINT directly after exclusive mkdir.
            self._win_verify(path, handle, bind=True)
            if private:
                self._win_private(handle, path)
            if not empty:
                for name in list(self.win.files(handle)):
                    self._win_verify(path, handle)
                    with self.win.owned(self.win.open_at(handle, name, DELETE)) as item:
                        self.win.identity(item, directory=False)
                        self.win.dispose(item)
            self._win_verify(path, handle)
            try:
                self.win.dispose(handle)
            except OSError as exc:
                if not empty or exc.errno != errno.ENOTEMPTY:
                    raise
                return False
        return True

    def rmdir(self, path):
        parent = os.path.dirname(path)
        with self.directory(parent) as fd:
            if self.win:
                return self._win_remove_stage(path, parent, fd, True, private=False)
            return self._posix_rmdir(path, parent, fd, allow_nonempty=True)

    def _win_open(self, path, flags):
        create = bool(flags & os.O_CREAT)
        access = flags & (os.O_WRONLY | os.O_RDWR)
        if create != bool(flags & os.O_EXCL) or (flags & os.O_TRUNC) or (access and not create):
            raise WinFSError(errno.EINVAL, "unsupported publication open flags")
        handle = None
        parent, name = os.path.split(path)
        try:
            with self.directory(parent) as parent_fd:
                self._win_verify(parent, parent_fd)
                rights = FILE_GENERIC_WRITE | DELETE if access else FILE_GENERIC_READ
                handle = self.win.open_at(parent_fd, name, rights,
                                          create=create, private=create, share=1 if create else 7)
                if self.win.identity(handle, directory=False)[0] != self.win_volume:
                    raise WinFSError(errno.EXDEV, "opened file is on a different Windows volume")
            return self.win.adopt(handle, flags)
        except BaseException as exc:
            if handle is not None:
                try:
                    with self.win.owned(handle):
                        if create:
                            self.win.dispose(handle)  # Exclusive FILE_CREATE returned this handle.
                except OSError:
                    pass
            if create and isinstance(exc, FileNotFoundError):
                raise WinFSError(errno.ENOENT, str(exc)) from exc
            raise

    def _win_transfer(self, src, dst, *, replace, on_install=None):
        source, target = os.path.dirname(src), os.path.dirname(dst)
        info = _physical_lstat(self.check(src))
        with self._pair(src, dst) as (old, new, fds):
            src_fd, dst_fd = fds['src_dir_fd'], fds['dst_dir_fd']
            self._win_verify(source, src_fd)
            with self.win.owned(self.win.open_at(src_fd, old, DELETE if replace else 0,
                                                share=1)) as handle:
                identity = self.win.identity(handle, directory=False)
                if (identity[0] != self.win_volume or not self.win.stat_identity_matches(
                        handle, identity, (info.st_dev, info.st_ino))):
                    raise _UnsafePublicationPath(f"заменился исходный файл Windows: {src}")
                self._win_verify(source, src_fd)
                self._win_verify(target, dst_fd)
                (self.win.rename if replace else self.win.link)(handle, dst_fd, new)
                if on_install is not None:
                    on_install()

    def _win_unlink(self, path, expected, verified_ctime, *, native_id=None):
        parent, name = os.path.split(path)
        before = _physical_lstat(path)
        with self.directory(parent) as parent_fd:
            self._win_verify(parent, parent_fd)
            with self.win.owned(self.win.open_at(parent_fd, name, DELETE, share=1)) as handle:
                identity = self.win.identity(handle, directory=False)
                if (identity[0] != self.win_volume or not self.win.stat_identity_matches(
                        handle, identity, (before.st_dev, before.st_ino))):
                    raise _UnsafePublicationPath(f"заменился удаляемый файл Windows: {path}")
                if native_id is not None and native_id != identity:
                    return False
                if expected is not None and _file_identity(before) != expected:
                    return False
                if verified_ctime is not None and self.win.change_time(handle) != verified_ctime.get(expected):
                    return False
                self._win_verify(parent, parent_fd)
                self.win.dispose(handle)
        return True

    def link_marker(self, token, marker):
        self.ensure_dir(os.path.dirname(marker))
        self.link(token, marker)
        self.check(marker)


def _publication_path(root, rel):
    root = _canonical_publication_root(root)
    path = real_inside(root, rel)
    literal = os.path.join(root, rel)
    if (not path or os.path.islink(literal)
            or os.path.normcase(path) != os.path.normcase(os.path.abspath(literal))):
        raise _UnsafePublicationPath("unsafe mirror path")
    return path


class _DiskUsage:
    """Индексы inode на прогон и на источник. Резервные hardlink не добавляют байтов."""

    def __init__(self):
        self.paths = {}
        self.counts = {}
        self.bytes = {}

    def _change(self, scope, inode, size, delta):
        key = scope, inode
        before = self.counts.get(key, 0)
        after = before + delta
        if after:
            self.counts[key] = after
        else:
            self.counts.pop(key, None)
        self.bytes[scope] = self.bytes.get(scope, 0) + size * (bool(after) - bool(before))

    def forget(self, path):
        before = self.paths.pop(os.path.normcase(path), None)
        if before:
            for scope in before[2]:
                self._change(scope, *before[:2], -1)

    def record(self, path, seeds, info=None):
        key = os.path.normcase(path)
        self.forget(path)
        if info is None:
            try:
                info = os.lstat(path)
            except FileNotFoundError:
                return
        if not stat.S_ISREG(info.st_mode):
            return
        scopes = {None, *seeds}
        inode = (info.st_dev, info.st_ino) if info.st_ino else key
        self.paths[key] = (inode, info.st_size, scopes)
        for scope in scopes:
            self._change(scope, inode, info.st_size, 1)

    def scopes(self, path):
        row = self.paths.get(os.path.normcase(path)) if path is not None else None
        return row[2] - {None} if row else set()

    def inode(self, path):
        key = os.path.normcase(path)
        return self.paths.get(key, (key,))[0]

    def present(self, path, scope):
        return (scope, self.inode(path)) in self.counts


class _PageStage:
    """Готовит один комплект, не удерживая в памяти тела нескольких вложений."""

    def __init__(self, area, usage, limits):
        self.area = area
        self.root = area.out
        self.usage = usage
        self.limits = limits
        self.added = dict.fromkeys(limits, 0)
        self.links = set()
        self.pending = {}
        self.temp = None
        self.keep = False

    def _charge(self, n, scopes):
        if n > self._disk_room(scopes):
            raise _DiskLimit()
        self._add(n, scopes)

    def _disk_room(self, scopes):
        return min((self.limits[scope] * 1024**2 - self.usage.bytes.get(scope, 0) - self.added[scope]
                    for scope in scopes if self.limits[scope]), default=float("inf"))

    def _add(self, n, scopes):
        for scope in scopes:
            self.added[scope] += n

    def _path(self, name):
        if self.temp is None:
            parent = self.area.workdir()
            self.area.private_child(parent, "transaction-", lambda path: setattr(self, "temp", path))
        return self.area.check(os.path.join(self.temp, name))

    def _write(self, name, blocks, scopes):
        # A single synchronous writer owns this stage throughout the stream.
        room, written = self._disk_room(scopes), 0
        target = self._path(name)
        with self._create(target) as f:
            for block in blocks:
                written += len(block)
                if written > room:
                    raise _DiskLimit()
                if f.write(block) != len(block):
                    raise OSError(errno.ENOSPC, "short write in web staging")
        self._add(written, scopes)
        return target

    def _create(self, target):
        return os.fdopen(self.area.open(target, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600),
                         "wb", buffering=0)

    def write(self, name, data, scopes=None):
        def sliced(view):
            for i in range(0, len(view), _CHUNK):
                with view[i:i + _CHUNK] as block:
                    yield block

        with memoryview(data) as view, closing(sliced(view)) as blocks:
            return self.write_blocks(name, blocks, scopes)

    def write_blocks(self, name, blocks, scopes=None):
        return self._write(name, blocks, self.added if scopes is None else {None, *scopes})

    def reuse(self, src, name, scopes=None):
        target = self._path(name)
        scopes = self.added if scopes is None else {None, *scopes}
        self.area.check(src)
        inode = self.usage.inode(src)
        missing = {scope for scope in scopes if (inode, scope) not in self.links
                   and not self.usage.present(src, scope)}
        size = os.path.getsize(src)
        self._charge(size, missing)
        try:
            self.area.link(src, target)
        except OSError as exc:
            if _disk_full(exc) or os.path.lexists(target):
                raise
            for scope in missing:
                self.added[scope] -= size  # Не появилось ни одного нового имени inode.
            with os.fdopen(self.area.open(src, os.O_RDONLY), "rb") as f:
                self._write(name, iter(lambda: f.read(_CHUNK), b""), scopes)
        else:
            self.links.update((inode, scope) for scope in missing)
        return target

    def close(self):
        if self.temp and not self.keep:
            self.area.remove_stage(self.temp)
            self.temp = None

    def __enter__(self):
        self.transaction = self.area.transaction()
        self.transaction.__enter__()
        return self

    def __exit__(self, kind, _exc, _tb):
        try:
            self.close()
        except (OSError, KeyboardInterrupt):
            if kind is None:
                raise
            print("web_export: подготовка не очищена, исходная ошибка сохранена")
        finally:
            self.transaction.__exit__(kind, _exc, _tb)

    def target(self, rel):
        if self.area.checked_ancestors is None:
            return self.area.check(_publication_path(self.root, rel))
        path = os.path.abspath(os.path.join(self.root, rel))
        if os.path.isabs(rel) or os.path.commonpath((self.root, path)) != self.root:
            raise _UnsafePublicationPath("unsafe mirror path")
        return self.area.check_target(path)

    def install(self, src, dst):
        self.area.ensure_dir(os.path.dirname(dst))
        self.area.replace(src, dst)

    def publish(self, files, headers, owners=None):
        """Все шапки закрыты до замены вложений; резерв возвращается до снятия маркера."""
        undo = {}
        for i, (rel, incomplete) in enumerate(headers.items()):
            undo[rel] = self._path(f"undo-header-{i}")
            self.area.link(incomplete, undo[rel])
        backups = {}
        for rel, _ in files:
            if rel in backups:
                continue
            dst = self.target(rel)
            backup = None
            if os.path.lexists(dst):
                backup = self._path(f"backup-{len(backups)}")
                self.area.link(dst, backup)
            backups[rel] = backup
        changed, markers = [], []
        self.keep = True
        try:
            for i, rel in enumerate(headers):
                marker_rel = os.path.join(os.path.dirname(rel), WEB_PUBLICATION_PENDING)
                marker = self.target(marker_rel)
                token = self.write(f"marker-token-{i}", b"")
                markers.append((marker, token))
                self.area.link_marker(token, marker)
            for rel, src in files:
                dst = self.target(rel)
                changed.append(rel)
                self.install(src, dst)
        except (OSError, KeyboardInterrupt):
            # Даже если replace успел до исключения, он входит в список отката.
            # Сначала снимаем новые complete, потом возвращаем прежние байты.
            try:
                self._restore(changed, backups, undo)
                self._clear_markers(markers)
            except (OSError, KeyboardInterrupt):
                pass  # Маркер и резерв намеренно остаются для ручного восстановления.
            else:
                self.keep = False
            raise
        try:
            self._clear_markers(markers)
        except KeyboardInterrupt:
            # Публикация завершена. Дочистить барьер, но не откатывать видимые страницы.
            try:
                self._clear_markers(markers)
            except (OSError, KeyboardInterrupt):
                pass
            else:
                self.keep = False
            raise
        self.keep = False
        for rel in backups:
            dst = self.target(rel)
            self.usage.record(dst, owners[rel] if owners is not None else self.added.keys() - {None})

    def _clear_markers(self, markers):
        for marker, token in markers:
            try:
                info = _physical_lstat(self.area.check(marker))
                ours = os.path.samestat(info, _physical_lstat(token))
            except FileNotFoundError:
                continue
            if not ours:
                raise _UnsafePublicationPath(f"не подтверждена идентичность маркера: {marker}")
            if not self.area.unlink(marker, expected=_file_identity(info)):
                raise _UnsafePublicationPath(f"маркер изменился: {marker}")

    def _restore(self, changed, backups, undo):
        from collections import Counter

        counts = Counter(changed)
        for i, (rel, src) in enumerate(undo.items()):
            if counts[rel] == 2:
                dst = self.target(rel)
                self._restore_file(src, dst, f"undo-install-{i}")
                head, state = file_head(dst)
                if state != "ok" or head_scalar(head or "", "status") != "incomplete":
                    raise OSError("возвращённая шапка не подтверждена как incomplete")
        ordered = sorted(dict.fromkeys(reversed(changed)), key=lambda rel: rel in undo)
        for i, rel in enumerate(ordered):
            self._restore_file(backups[rel], self.target(rel), f"restore-{i}")

    def _restore_file(self, src, dst, name):
        if src:
            probe = self._path(name)
            self.area.link(src, probe)
            try:
                self.area.replace(probe, dst)
            except (OSError, KeyboardInterrupt):
                if not os.path.lexists(dst) or not os.path.samefile(src, dst):
                    raise
            if not os.path.samefile(src, dst):
                raise OSError("откат публикации не подтверждён")
        else:
            try:
                self.area.unlink(dst)
            except FileNotFoundError:
                pass
            if os.path.lexists(dst):
                raise OSError("удаление при откате не подтверждено")


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _sha256_file(path: str) -> str:
    h = hashlib.sha256()
    try:
        with open(path, "rb") as f:
            for chunk in iter(lambda: f.read(65536), b""):
                h.update(chunk)
        return h.hexdigest()
    except OSError:
        return ""


def _asset_dirs(root: str) -> list:
    """Все `_files` дерева: корневой shared и папки страниц."""
    out = []
    if not os.path.isdir(root):
        return out
    for cur, dirs, _files in os.walk(root):
        dirs[:] = [d for d in dirs if d != ASSET_DIR and not d.startswith(".")]
        if os.path.isdir(os.path.join(cur, ASSET_DIR)):
            out.append(os.path.relpath(os.path.join(cur, ASSET_DIR),
                                       os.path.abspath(root)).replace(os.sep, "/"))
    return sorted(out)


def _page_dirs(root: str) -> list:
    """Папки страниц (`index.md`) без `_files`; корень — особая пустая строка."""
    out = []
    for cur, dirs, files in os.walk(root):
        dirs[:] = [d for d in dirs if d != ASSET_DIR and not d.startswith(".")]
        if "index.md" in files:
            out.append(os.path.relpath(cur, os.path.abspath(root)).replace(os.sep, "/"))
    return sorted(out)


def _one_line(value: str, limit: int = 300) -> str:
    return head_value(" ".join((value or "").split()))[:limit]


def page_header(rec: dict) -> str:
    """Шапка `index.md` по RFC §4.2. Query только хешем, полный URL — только в кэше."""
    lines = [
        f'title: "{_one_line(rec.get("title") or rec.get("url") or "").replace(chr(34), chr(39))}"',
        f'url: {rec.get("url", "")}',
    ]
    if rec.get("requested_url") and rec["requested_url"] != rec.get("url"):
        lines.append(f'requested_url: {rec["requested_url"]}')
    lines += [
        f'id: {rec.get("id", "")}',
        f'id_scheme: {rec.get("id_scheme", "1")}',
        f'status: {rec.get("status", "complete")}',
        f'parent_id: {rec.get("parent_id") or ""}',
        f'seed: {rec.get("seed", "")}',
        f'trusted: {"true" if rec.get("trusted") else "false"}',
        'source_kind: web',
        f'content_sha256: {rec.get("content_sha256") or "pending"}',
    ]
    if rec.get("feed"):
        lines.append("feed: true")
    for key in ("seed_query_sha256", "requested_query_sha256", "query_sha256",
                "superseded_by"):
        if rec.get(key):
            lines.append(f"{key}: {rec[key]}")
    return "---\n" + "\n".join(lines) + "\n---\n\n"


def asset_href(page_dir: str, name: str) -> str:
    """Ссылка на вложение из папки страницы: `_files/<имя>` (или путь к общему корню)."""
    return f"{ASSET_DIR}/{name}" if page_dir else f"{ASSET_DIR}/{name}"


def page_text(rec: dict, body: str, assets: list) -> str:
    tail = ""
    if assets:
        tail = ("\n\n## Вложения\n\n"
                + "\n".join(f"- [{n}]({ASSET_DIR}/{n})" for n in sorted(assets)) + "\n")
    title = _one_line(rec.get("title") or rec.get("url") or "")
    return page_header(rec) + f"# {title}\n\n{body}\n{tail}"


def content_hash(body: str, assets: dict) -> str:
    h = hashlib.sha256()
    h.update((body or "").encode("utf-8"))
    for name in sorted(assets or {}):
        h.update(b"\0")
        h.update(name.encode("utf-8"))
        h.update(b"\0")
        h.update(str((assets[name] or {}).get("sha256", "")).encode("ascii"))
    return h.hexdigest()


def _disk_page_body(text: str):
    """Тело записанной страницы для пересчёта `content_sha256` (без шапки и блока вложений)."""
    rest = body_of(text).lstrip("\n")
    if not rest.startswith("# "):
        return None
    cut = rest.find("\n\n")
    if cut < 0:
        return None
    body = rest[cut + 2:]
    if "\n\n## Вложения" in body:
        body = body.split("\n\n## Вложения", 1)[0]
    return body.removesuffix("\n")


def _bad_json_constant(value):
    raise ValueError(f"неверная числовая константа JSON: {value}")


def _read_manifest(root: str, page_dir: str, *, diagnostic=None) -> tuple:
    """Прочитать manifest страницы один раз: `(данные, причина_отказа)`.

    Форма проверки одна на всех: `load_manifest` берёт данные, `manifest_error` —
    причину. Различимые исходы: нет файла (не ошибка, пустой результат), не читается,
    битый JSON, неподходящая форма. Уже найденный при обходе файл не может
    незаметно стать «отсутствующим» из-за отказа доступа или замены.
    """
    rel = f"{page_dir}/{ASSET_DIR}/manifest.json" if page_dir else f"{ASSET_DIR}/manifest.json"
    empty = {"version": 2, "shared": False, "assets": {}}
    if diagnostic is None:
        full = real_inside(root, rel)
        if not full or not os.path.isfile(full):
            return empty, ""
    try:
        if diagnostic is None:
            with open(full, encoding="utf-8") as f:
                data = json.load(f)
        else:
            with diagnostic._diagnostic_file(rel) as fd, open(fd, encoding="utf-8", closefd=False) as f:
                data = json.load(f, parse_constant=_bad_json_constant)
    except OSError as exc:
        return empty, f"{rel}: не читается ({exc.strerror or exc})"
    except (ValueError, RecursionError) as exc:
        return empty, f"{rel}: битый JSON ({exc})"
    if (not isinstance(data, dict) or not isinstance(data.get("assets"), dict)
            or any(not isinstance(entry, dict) for entry in data["assets"].values())):
        return empty, f"{rel}: неподходящая форма (нет словаря assets)"
    data.setdefault("version", 2)
    data.setdefault("shared", False)
    return data, ""


def manifest_error(root: str, page_dir: str) -> str:
    """Причина, по которой manifest страницы нельзя прочитать; пустая строка — читается.

    `load_manifest` при любой неполадке возвращает тот же пустой результат, что у
    страницы без вложений: для обхода это безопасно, но диагностика не имеет права
    выдавать «пусто» там, где файл испорчен.
    """
    return _read_manifest(root, page_dir)[1]


def load_manifest(root: str, page_dir: str) -> dict:
    return _read_manifest(root, page_dir)[0]


def save_manifest(root: str, page_dir: str, manifest: dict) -> bool:
    rel = f"{page_dir}/{ASSET_DIR}/manifest.json" if page_dir else f"{ASSET_DIR}/manifest.json"
    return _atomic_write(root, rel, json.dumps(manifest, ensure_ascii=False, indent=1) + "\n")


def _cache3(data) -> dict:
    """Старый кэш (плоский) и новый (version 3) — один вид в памяти."""
    if isinstance(data, dict) and isinstance(data.get("pages"), dict):
        out = dict(data)
        out.setdefault("version", 3)
        out.setdefault("seeds", {})
        return out
    return {"version": 3, "pages": data if isinstance(data, dict) else {}, "seeds": {}}


def load_cache() -> dict:
    try:
        with open(PAGE_CACHE, encoding="utf-8") as f:
            return _cache3(json.load(f))
    except (OSError, ValueError):
        return {"version": 3, "pages": {}, "seeds": {}}


def save_cache(data: dict, *, area=None) -> None:
    """Кэш страниц целиком; перед записью — границы PERF-002.

    Ссылок на странице не больше `CACHE_LINKS_MAX`, а весь файл — `CACHE_MAX_BYTES`.
    По байтовому лимиту снимаются самые давние записи, и прогон называет снятое
    число: молча потерять доверие к странице хуже, чем сказать, что кэш ужат.
    """
    dropped = _clamp_cache(data)
    if dropped:
        print(f"     ! кэш страниц ужат по лимиту {CACHE_MAX_BYTES / 1048576:g} МБ: "
              f"снято самых давних записей {dropped}")
    try:
        with _local_state_write(PAGE_CACHE, area=area) as f:
            json.dump(data, f, ensure_ascii=False)
    except OSError as exc:
        _local_state_error(exc, area)


def _clamp_cache(data: dict) -> int:
    """Границы PERF-002 над кэшем в памяти. → снято записей по байтовому лимиту.

    Снимаются самые давние записи: по `at`, при равенстве или пустоте — по имени.
    Запись без даты считается самой давней: она не должна пережить вчерашнюю.

    Размер считается по уже посчитанным кускам (PERF-N1): полная сериализация на
    каждую снятую запись делала ужатие квадратичным — 2000 страниц по 50 ссылок
    ужимались 46.85 с и 1321 полным `json.dumps`. Теперь один проход считает
    вклад каждой записи, а снятие только вычитает его из общей длины.
    """
    pages = data.get("pages")
    if not isinstance(pages, dict):
        return 0
    for page in pages.values():
        links = page.get("links") if isinstance(page, dict) else None
        if not isinstance(links, list):
            continue
        if len(links) > CACHE_LINKS_MAX:
            page["links"] = links[:CACHE_LINKS_MAX]
            page["links_truncated"] = True
        else:
            page["links_truncated"] = bool(page.get("links_truncated"))
    if len(pages) <= 1:
        return 0
    # `json.dumps` без `indent` разделяет записи `", "` и ключ со значением `": "`,
    # поэтому длина всего объекта — это длина пустого `pages` плюс вклады записей
    # и разделители между ними. Вклады считаются один раз, каждый по своей записи.
    empty = dict(data)
    empty["pages"] = {}
    total = len(json.dumps(empty, ensure_ascii=False))
    entries = []
    for key, page in pages.items():
        size = (len(json.dumps(key, ensure_ascii=False)) + 2
                + len(json.dumps(page, ensure_ascii=False)))
        at = str(page.get("at") or "") if isinstance(page, dict) else ""
        entries.append((at, str(key), size))
        total += size
    total += 2 * (len(pages) - 1)
    dropped = 0
    entries.sort(key=lambda item: (item[0], item[1]))
    for _at, key, size in entries:
        if total <= CACHE_MAX_BYTES or len(pages) <= 1:
            break
        pages.pop(key, None)
        total -= size + 2
        dropped += 1
    return dropped


def tree_usage(root: str) -> int:
    """Байты зеркала без `.git`; hardlink считается один раз по inode."""
    seen, total = set(), 0
    for dirpath, dirs, files in os.walk(root):
        dirs[:] = [d for d in dirs if d != ".git" and not d.startswith(".")]
        for f in files:
            full = os.path.join(dirpath, f)
            try:
                st = os.stat(full)
            except OSError:
                continue
            key = (st.st_dev, st.st_ino)
            if key in seen:
                continue
            seen.add(key)
            total += st.st_size
    return total


def _status_for_error(err: str) -> str:
    if err in ("robots-unavailable", "robots-crawl-delay"):
        return err
    if err.endswith((": robots-redirect", ": robots-crawl-delay")):
        return err.rsplit(": ", 1)[1]
    if err.startswith("HTTP 401") or err.startswith("HTTP 403"):
        return "auth"
    if err.startswith("HTTP 404") or err.startswith("HTTP 410"):
        return "gone"
    if "forbidden-domain" in err or "запрещено границами" in err:
        return "forbidden-domain"
    if err.startswith("таймаут") or "timed out" in err.lower():
        return "error"
    return "error"


class _DomainPolicy:
    """Граница источника: вызывать как `policy(host, port)` для обхода, `policy.trusts(...)`
    для доверия; `registrable` считает PSL.

    Первая функция отвечает, ходить ли на хост (`domain: any` разрешает всё). Вторая —
    свой ли хост для доверия: `trusted` и `feed` ставятся только когда registrable domain
    страницы совпадает с seed (ADR-071 §4). Для `same_origin` и `registrable` границы
    совпадают; для `any` доверие остаётся узкой, иначе один чужой сайт, на который
    сослалась доверенная страница, становится доверенным источником знания.
    """

    def __init__(self, allow, trust):
        self._allow = allow
        self._trust = trust

    def __call__(self, host: str, port: int = 0) -> bool:
        return self._allow(host, port)

    def trusts(self, host: str, port: int = 0) -> bool:
        return self._trust(host, port)


def _boundary_warning(host: str) -> str:
    """Чем предупредить о границе домена для этого seed (ADR-071 §3).

    Пусто — граница обычная (registrable domain найден по PSL). Иначе seed получает
    точный хост, и прогон обязан это сказать: оператор должен знать, что защита узкая,
    а не думать, что работает eTLD+1.
    """
    if not psl_available():
        return psl_warning()
    if not host:
        return ""
    if not psl_matches(host):
        return (f"{host} — PSL не знает этот хост: граница домена — точный хост, "
                "registrable domain не вычисляется")
    if is_public_suffix(host):
        return f"{host} — публичный суффикс: граница домена сужается до хоста"
    return ""


def _domain_policy(seed_full: str, mode: str) -> "_DomainPolicy":
    """Граница домена источника: обход и доверие считаются раздельно."""
    seed_host = (urllib.parse.urlsplit(seed_full).hostname or "").lower()
    seed_suffix = public_suffix(seed_host)
    exact = bool(seed_suffix) and is_public_suffix(seed_host)
    seed_reg = registrable_domain(seed_host)

    def ok(host: str, port: int = 0) -> bool:
        h = (host or "").lower().rstrip(".")
        if not h:
            return False
        if mode == "any":
            return True
        if mode == "same_origin":
            so = url_origin(seed_full)
            if not so or h != so[1]:
                return False
            if not port or port == so[2]:
                return True
            return bool(so[0] == "http" and so[2] == 80 and port == 443)
        if exact:
            return h == seed_host
        return bool(seed_reg and registrable_domain(h) == seed_reg)

    def trusted_host(host: str, port: int = 0) -> bool:
        if mode != "any":
            return ok(host, port)
        h = (host or "").lower().rstrip(".")
        if not h:
            return False
        if exact or not seed_reg:
            return h == seed_host
        return registrable_domain(h) == seed_reg

    return _DomainPolicy(ok, trusted_host)


def _make_resolve(policy):
    """Резолвер с проверкой домена: запрещённый хост отказывает ДО соединения."""
    def resolve(host: str, port: int):
        if not policy(host, port):
            raise _common.EgressRefused("forbidden-domain")
        fn = getattr(_common, "EGRESS_RESOLVE", None)
        if fn is not None:
            return list(fn(host, port))
        return [i[4][0] for i in socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)]
    return resolve


def old_flat_layout(root: str) -> list:
    """Старое плоское зеркало: `.md` в корне без `id`/`id_scheme` (кроме promoted)."""
    out = []
    if not os.path.isdir(root):
        return out
    for name in sorted(os.listdir(root)):
        if not name.endswith(".md") or name == "update_log.md":
            continue
        full = os.path.join(root, name)
        if not os.path.isfile(full):
            continue
        head, state = file_head(full)
        head = head or ""
        if head_scalar(head, "source_kind") == "web-document":
            continue
        if head_scalar(head, "url") and not head_scalar(head, "id"):
            out.append(name)
    return out


class TreeRun:
    """Прогон дерева: seed → страницы → вложения, с лимитами, robots и транзакцией."""

    def __init__(self, a, opt, mirror, key, seeds, token="", env=None, hosts=(), learn=False, area=None):
        self.a = a
        self.opt = opt
        self.mirror = mirror
        self.key = key
        self.seeds = seeds
        self.token = token
        self.env = env or {}
        self.hosts = list(hosts or [])
        self.learn = learn
        self.cache = {"version": 3, "pages": {}, "seeds": dict(seeds)}
        self.old_cache = load_cache()
        self.robots = Robots()
        self.rows = []
        self.skipped_assets = []
        self.report = None        # допуск отчёта (RFC 0020 §4.2); штатный Apply задаёт его
        self.tree = {}
        self.asset_seen = {}
        self.asset_index = {}
        self.asset_stop = ""
        self.stop = ""
        self.next_seed = ""
        self.seed_cycle_complete = False
        self._child_index = None
        self.failed = 0
        self.files_total = 0
        self.unchanged = 0
        self.attempted = 0
        self.publication_failed = False
        self.tried = set()
        self.answered = set()
        self.budget = Budget(opt["run"], {"max_pages": 0, "max_assets": 0,
                                          "max_total_mb": 0, "max_minutes": 0},
                             opt["allow_private"])
        self.disk = _DiskUsage()
        self.area = area
        self.page_seeds = {}
        self.disk_limits = {None: opt["run"]["max_disk_mb"]}
        for entry in opt["pages"]:
            raw = entry["url"]
            seed = (redact_url(raw), entry.get("extra", {}).get("seed_query_sha256") or query_sha256(raw, key))
            self.disk_limits[seed] = entry["limits"]["max_disk_mb"]
        self.policy = _DomainPolicy(lambda host, port=0: True, lambda host, port=0: True)
        self._resolve = None

    def _network(self, timeout, *, robots=False, parent=None):
        return _NetworkOperation(self.budget, timeout, robots=robots, parent=parent,
                                 policy=self.policy, redirect=None if robots else self._redirect_robots)

    def _robots_fetch(self, url, parent):
        operation = self._network(TIMEOUT, robots=True, parent=parent)
        operation.check_url(url)
        meta = {}
        data, _, error = _call_get(url, "", TIMEOUT, max_bytes=ROBOTS_MAX_BYTES,
                                   meta=meta, resolve=self._resolve, context=operation)
        return data, error, operation, meta

    def _robots_check(self, url, parent=None, *, require_rules=False):
        if parent is not None:
            parent.check()
        else:
            self.budget.time_check()
        profile = (tuple(self.opt["allow_private"]), self.opt["allow_proxy"])
        try:
            return self.robots.check(url, lambda target: self._robots_fetch(target, parent),
                                     self.policy, profile, require_rules=require_rules)
        except _NetworkDeadline as exc:
            if str(exc) != "robots-timeout":
                raise
            print(f"     ! robots {origin_text(url_origin(url))} — robots-timeout")
            if require_rules:
                raise _RobotsDeferred from None
            return False, 0

    @staticmethod
    def _crawl_allowed(operation, delay):
        operation.check()
        return delay <= MAX_CRAWL_DELAY and operation.pause(delay)

    def _redirect_robots(self, url, operation):
        try:
            allow, delay = self._robots_check(url, operation, require_rules=True)
        except (_UnknownResponse, KeyboardInterrupt) as exc:
            exc.redirect = True
            raise
        if not allow:
            raise _common.EgressRefused("robots-redirect")
        if delay > MAX_CRAWL_DELAY:
            raise _common.EgressRefused("robots-crawl-delay")
        if not operation.pause(delay):
            raise _RobotsDeferred("robots-crawl-delay")

    def _journal_rec(self, rec):
        """Как запись попадёт в журнал, либо `None`, если страница в него нейдёт.

        Допуск обязан считать ровно те байты, что потом пишутся, иначе он расходится с
        итоговой заменой. Путь страницы известен только дереву, поэтому подставляется
        здесь. Строка без узла дерева в журнале не держится (`state_merge` сверяет файл),
        и резерв под неё был бы ложной остановкой прогона.
        """
        node = self.tree.get(rec.get("id") or "")
        if not node:
            return None
        return dict(rec, rel=node.get("rel", "—"))

    def _status(self, rec):
        self.rows.append(rec)
        if self.report is not None:
            journal_rec = self._journal_rec(rec)
            if journal_rec is not None:
                self.report.add(journal_rec)
        return rec

    def _load_disk_usage(self, root):
        referenced = {}
        for rec in self.tree.values():
            folder = rec["dir"]
            seed = rec.get("seed")
            seed_query = ""
            if seed and rec.get("query"):
                idx = real_inside(root, rec["rel"])
                if idx:
                    head, _ = file_head(idx)
                    seed_query = seed_hash(head_scalar(head or "", "seed_query_sha256"))
            if not seed:
                continue
            self.page_seeds[folder] = (seed, seed_query)
            for name, ent in load_manifest(root, folder)["assets"].items():
                if ent.get("shared") or ent.get("stored") == "shared":
                    referenced.setdefault(name, set()).add((seed, seed_query))
        all_seeds = self.disk_limits.keys() - {None}
        for path, info in self.area.inventory:
            rel = os.path.relpath(path, os.path.abspath(root)).replace(os.sep, "/")
            parts = rel.split("/")
            if parts[0] == '..':
                scopes = all_seeds  # Private quarantine and receipts have no reliable seed attribution.
            elif ASSET_DIR in parts[:-1]:
                i = parts.index(ASSET_DIR)
                seed = self.page_seeds.get("/".join(parts[:i])) if i else None
                scopes = {seed} if seed else (
                    referenced.get(parts[1], all_seeds) if not i and len(parts) == 2 else all_seeds)
            elif parts[-1] == "index.md" or (len(parts) == 1 and rel.endswith((".md", ".part"))):
                seed = self.page_seeds.get("/".join(parts[:-1]))
                scopes = {seed} if seed else all_seeds
            else:
                scopes = all_seeds  # Нераспознанные физические байты не бесплатны.
            self.disk.record(path, scopes, info)
        self.area.inventory.clear()

    def admit_prune(self):
        self.tree = dict(self.mirror.load_tree())
        self._load_disk_usage(os.path.realpath(self.mirror.out))
        self.area.prune_disk = self.disk
        self.area.prune_limits = self.disk_limits
        self.area.recover_prune()

    def stage(self, seeds):
        return _PageStage(self.area, self.disk,
                          {k: self.disk_limits.get(k, 0) for k in {None, *seeds}})

    def write_artifact(self, rel, text, origin=None):
        scope = self.disk.scopes(origin) or (self.disk_limits.keys() - {None})
        installed = False
        try:
            with self.stage(scope) as stage:
                dst = stage.target(rel)
                src = (stage.write("artifact", text.encode("utf-8")) if isinstance(text, str) else
                       stage.write_blocks("artifact", text))
                stage.install(src, dst)
                installed = True
                self.disk.record(dst, scope)
        except (OSError, KeyboardInterrupt) as exc:
            if installed:
                exc.replacement_installed = True
            raise

    def run(self):
        out = self.mirror.out
        try:
            if self.area:
                self.area.ensure_dir(out)
            elif self.a.apply:
                os.makedirs(out, exist_ok=True)
        except OSError as e:
            print(f"web_export: зеркало {out} не создаётся: {e}")
            return 2
        if not (self.area and self.area.prune_disk is self.disk):
            self.tree = dict(self.mirror.load_tree())
        for d in [""] + _page_dirs(out):
            man = load_manifest(out, d)
            for name, ent in (man.get("assets") or {}).items():
                u = (ent or {}).get("url") or ""
                if (u and (not d or not (ent.get("shared") or ent.get("stored") == "shared"))
                        and os.path.isfile(os.path.join(out, d, ASSET_DIR, name))):
                    self.asset_index.setdefault(u, (d, name, ent))
        by_id = {k: v for k, v in self.tree.items() if not k.startswith("path:")}
        old = old_flat_layout(out)
        if old:
            print(f"web_export: старое плоское зеркало ({len(old)} стр.); "
                  "перенос: `--migrate-layout --apply` (RFC §3.2, код 2)")
            return 2
        if self.a.apply and not (self.area and self.area.prune_disk is self.disk):
            self._load_disk_usage(os.path.realpath(out))
        pages = self.opt["pages"]
        if not pages:
            print("web_export: веб-страниц в конфиге нет — выгружать нечего")
            return 0
        print(f"# Веб-страницы — выгрузка\n\nАдресов в списке: **{len(pages)}** · "
              f"схема: **{self.opt['schema']}** · вложения: "
              f"**{'скачиваем' if self.opt['assets'] else 'нет'}**\n")
        cursor, interrupted = (0, False) if _VERIFY else _cursor_state()
        if interrupted:
            print("web_export: повтор незавершённого прогона")
        n = len(pages)
        cycle = False
        try:
            for off in range(n):
                if self.stop:
                    break
                idx = (cursor + off) % n
                entry = pages[idx]
                self.budget.new_source(entry["limits"])
                self.budget.time_check()
                self._seed(entry, by_id)
                if self.report is not None and (self.report.problem or self.report.check()):
                    # Строка seed уже разрушает таблицу или превышает порог: обход не начинается.
                    self.stop = self.stop or self.report.problem or "report-budget"
                    break
                self.attempted += 1
                nxt = (idx + 1) % n
                self.next_seed = redact_url(pages[nxt]["url"]) if nxt else ""
                if nxt == 0:
                    cycle = True
                if self.stop or self.publication_failed:
                    break
        except Stop as e:
            self.stop = e.reason
        except _UnknownResponse:
            pass  # No cursor, cache, post-processing or prune on this path.
        except KeyboardInterrupt:
            self.stop = self.stop or self.budget.stop or self.asset_stop or "interrupted"
            return 130
        if self.budget.unknown_response:
            self.stop = self.stop or self.budget.stop or self.asset_stop
            return 1
        self.seed_cycle_complete = cycle and not self.stop and not self.publication_failed
        if cycle:
            self.next_seed = ""
        self.stop = self.stop or self.asset_stop
        if self.stop:
            # ADR-070 п. 11: до подтверждения курсора не печатать «курсор сохранён». Здесь
            # курсор ещё не записан: заявлять его сохранность на этом месте значит
            # обещать позицию повтора, которой ещё нет.
            print(f"\n⏹ Stop: {self.stop}")
        elif cycle:
            print("\n✅ цикл seed завершён")
        return 1 if self.failed else 0

    def _seed(self, entry, by_id):
        raw = entry["url"]
        red = redact_url(raw)
        if not red:
            self.failed += 1
            hint = url_hint(raw)
            self._status({"id": "", "url": hint, "query": "-", "trusted": False, "depth": 0,
                          "parent": "-", "rel": "—", "status": "error"})
            print(f"  ✗ {hint or '—'} — seed: адрес не http(s) или содержит логин/пароль")
            return False
        qh = query_sha256(raw, self.key) if url_query(raw) else ""
        if entry.get("extra", {}).get("seed_query_sha256"):
            qh = str(entry["extra"]["seed_query_sha256"])
        if qh and not self.key:
            self.failed += 1
            self._status({"id": "", "url": red, "query": qh[:16], "trusted": entry["trusted"],
                          "depth": 0, "parent": "-", "rel": "—",
                          "status": "seed-secret-missing"})
            print(f"  ✗ {red} — seed-secret-missing: нет ключа {QUERY_KEY}")
            return False
        full = resolve_seed(red, qh, self.key, self.seeds)
        if not full:
            self.failed += 1
            self._status({"id": "", "url": red, "query": qh[:16], "trusted": entry["trusted"],
                          "depth": 0, "parent": "-", "rel": "—",
                          "status": "seed-secret-missing"})
            print(f"  ✗ {red} — seed-secret-missing: полного адреса нет в {SEEDS_CACHE}")
            return False
        if qh and self.a.apply and not _VERIFY:
            self.seeds[seed_key(full, self.key)] = full
            self.cache["seeds"][seed_key(full, self.key)] = full
        self.policy = _domain_policy(full, entry["domain"])
        self._resolve = _make_resolve(self.policy)
        if not url_origin(full):
            self.failed += 1
            return False
        host = urllib.parse.urlsplit(full).hostname or ""
        boundary_note = _boundary_warning(host)
        if boundary_note:
            print(f"  ⚠️  {boundary_note}")
        print(f"## {red} · {'доверенная' if entry['trusted'] else 'недоверенная'}"
              f" · глубина {entry['depth']} · ширина {entry['width']}")
        why = token_refusal(full, full, self.token, self.hosts, self.env) if self.token else ""
        if why:
            print(f"  ⚠️  токен не отправляется: {why}")
        queue = [(full, 0, "")]
        seen = {normalize_url(full)}
        parents = {}
        # Ширина — на уровень, а не на родителя: три ссылки с корня дают три страницы
        # первого уровня и ещё три второго, а не девять.
        levels: dict = {0: {"accepted": 0, "inflight": 0}}
        while queue:
            if self.stop or self.publication_failed:
                break
            try:
                url, depth, parent_id = queue.pop(0)
                self.budget.time_check()
                # Резерв единицы работы (RFC 0020 §4.2): верхняя граница строк и байтов всех
                # обязательных исходов страницы — до сети, до стадии и до записи журнала.
                # Ключ резерва — идентичность строки журнала, поэтому резерву передаётся
                # адрес целиком, а не обезличенный: `page_id` считается от полного URL.
                if self.report is not None and self.report.reserve(url=url):
                    # Первая причина сохраняется: `report-budget` только как первая.
                    self.stop = self.stop or self.report.problem or "report-budget"
                    break
                try:
                    rec = self._page(url, depth, parent_id, entry, by_id)
                finally:
                    if self.report is not None:
                        self.report.release(url)
                        # `break` из `finally` проглотил бы идущее исключение: только признак,
                        # а цикл прервётся на его условии `if self.stop`.
                        if self.report.problem or self.report.check():
                            self.stop = (self.stop or self.report.problem
                                         or "report-budget")
                if parent_id:
                    lvl = levels.setdefault(depth, {"accepted": 0, "inflight": 0})
                    lvl["inflight"] = max(0, lvl["inflight"] - 1)
                    if rec:
                        lvl["accepted"] += 1
                    self._pump(parent_id, parents, queue, seen, entry, levels)
                elif rec:
                    levels[0]["accepted"] = 1
                if rec and rec.get("_links") and depth < entry["depth"] and entry["width"] > 0:
                    parents[rec["id"]] = {"depth": depth,
                                          "candidates": rec["_links"][:2000],
                                          "idx": 0}
                    self._pump(rec["id"], parents, queue, seen, entry, levels)
            except Stop as e:
                self.stop = e.reason
                break
        return True

    def _pump(self, pid, parents, queue, seen, entry, levels):
        st = parents.get(pid)
        if not st:
            return
        depth = st["depth"] + 1
        lvl = levels.setdefault(depth, {"accepted": 0, "inflight": 0})
        while lvl["accepted"] + lvl["inflight"] < entry["width"] \
                and st["idx"] < len(st["candidates"]):
            url = st["candidates"][st["idx"]]
            st["idx"] += 1
            full = normalize_url(url)
            if not full or full in seen:
                continue
            host = urllib.parse.urlsplit(full).hostname or ""
            if not self.policy(host, url_port(full)):
                continue
            seen.add(full)
            lvl["inflight"] += 1
            queue.append((full, depth, pid))

    def _page(self, url, depth, parent_id, entry, by_id):
        red = redact_url(url)
        if not self.policy(urllib.parse.urlsplit(url).hostname or "",
                           url_port(url)):
            self._status(self._row(url, "", entry, depth, parent_id, "forbidden-domain"))
            return None
        try:
            allow, delay = self._robots_check(url)
        except (_UnknownResponse, KeyboardInterrupt):
            if not self.budget.unknown_response:
                raise
            self.budget.response_error_status = "robots-seed" if depth == 0 else "robots"
            self._status(self._row(url, "", entry, depth, parent_id, "robots-seed" if depth == 0 else "robots"))
            raise
        if not allow:
            st = "robots-seed" if depth == 0 else "robots"
            self._status(self._row(url, "", entry, depth, parent_id, st))
            print(f"  ⛔ {red} — {st}")
            return None
        operation = self._network(TIMEOUT)
        if not self._crawl_allowed(operation, delay):
            self._status(self._row(url, "", entry, depth, parent_id, "robots-crawl-delay"))
            print(f"  ⛔ {red} — robots-crawl-delay {delay:g} с")
            return None
        known = None
        if not getattr(self.a, "force", False):
            known = self.old_cache["pages"].get(url)
            if known and not self._cache_ok(known, entry, depth, parent_id, url):
                known = None
        operation.preflight()
        meta = {}
        sent = token_for(url, entry["url"], self.token, self.hosts, self.env) if self.token else ""
        if self.learn and sent:
            o = url_origin(url)
            if o and not is_loopback_host(o[1]):
                self.tried.add(origin_text(o))
        try:
            html, err = _fetch_page(url, sent, known, meta, max_bytes=PAGE_MAX_BYTES,
                                    resolve=self._resolve, context=operation)
        except (_UnknownResponse, KeyboardInterrupt) as exc:
            if not self.budget.unknown_response:
                raise
            status = "robots-redirect" if getattr(exc, "redirect", False) else "error"
            self.budget.response_error_status = status
            self._status(self._row(url, "", entry, depth, parent_id, status))
            raise
        charset_unknown = bool(meta.get("charset_unknown"))
        if charset_unknown:
            print(f"     ⚠️  {red} — кодировка не определена, текст прочитан с заменой")
        final = normalize_url(meta.get("final_url") or url)
        if final and not self.policy(urllib.parse.urlsplit(final).hostname or "",
                                     url_port(final)):
            self._status(self._row(final, "", entry, depth, parent_id, "forbidden-domain"))
            print(f"  ✗ {red} — forbidden-domain")
            return None
        if self.learn and sent and host_answered(err):
            o = url_origin(url)
            if o and not is_loopback_host(o[1]):
                self.answered.add(origin_text(o))
        if err == NOT_MODIFIED and known:
            pid = known.get("id") or page_id(final)
            rec = dict(known)
            rec.update({"id": pid, "url": redact_url(final), "parent_id": parent_id,
                        "depth": depth, "trusted": self._entry_trust(entry, final),
                        "status": "unchanged", "_new": False,
                        "_links": known.get("links") or []})
            self.unchanged += 1
            self._status(self._row(final, pid, entry, depth, parent_id, "unchanged"))
            self.cache["pages"][url] = dict(known, at=utc_today())
            print(f"  ✅ {red} → {known.get('path')} · не менялась (304)", flush=True)
            return rec
        if err:
            st = _status_for_error(err)
            self.failed += 1
            self._status(self._row(url, "", entry, depth, parent_id, st))
            print(f"  ✗ {red} — {err}")
            return None
        title, body, links, assets = to_markdown(html, final)
        if not body:
            why = ("нет beautifulsoup4/markdownify: `pip install beautifulsoup4 markdownify`"
                   if not HAVE_PARSER else "страница пришла без текста")
            self.failed += 1
            self._status(self._row(final, "", entry, depth, parent_id,
                                   "no-text" if HAVE_PARSER else "error"))
            print(f"  ✗ {red} — {why}")
            return None
        pid = page_id(final)
        existing = by_id.get(pid)
        if existing and existing.get("dir") is not None:
            page_dir = existing.get("dir", "")
            slug_name = page_dir.rsplit("/", 1)[-1] if page_dir else ""
        else:
            parent_dir = ""
            if parent_id:
                prec = self.tree.get(parent_id) or by_id.get(parent_id)
                if prec:
                    parent_dir = prec.get("dir", "")
            taken = self._siblings(parent_dir)
            slug_name = unique_slug(slug_from_url(final), pid, taken)
            page_dir = f"{parent_dir}/{slug_name}" if parent_dir else slug_name
        rec = {
            "id": pid, "dir": page_dir, "slug": slug_name,
            "url": redact_url(final), "requested_url": redact_url(url),
            "title": title, "seed": redact_url(entry["url"]),
            "seed_query_sha256": (entry.get("extra", {}).get("seed_query_sha256")
                                  or query_sha256(entry["url"], self.key)),
            "query_sha256": query_sha256(final, self.key),
            "requested_query_sha256": query_sha256(url, self.key) if url != final else "",
            "parent_id": parent_id, "depth": depth,
            "trusted": self._entry_trust(entry, final),
            "feed": bool(self._entry_feed(entry, final)),
            "status": "incomplete", "id_scheme": "1", "content_sha256": "pending",
            "_links": links, "_new": existing is None, "_assets": assets,
            "_etag": meta.get("etag") or "", "_modified": meta.get("modified") or "",
            "_charset_unknown": charset_unknown,
            # Ключ кэша — полный запрошенный URL (RFC §4.5), включая query: поиск
            # идёт по нему же, а `rec["url"]` для шапки query уже не содержит.
            "_cache_url": url,
        }
        if not self._write_page(rec, body, assets, entry):
            return None
        return rec

    def _entry_trust(self, entry, url: str) -> bool:
        """Доверие страницы: галочка seed только для своего registrable domain (ADR-071 §4).

        `domain: any` разрешает скачать чужой сайт, но не переносит на него доверие:
        иначе одна ссылка доверенной страницы делает доверенным источником весь чужой
        домен, а `kb:trust` читает это поле как решение человека.
        """
        if not entry["trusted"]:
            return False
        sp = urllib.parse.urlsplit(url)
        return bool(self.policy.trusts(sp.hostname or "", url_port(url)))

    def _entry_feed(self, entry, url: str):
        """Отметка ленты: вне домена seed её не ставим (ADR-071 §4, `feed: false`)."""
        if not self._entry_trust(entry, url):
            return False
        if entry["feed"] is not None:
            return bool(entry["feed"])
        return is_feed(url)

    def _siblings(self, parent_dir):
        """Занятые имена среди прямых детей родителя — по индексу, а не перебором.

        Перебор всех `by_id` на каждую новую страницу был квадратичным (PERF-008), а
        новые страницы в `by_id` не попадали: две ссылки с одним слагом в одном
        прогоне получали одну папку. Индекс строится один раз из `self.tree` и
        пополняется после каждой записи.
        """
        taken = {"_files", "index.md", "manifest.json"}
        if self._child_index is None:
            self._child_index = {}
            for key, rec in self.tree.items():
                if key.startswith("path:"):
                    continue
                d = rec.get("dir") or ""
                if d:
                    parent, _, name = d.rpartition("/")
                    self._child_index.setdefault(parent, set()).add(name.casefold())
        taken |= self._child_index.get(parent_dir, set())
        return taken

    def _index_child(self, page_dir: str) -> None:
        if self._child_index is None:
            return
        parent, _, name = page_dir.rpartition("/")
        self._child_index.setdefault(parent, set()).add(name.casefold())

    def _disk_ok(self, known, url: str = "") -> bool:
        """Фактическая шапка и вложения на диске совпадают с кэшем (RFC §3.7, AC-5).

        304 означает «сервер ничего не менял», а не «файл в порядке». Человек или
        редактор мог поправить `trusted`, заголовок или тело, удалить `index.md`,
        манифест или вложение. Пока кэш совпадает с конфигом, движок отвечал
        «не менялась» и подделанное доверие жило в git вечно (`kb:trust` читает шапку).
        Поэтому 304 разрешён только против того, что реально лежит в зеркале.
        """
        rel = known.get("rel") or known.get("path") or ""
        full = _plain_inside(self.mirror.out, rel) if rel else ""
        if not full or not os.path.isfile(full):
            return False
        text = _read_plain(self.mirror.out, rel)
        if text is None:
            return False
        head, state = file_head(full)
        if not head or state not in ("ok", "none"):
            return False
        requested = known.get("requested_url") or ""
        if requested == (known.get("url") or ""):
            requested = ""          # `page_header` пишет поле только при отличии от `url`
        want = {
            "id": known.get("id", ""),
            "title": known.get("title") or "",
            "url": known.get("url", ""),
            "requested_url": requested,
            "trusted": "true" if known.get("trusted") else "false",
            "parent_id": known.get("parent_id") or "",
            "seed": redact_url(known.get("seed") or ""),
            "content_sha256": known.get("content_sha256") or "",
            "status": known.get("status", "complete"),
            "id_scheme": str(known.get("id_scheme", "1")),
            "source_kind": "web",
        }
        for key, value in want.items():
            if (head_scalar(head, key) or "") != value:
                return False
        if (head_scalar(head, "feed") == "true") != bool(known.get("feed")):
            return False
        for key in ("query_sha256", "requested_query_sha256", "seed_query_sha256"):
            if (head_scalar(head, key) or "") != (known.get(key) or ""):
                return False
        manifest, ok = self._disk_manifest(known)
        if not ok:
            return False
        body = _disk_page_body(text)
        if body is None:
            return False
        assets = manifest.get("assets") or {}
        if (content_hash(body, assets) != want["content_sha256"]
                and content_hash(body + "\n", assets) != want["content_sha256"]):
            return False
        return self._disk_assets_ok(known, manifest)

    def _disk_manifest(self, known) -> tuple:
        """Манифест страницы — обычный файл внутри зеркала: (манифест, доказан ли)."""
        rel = known.get("rel") or known.get("path") or ""
        page_dir = os.path.dirname(rel)
        man_rel = (f"{page_dir}/{ASSET_DIR}/manifest.json" if page_dir
                   else f"{ASSET_DIR}/manifest.json")
        lexical = os.path.join(self.mirror.out, man_rel)
        if not os.path.lexists(lexical):
            return {"assets": {}}, not known.get("assets")
        if not _plain_inside(self.mirror.out, man_rel):
            return {"assets": {}}, False
        return load_manifest(self.mirror.out, page_dir), True

    def _disk_assets_ok(self, known, man) -> bool:
        """Манифест страницы и сами вложения на месте и совпадают с кэшем прогона."""
        rel = known.get("rel") or known.get("path") or ""
        page_dir = os.path.dirname(rel)
        names = known.get("assets")
        if names is None:          # старый кэш до списка вложений: проверяем только манифест
            if os.path.isdir(os.path.join(self.mirror.out, page_dir, ASSET_DIR)):
                return os.path.isfile(os.path.join(self.mirror.out, page_dir,
                                                   ASSET_DIR, "manifest.json"))
            return True
        assets = man.get("assets") or {}
        if sorted(assets) != sorted(names):
            return False
        meta = known.get("asset_meta")
        if not isinstance(meta, dict) or set(meta) != set(assets):
            return False
        root = self.mirror.out
        for name, ent in assets.items():
            if not isinstance(ent, dict) or meta.get(name) != ent:
                return False
            shared = bool((ent or {}).get("shared")) or (ent or {}).get("stored") == "shared"
            folder = "" if shared else page_dir
            path = _plain_inside(root, f"{folder}/{ASSET_DIR}/{name}")
            if not path:
                return False
            try:
                if os.path.getsize(path) != ent.get("bytes"):
                    return False
            except OSError:
                return False
        return True

    def _cache_ok(self, known, entry, depth, parent, url=""):
        try:
            if known.get("conv") != CONVERTER:
                return False
            if known.get("id_scheme", "1") != "1":
                return False
            if known.get("status", "complete") != "complete":
                return False
            # Доверие сверяется не с галочкой seed, а с тем, что даёт теперешняя
            # граница домена (`_entry_trust`). Иначе страница чужого домена,
            # записанная `trusted: true` при прежнем `domain: any`, подтверждалась
            # ответом 304 навсегда: кэш и шапка согласованы между собой, а `kb:trust`
            # читает шапку (ADR-071 §4, SEC-10).
            if bool(known.get("trusted")) != self._entry_trust(entry, url):
                return False
            if bool(known.get("feed")) != bool(self._entry_feed(entry, url)):
                return False
            if known.get("parent_id", "") != parent:
                return False
            if known.get("depth") != depth:
                return False
            full = known.get("seed") or ""
            if full and redact_url(full) != redact_url(entry["url"]):
                return False
            if not (known.get("etag") or known.get("modified")):
                return False
            if not url:
                return False
            # `cache_usable` — тот самый гейт условного запроса: конвертер, свежесть
            # записи и совпадение настроек страницы (доверие, seed, лента). Без него
            # решение зависело только от наличия etag, а просроченная или разошедшаяся
            # с конфигом запись отвечала «не менялась».
            if not cache_usable(known, self.mirror.out, bool(entry["trusted"]),
                                entry["url"], bool(self._entry_feed(entry, url)),
                                utc_today()):
                return False
            return self._disk_ok(known, url)
        except Exception:
            return False

    def _write_page(self, rec, body, assets, entry):
        root = self.mirror.out
        page_dir = rec["dir"]
        idx_rel = f"{page_dir}/index.md"
        full_idx = real_inside(root, idx_rel)
        if not full_idx:
            self.failed += 1
            self._status(self._row(rec["url"], rec["id"], entry, rec["depth"],
                                   rec["parent_id"], "unsafe-path"))
            print(f"  ✗ {rec['url']} — unsafe-path")
            return False
        if not self.a.apply:
            note = "new" if rec.get("_new") else "updated"
            if rec.get("_charset_unknown"):
                note += " · кодировка не определена"
            # Дерево раньше строки: допуск берёт `Local Path` из дерева, как `state_merge`.
            self.tree[rec["id"]] = {"id": rec["id"], "dir": page_dir, "rel": idx_rel,
                                    "url": rec["url"], "trusted": rec["trusted"],
                                    "status": note, "title": rec["title"],
                                    "depth": rec["depth"], "parent": rec["parent_id"],
                                    "query": rec["query_sha256"] or rec["seed_query_sha256"]}
            self._status(self._row(rec["url"], rec["id"], entry, rec["depth"],
                                   rec["parent_id"], note))
            self._index_child(page_dir)
            print(f"  · {rec['url']} → {idx_rel} (dry-run)")
            return True
        seed = (rec["seed"], rec["seed_query_sha256"])
        stage = self.stage((seed,))
        try:
            with stage:
                rec2, saved_entries = self._prepare_page(stage, rec, body, assets, idx_rel)
        except (_UnknownResponse, KeyboardInterrupt) as exc:
            if not self.budget.unknown_response:
                if isinstance(exc, KeyboardInterrupt):
                    self.publication_failed = stage.keep
                raise
            status = getattr(exc, "asset_status", "error")
            self.budget.response_error_status = status
            self._status(self._row(rec["url"], "", entry, rec["depth"], rec["parent_id"], status))
            raise
        except OSError as exc:
            if _disk_full(exc) or exc.errno == errno.EXDEV or isinstance(exc, (_UnsafePublicationPath, WinFSError)):
                raise
            if stage.keep:
                self.publication_failed = True
            if path_overflow(exc, full_idx):
                lose_path(PATH_LOST, f"страница {rec['url']}", idx_rel)
                self._status(self._row(rec["url"], rec["id"], entry, rec["depth"],
                                       rec["parent_id"], "path-too-long"))
                print(f"  ✗ {rec['url']} — путь не помещается")
                return False
            self.failed += 1
            self._status(self._row(rec["url"], rec["id"], entry, rec["depth"],
                                   rec["parent_id"], "error"))
            why = (f"откат не завершён, резерв оставлен в {stage.temp}" if stage.keep
                   else str(exc) if isinstance(exc, _AssetDownloadError)
                   else "комплект не опубликован")
            print(f"  ✗ {rec['url']} — {why}")
            return False
        self.page_seeds[page_dir] = seed
        skipped = rec2.pop("_skipped_assets", b"")
        if skipped:
            self.skipped_assets.append(skipped)
            # В журнал входит расжатое содержимое блока, его и считает допуск отчёта.
            if self.report is not None:
                self.report.skip_add(rec2.pop("_skipped_raw", 0))
        rec2.pop("_skipped_raw", None)
        rec.update(rec2)
        rec["_assets"] = sorted(saved_entries)
        self.tree[rec["id"]] = {"id": rec["id"], "dir": page_dir, "rel": idx_rel,
                                "url": rec["url"], "trusted": rec["trusted"],
                                "status": "complete", "title": rec["title"],
                                "depth": rec["depth"], "parent": rec["parent_id"],
                                "query": rec["query_sha256"] or rec["seed_query_sha256"]}
        self._index_child(page_dir)
        try:
            self.budget.page()
        except Stop as e:
            self.stop = e.reason
            self._status(self._row(rec["url"], rec["id"], entry, rec["depth"],
                                   rec["parent_id"], "complete · " + self.stop))
            return True
        self.files_total += len(saved_entries)
        note = "new" if rec.get("_new") else "updated"
        if rec.get("_charset_unknown"):
            note += " · кодировка не определена"
        self._status(self._row(rec["url"], rec["id"], entry, rec["depth"],
                               rec["parent_id"], note))
        print(f"  ✅ {rec['url']} → {idx_rel}"
              + (f" · вложений {len(saved_entries)}" if saved_entries else ""), flush=True)
        key_url = rec.get("_cache_url") or rec["url"]
        if rec.get("_charset_unknown"):
            # Иначе следующий прогон ответит 304 и предупреждение о кодировке пропадёт.
            self.cache["pages"].pop(key_url, None)
        else:
            self.cache["pages"][key_url] = {
                "id": rec["id"], "path": idx_rel, "rel": idx_rel, "title": rec["title"],
                "url": rec["url"], "requested_url": rec.get("requested_url") or "",
                "query_sha256": rec.get("query_sha256") or "",
                "requested_query_sha256": rec.get("requested_query_sha256") or "",
                "seed_query_sha256": rec.get("seed_query_sha256") or "",
                "trusted": rec["trusted"], "feed": rec["feed"],
                "parent_id": rec["parent_id"], "depth": rec["depth"],
                "seed": entry["url"], "etag": rec.get("_etag") or "",
                "modified": rec.get("_modified") or "",
                "links": (rec.get("_links") or [])[:CACHE_LINKS_MAX],
                "links_truncated": len(rec.get("_links") or []) > CACHE_LINKS_MAX,
                "assets": sorted(saved_entries),
                "asset_meta": {name: dict(ent) for name, ent in saved_entries.items()},
                "content_sha256": rec["content_sha256"], "conv": CONVERTER,
                "at": utc_today(), "id_scheme": "1", "status": "complete"}
        return True

    def _prepare_page(self, stage, rec, body, assets, idx_rel):
        folder = rec["dir"]
        idx = stage.target(idx_rel)
        man_rel = f"{folder}/{ASSET_DIR}/manifest.json"
        man_path = stage.target(man_rel)
        old_text = self._read_publication(idx)
        if old_text is not None:
            head, _ = file_head(idx)
            if head_scalar(head or "", "id") != rec["id"]:
                raise OSError("untracked index.md")
        old_manifest = self._read_publication(man_path)
        if old_text is None and old_manifest is not None:
            # `index.md` удалён, а манифест страницы пережил удаление. Молча перезаписать
            # его нельзя: без шапки непонятно, чей это манифест. Доказательство своё —
            # `owner_page` каждого вложения: его проставляет страница, которая его скачала.
            if not self._manifest_belongs(old_manifest, rec["id"]):
                raise OSError("untracked attachment manifest")
        manifest = load_manifest(stage.root, folder)
        previous = manifest["assets"]
        manifest.update(assets={}, version=2, shared=False)
        saved_urls, saved_entries, skipped = {}, {}, None
        asset_rec = dict(rec, _stage=stage, _previous=previous)
        for src, label in assets if self.opt["assets"] else ():
            try:
                name, ent, error = self._asset(src, label, asset_rec, manifest)
            except _DiskLimit:
                raise
            except _AssetCountStop as exc:
                self.asset_stop = self.asset_stop or exc.reason
                break
            if name:
                saved_urls[src], saved_entries[name] = name, ent
            elif error:
                red = redact_url(src)
                print(f"     ! вложение {red} — {error[:70]}")
                if red:
                    if skipped is None:
                        skipped = _SkippedAssetLines()
                    skipped.add(red)
        body2 = redact_markdown(local_links(body, rec["url"], saved_urls))
        rec2 = dict(rec, status="complete", content_sha256=content_hash(body2, saved_entries))
        final = page_text(rec2, body2, sorted(saved_entries))
        man_text = json.dumps(manifest, ensure_ascii=False, indent=1) + "\n"
        if stage.pending or old_text != final or old_manifest != man_text:
            incomplete = page_text(dict(rec, status="incomplete", content_sha256="pending"), body, [])
            start = stage.write("incomplete.md", incomplete.encode("utf-8"))
            man = stage.write("manifest", man_text.encode("utf-8"))
            finish = stage.write("complete.md", final.encode("utf-8"))
            files = [(idx_rel, start), *stage.pending.items(), (man_rel, man), (idx_rel, finish)]
            stage.publish(files, {idx_rel: start})
        for name, ent in saved_entries.items():
            self.asset_seen[ent["url"]] = {"name": name, "dir": folder,
                                           "page": rec["id"], "entry": dict(ent)}
        if skipped is not None:
            rec2["_skipped_assets"] = skipped.finish()
            rec2["_skipped_raw"] = skipped.raw
        return rec2, saved_entries

    @staticmethod
    def _read_publication(path):
        try:
            with open(path, encoding="utf-8") as f:
                return f.read()
        except FileNotFoundError:
            return None

    @staticmethod
    def _manifest_belongs(text, page_id) -> bool:
        """Манифест принадлежит странице: каждое вложение названо её id.

        Нужен, когда `index.md` удалён, а `manifest.json` остался: страница обязана
        восстановиться, а не упереться в «untracked».
        """
        try:
            data = json.loads(text)
        except (TypeError, ValueError):
            return False
        assets = data.get("assets") if isinstance(data, dict) else None
        if not isinstance(assets, dict):
            return False
        return bool(assets) and all(isinstance(ent, dict) and ent.get("owner_page") == page_id
                                    for ent in assets.values())

    def _row(self, url, pid, entry, depth, parent, status):
        return {"id": pid, "url": redact_url(url), "query": (
            query_sha256(url, self.key)[:16] if self.key and url_query(url) else "-"),
            "trusted": self._entry_trust(entry, url), "depth": depth,
            "parent": parent, "rel": "", "status": status}

    def _asset(self, url, label, rec, manifest):
        red = redact_url(url)
        if not red:
            return "", {}, "адрес вложения не http(s)"
        ext = os.path.splitext(urllib.parse.urlsplit(red).path)[1].lower()
        if ext in ASSET_DENIED:
            return "", {}, "запрещённый тип"
        if ext and ext not in ASSET_ALLOWED:
            return "", {}, "не в allowlist"
        host = urllib.parse.urlsplit(url).hostname or ""
        if not self.policy(host, url_port(url)):
            return "", {}, "чужой домен"
        stage = rec["_stage"]
        owner = self.asset_seen.get(red)
        if owner:
            reused = self._reuse_asset(rec, owner["dir"], owner["name"], owner["entry"])
            if reused:
                name, ent = reused
                manifest["assets"][name] = ent
                return name, ent, ""
            raise _AssetDownloadError("прежняя копия вложения недоступна")
        try:
            allow, delay = self._robots_check(url, require_rules=True)
        except _RobotsDeferred as exc:
            raise _AssetDownloadError(f"вложение {red} — {exc.code}") from None
        except (_UnknownResponse, KeyboardInterrupt) as exc:
            if self.budget.unknown_response:
                exc.asset_status = "robots"
            raise
        if not allow:
            return "", {}, "robots"
        old = self.asset_index.get(red)
        if old:
            reused = self._reuse_asset(rec, *old)
            if reused:
                name, ent = reused
                manifest["assets"][name] = ent
                return name, ent, ""
        self.budget.asset()
        operation = self._network(ASSET_TIMEOUT)
        if delay > MAX_CRAWL_DELAY:
            return "", {}, "robots-crawl-delay"
        if not operation.pause(delay):
            raise _AssetDownloadError(f"вложение {red} — robots-crawl-delay")
        operation.preflight()
        with _StagedBody(stage, f"asset-{len(stage.pending)}", ext, operation.check) as operation.staged_body:
            return self._download_asset(url, red, label, ext, rec, manifest, operation)

    def _download_asset(self, url, red, label, ext, rec, manifest, operation):
        meta = {}
        try:
            data, _enc, err = _call_get(url, "", ASSET_TIMEOUT, max_bytes=ASSET_MAX_BYTES,
                                        meta=meta, resolve=self._resolve, context=operation)
        except (_UnknownResponse, KeyboardInterrupt) as exc:
            if getattr(exc, "redirect", False):
                exc.asset_status = "robots-redirect"
            raise
        if err:
            # Подтверждённый отказ политики разрешает пропуск. Ошибка загрузки
            # robots, 404 вложения или обрыв не разрешают заменять прежний комплект.
            if meta.get("_reason") == "egress_refused":
                return "", {}, err
            raise _AssetDownloadError(f"вложение {red} — {err}")
        ctype = (meta.get("content_type") or "").lower()
        ext, error = _asset_format(ext, ctype)
        if error:
            return "", {}, error
        name = asset_name(red, label)
        base, e = os.path.splitext(name)
        if e.lower() != ext:
            name = f"{base}{ext}"
        rel, _ = self._asset_target(rec, name)
        stage = rec["_stage"]
        if data is operation.staged_body:
            sha = data.hash.hexdigest()
            stage.pending[rel] = data.take()
        else:
            sha = _sha256_bytes(data)
            stage.pending[rel] = stage.write(f"asset-{len(stage.pending)}", data)
        ent = {"url": red, "query_sha256": query_sha256(url, self.key) or None,
               "sha256": sha, "bytes": len(data), "content_type": ctype,
               "etag": meta.get("etag") or "", "modified": meta.get("modified") or "",
               "stored": "copy", "owner_page": rec["id"]}
        manifest["assets"][name] = ent
        return name, ent, ""

    @staticmethod
    def _asset_target(rec, name):
        stage = rec["_stage"]
        if os.path.basename(name) != name or name in (".", "..", "manifest.json"):
            raise OSError("invalid attachment name")
        rel = f"{rec['dir']}/{ASSET_DIR}/{name}"
        dst = stage.target(rel)
        previous = rec["_previous"].get(name)
        if os.path.lexists(dst) and (previous is None or previous.get("shared")
                                       or previous.get("stored") == "shared"):
            raise OSError("untracked attachment path")
        return rel, dst

    def _reuse_asset(self, rec, old_dir, name, old_ent):
        stage = rec["_stage"]
        src = stage.target(f"{old_dir}/{ASSET_DIR}/{name}".lstrip("/"))
        if not os.path.isfile(src):
            return None
        # Манифест называет размер; усечённый файл тому не соответствует. Повторно
        # использовать его нельзя — иначе 304-отказ ведёт к полному GET, а вложение
        # остаётся битым (SEC-06/QA B-1).
        try:
            if os.path.getsize(src) != old_ent.get("bytes"):
                return None
        except OSError:
            return None
        rel, dst = self._asset_target(rec, name)
        previous = rec["_previous"].get(name, {})
        if (src != dst and rel not in stage.pending and
                (not os.path.exists(dst) or previous.get("sha256") != old_ent.get("sha256"))):
            stage.pending[rel] = stage.reuse(src, f"asset-{len(stage.pending)}")
        ent = {k: v for k, v in old_ent.items() if k not in ("shared", "name")}
        kind = _stored_kind(src, stage.pending.get(rel, dst)) if src != dst else "copy"
        ent.update(stored=kind, owner_page=rec["id"])
        return name, ent


class _PathLost(Exception):
    """Страница не записана: путь не помещается в эту систему."""


class _BodyRefused(Exception):
    """Тело ответа не принято: слишком большое или не уложилось в общий срок."""


# Начала сообщений об отказе по телу: хост при этом ответил, и токен-привязка его учитывает.
BODY_REFUSED_PREFIXES = ("слишком большой ответ", "истёк общий срок")


def host_answered(err: str) -> bool:
    """Ответил ли хост: успех, 304, любой HTTP-статус или отказ по размеру/сроку тела."""
    return (not err or err == NOT_MODIFIED or err.startswith("HTTP ")
            or err.startswith(BODY_REFUSED_PREFIXES))


def _read_body(r, limit: int, deadline: float) -> bytes:
    """Тело ответа кусками: не больше `limit` байт и не позже `deadline` (по `_now`)."""
    def too_big():
        return _BodyRefused(f"{BODY_REFUSED_PREFIXES[0]} (> {limit / 1048576:g} МБ)")
    try:
        declared = int(r.headers.get("Content-Length") or -1)
    except (TypeError, ValueError):
        declared = -1
    if "chunked" in (r.headers.get("Transfer-Encoding") or "").lower():
        declared = -1                   # при chunked длину задают куски, Content-Length не в счёт
    if declared > limit:
        raise too_big()                 # отказ до чтения тела
    # `read1`, а не `read`: `read(n)` держится, пока не наберёт n байт или не придёт конец,
    # и сервер, отдающий байт за раз, не пускал бы к проверке срока часами. `read1` отдаёт
    # то, что пришло одним приёмом из сокета, — срок проверяется после каждой порции.
    rd = getattr(r, "read1", None) or r.read
    parts, got = [], 0
    while True:
        if _now() > deadline:
            raise _BodyRefused(BODY_REFUSED_PREFIXES[1])
        chunk = rd(min(_CHUNK, limit - got + 1))
        if not chunk:
            # Недолитое тело `read(n)` с Content-Length молча принимает за конец: без этой
            # проверки обрыв давал бы усечённую страницу и обрезанный файл вложения.
            if declared >= 0 and got != declared:
                raise http.client.IncompleteRead(b"".join(parts), declared - got)
            return b"".join(parts)
        got += len(chunk)
        if got > limit:
            raise too_big()
        parts.append(chunk)


def _deadline_error(exc):
    return "robots-timeout" if str(exc) == "robots-timeout" else BODY_REFUSED_PREFIXES[1]


def _asset_format(ext, ctype):
    if ctype in DENIED_TYPES:
        return "", "запрещённый Content-Type"
    ext = ext or _ext_for_type(ctype)
    return ext, "" if ext else "тип не определён"


class _StagedBody:
    """A disposable attempt; transfer the inode to page staging only on acceptance."""

    def __init__(self, stage, name, ext, check):
        self.stage, self.name, self.ext = stage, name, ext
        self.check = check
        self.file = self.path = None
        self.room = None
        self.buffer = bytearray()
        self.used = 0
        self.hash = hashlib.sha256()

    def __len__(self):
        return self.used

    def __enter__(self):
        return self

    def __exit__(self, *_exc):
        self.discard()

    def _open(self):
        target = self.stage._path(self.name)
        self.file = self.stage._create(target)
        self.path = target

    def write(self, block):
        size = len(block)
        if self.room is None:
            self.room = self.stage._disk_room(self.stage.added)
        self.used += size
        if self.used > self.room:
            raise _DiskLimit()
        buffer = self.buffer
        if not buffer and size == _CHUNK:
            self._flush(block)
            return
        room = _CHUNK - len(buffer)
        if size < room:
            buffer.extend(block)
            return
        buffer.extend(block[:room])
        self._flush(buffer)
        buffer[:] = block[room:]

    def _flush(self, block):
        check = self.check
        check()
        try:
            if self.file is None:
                self._open()
                check()
            if self.file.write(block) != len(block):
                raise OSError(errno.ENOSPC, "short write in web staging")
            check()
            self.hash.update(block)
        except OSError as exc:
            self._io_failure(exc)

    def finish(self):
        check = self.check
        check()
        if self.buffer:
            self._flush(self.buffer)
            self.buffer.clear()
        try:
            if self.file is None:  # A complete zero-byte response is a valid file.
                self.room = self.stage._disk_room(self.stage.added)
                self._open()
            check()
            self.file.close()
            self.file = None
        except OSError as exc:
            self._io_failure(exc)
        check()
        return self

    def _io_failure(self, error):
        # Record the cutoff at the failed boundary, before any cleanup.
        # Neither expiry nor a previous Stop converts a disk failure into a retry.
        try:
            self.check()
        except (Stop, _NetworkDeadline, KeyboardInterrupt):
            pass
        raise _AssetStageIO(error) from None

    def take(self):
        self.stage._add(self.used, self.stage.added)
        path, self.path = self.path, None
        return path

    def discard(self):
        if self.path is not None:
            failing = sys.exc_info()[0] is not None
            try:
                try:
                    if self.file is not None:
                        self.file.close()
                finally:
                    self.file = None
                    self.stage.area.unlink(self.path)
                    self.path = None
            except (OSError, KeyboardInterrupt):
                if not failing:
                    raise
                print("web_export: временное вложение не очищено, исходная ошибка сохранена")
        self.buffer.clear()
        self.room = None
        self.used = 0
        self.hash = hashlib.sha256()


def _read_network_body(response, cap, operation, *, rejected=False):
    headers = response.headers
    lengths = headers.get_all("Content-Length", [])
    framing = headers.get_all("Transfer-Encoding", [])
    if framing and ([v.strip().lower() for v in framing] != ["chunked"] or lengths):
        raise http.client.HTTPException("invalid framing")
    # http.client deliberately overrides Content-Length for bodyless responses.
    declared = response.length
    if lengths:
        field = lengths[0].strip()
        if len(lengths) != 1 or not re.fullmatch(r"[0-9]+", field):
            raise http.client.HTTPException("invalid length")
        try:
            value = int(field)
        except ValueError:
            raise http.client.HTTPException("invalid length") from None
        status = getattr(response, "status", 0)
        bodyless = status in (204, 304) or 100 <= status < 200 or getattr(response, "_method", "") == "HEAD"
        if declared != (0 if bodyless else value):
            raise http.client.HTTPException("inconsistent length")
    read = getattr(response, "read1", None) or response.read
    sock = getattr(response, "_aurora_socket", None)
    applied = sock.gettimeout() if sock is not None else None
    budget, check = operation.budget, operation.check
    room, reason = budget.byte_room()
    count, relative = operation.count, operation.relative
    # One synchronous owner: nothing else can spend this byte room during the body.
    staged = operation.staged_body
    buf = None if rejected else io.BytesIO() if staged is None else staged
    write = None if buf is None else buf.write
    got = 0
    check()
    while declared != got and not (declared is None and response.isclosed()):
        if room <= 0:
            budget._hit(reason)
        space = cap - got
        if not space or (declared is not None and declared > cap and space < room):
            raise _BodyRefused(f"{BODY_REFUSED_PREFIXES[0]} (> {cap / 1048576:g} МБ)")
        size = min(_CHUNK, space, room)
        left = check()
        if sock is not None:
            # Stay inside both ceilings, reusing a timeout across fast small reads.
            # Near expiry use the exact positive remainder, never a zero timeout.
            bound = (int(left * 4) - 1) / 4 if 0.5 <= left < relative + 0.5 else left
            effective = min(relative, bound)
            if applied != effective:
                sock.settimeout(effective)
                applied = effective
                check()
        try:
            block = read(size)
        except _common._WebFramingError as exc:
            check()
            raise exc.args[0] from None
        except http.client.IncompleteRead as exc:
            # Guarded framing never contributes to partial payload.
            count(len(exc.partial), room, reason)
            check()
            raise
        except (Exception, KeyboardInterrupt) as exc:
            budget.unknown_response = True
            if isinstance(exc, KeyboardInterrupt) or budget.cancelled:
                raise KeyboardInterrupt from None
            raise _UnknownResponse(_UNKNOWN_RESPONSE) from None
        received = len(block)
        room = count(received, room, reason)
        check()
        if not received:
            if declared is not None:
                raise http.client.IncompleteRead(b"", declared - got)
            break
        if write is not None:
            write(block)
        got += received
    if buf is staged and staged is not None:
        return staged.finish(), got
    return (b"" if buf is None else buf.getvalue()), got


_EGRESS_RESOLVE = None


@contextmanager
def _interruptible_network_pause(budget):
    deferred = budget.defer_sigint
    if (threading.current_thread() is not threading.main_thread()
            or signal.getsignal(signal.SIGINT) != deferred):
        yield
        return
    # Only re-enable our own deferred handler's original behavior.
    try:
        signal.signal(signal.SIGINT, signal.default_int_handler)
        if budget.cancelled:
            raise KeyboardInterrupt
        yield
    finally:
        signal.signal(signal.SIGINT, deferred)


@contextmanager
def _network_sigint(operation):
    # Defer the default interruption only while the synchronous network path owns
    # the call, so a returned block is accounted before cancellation is raised.
    if (operation is None or threading.current_thread() is not threading.main_thread()
            or signal.getsignal(signal.SIGINT) != signal.default_int_handler):
        yield
        return
    old = signal.signal(signal.SIGINT, operation.budget.defer_sigint)
    try:
        yield
    finally:
        signal.signal(signal.SIGINT, old)
        # Let the CLI report both the disk failure and cancellation (RC130).
        if operation.budget.cancelled and not isinstance(sys.exc_info()[1], _AssetStageIO):
            raise KeyboardInterrupt


def _get(url: str, token: str, timeout: int, headers: dict | None = None,
         meta: dict | None = None, max_bytes: int | None = None,
         resolve=None, *, context=None) -> tuple:
    """Публичная сигнатура транспорта: адрес, токен, срок, заголовки, мета, предел тела."""
    return _get_r(url, token, timeout, headers, meta, max_bytes,
                  resolve if resolve is not None else _EGRESS_RESOLVE, context=context)


def _call_get(url: str, token: str, timeout: int, headers: dict | None = None,
              meta: dict | None = None, max_bytes: int | None = None,
              resolve=None, *, context=None) -> tuple:
    """`_get` с проверкой адреса при соединении; подменный `_get` в тестах тоже виден."""
    global _EGRESS_RESOLVE
    old = _EGRESS_RESOLVE
    _EGRESS_RESOLVE = resolve
    try:
        extra = {"context": context} if context is not None else {}
        with _network_sigint(context):
            return _get(url, token, timeout, headers, meta, max_bytes=max_bytes, **extra)
    except KeyboardInterrupt:
        if context is not None:
            context.budget.network_interrupted = True
        raise
    finally:
        _EGRESS_RESOLVE = old


def _trace_get_attempt(tracer, attempt, info, planned=0):
    if tracer is None:
        return
    with _Span(tracer, "attempt", "http.get", service="web",
               operation="get", attempt=attempt) as span:
        span.note(http_status=info.get("http_status"), attempt=attempt,
                  retry_wait_ms=planned, latency_ms=info.get("latency_ms"))
        if info.get("bytes") is not None:
            span.note(bytes=info["bytes"], bytes_basis=info.get("bytes_basis"))
            _RUN_STATS["bytes_total"] = int(_RUN_STATS.get("bytes_total") or 0) + int(info["bytes"])
        span.finish(info["status"], info["reason"], info.get("latency_ms"))


def _trace_network_cutoff(tracer, attempt, exc, *, after_emit=False, operation="get"):
    status, reason = ("stopped", exc.reason) if isinstance(exc, Stop) else (
        "timeout", "robots-timeout" if str(exc) == "robots-timeout" else "body_deadline")
    if not after_emit:
        _trace_get_attempt(tracer, attempt, {"status": status, "reason": reason})
    else:
        # The first record describes the transfer, not acceptance. Do not count
        # this later rejection as another attempt or copy the response metrics.
        with _Span(tracer, "phase", f"http.{operation}.acceptance", service="web",
                   operation=operation, attempt=attempt) as span:
            span.finish(status, reason)


def _get_r(url: str, token: str, timeout: int, headers: dict | None = None,
           meta: dict | None = None, max_bytes: int | None = None, resolve=None, *, context=None) -> tuple:
    """(байты, кодировка, ошибка) с повтором при обрыве связи.

    Повторяем ровно то, что лечится ожиданием: таймаут и сброс соединения. Ответ «404»
    или «403» повтором не исправить — на таких выходим сразу, чтобы не молотить чужой
    сервер и не растягивать прогон на пустом месте. Так же не повторяем отказ по размеру
    (`max_bytes`, по умолчанию `PAGE_MAX_BYTES`) и по общему сроку (`2 × timeout` на запрос).
    """
    limit = PAGE_MAX_BYTES if max_bytes is None else max_bytes
    last = ""
    tracer = _TRACER
    if tracer is not None:
        _RUN_STATS["calls_total"] = int(_RUN_STATS.get("calls_total") or 0) + 1
    for attempt in range(1, RETRIES + 1):
        agent = ROBOTS_UA if context is not None else AGENT
        req = urllib.request.Request(url, headers={"User-Agent": agent, **(headers or {})})
        if token:
            req.add_header("Authorization", f"Bearer {token}")
        attempt_meta = {} if context is not None and meta is not None else meta
        staged = context.staged_body if context is not None else None
        emitted = False
        accepted = False
        try:
            data, enc, err, info = _attempt(req, timeout, limit, attempt_meta, bool(headers), resolve, context)
            left = context.check() if context is not None else float("inf")
            planned = RETRY_WAIT * attempt * 1000 if info.get("retry") and attempt < RETRIES else 0
            if left <= planned / 1000:
                planned = 0
            _trace_get_attempt(tracer, attempt, info, planned)
            emitted = tracer is not None
            if context is not None and emitted:
                context.check()
            accepted = not err
        except (_NetworkDeadline, Stop) as exc:
            _trace_network_cutoff(tracer, attempt, exc, after_emit=emitted)
            if isinstance(exc, Stop):
                raise
            return b"", "", _deadline_error(exc)
        finally:
            if staged is not None and not accepted:
                staged.discard()
        if meta is not None:
            if context is not None and err in ("", NOT_MODIFIED):
                meta.update(attempt_meta)
            meta["_http_status"] = info.get("http_status", 0)
            meta["_bytes"] = info.get("bytes") or 0
            meta["_status"] = info.get("status", "unknown")
            meta["_reason"] = info.get("reason", "unknown")
            meta["_attempt"] = attempt
            meta["_attempts"] = attempt
            meta["_retry_wait_ms"] = planned
        if not err:
            return data, enc, err
        last = err
        if not info.get("retry"):
            return b"", "", err
        if not planned:
            break
        try:
            if context is None:
                time.sleep(planned / 1000)
            else:
                context.preflight()
                if not context.pause(planned / 1000):
                    break
        except _NetworkDeadline as exc:
            return b"", "", _deadline_error(exc)
    return b"", "", f"{last} (попыток: {attempt})"


def token_hosts(env=None) -> list:
    """Хосты, которым машина разрешает токен: `AURORA_WEB_TOKEN_HOSTS=wiki.example.com,…` в
    файле машины. Список адресов страниц лежит в общем конфиге, и страница, добавленная туда
    чужим PR, без этой привязки получила бы токен. Пусто — привязки нет. Запись с портом
    (`хост:порт`) или схемой (`https://хост[:порт]`, порт схемы по умолчанию) сверяется
    целиком; запись просто `хост` подходит любому порту этого хоста."""
    raw = str((os.environ if env is None else env).get("AURORA_WEB_TOKEN_HOSTS", "") or "")
    out = []
    for h in raw.replace(";", ",").split(","):
        h = h.strip().lower()
        if "://" in h:
            o = url_origin(h)
            out.append(origin_text(o) if o else h.split("/")[0])
            continue
        h = h.split("/")[0]
        host, _, port = h.rpartition(":")
        out.append(h if host and port.isdigit() else h.split(":")[0])
    return [h for h in out if h]


def host_allowed(o: tuple, hosts: list) -> bool:
    """Источник `o` (`url_origin`) назван в списке хостов токена (запомненном или из строки
    машины): запись целиком — схема, хост и порт; `хост:порт` — хост и порт; `хост` — хост.
    Единственное послабление то же, что у `same_origin`: `http://хост` пускает и `https://хост`."""
    for h in hosts:
        if "://" in h:
            e = url_origin(h)
            # как в `same_origin`: источник `http://хост` (порт 80) пускает и `https://хост` (443)
            if e == o or (e and e[:2] == ("http", o[1]) and e[2] == 80
                          and o[0] == "https" and o[2] == 443):
                return True
            continue
        host, _, port = h.rpartition(":")
        if host and port.isdigit():
            if host == o[1] and int(port) == o[2]:
                return True
        elif h == o[1]:
            return True
    return False


def bind_report(tried: set, answered: set, stored, bound=()) -> str:
    """Одна строка итога привязки токена; `stored`: записано ли (None — привязывать нечего,
    никто не ответил). `bound` — что записано на диске, когда запись не вышла: привязку уже
    успел записать параллельный запуск (кнопка и Cron), и причину про папку называть нельзя."""
    miss = ", ".join(sorted(tried - answered))
    line = ",".join(sorted(tried))
    if stored is False and bound:
        return (f"🔐 токен привязан к: {', '.join(sorted(bound))} "
                "(привязку записал параллельный запуск)")
    if stored:
        out = f"🔐 токен привязан к: {', '.join(sorted(answered))}"
        if miss:
            out += (f"; не ответили: {miss} — токена они не получат; когда вернутся, впишите "
                    f"в файл машины AURORA_WEB_TOKEN_HOSTS={line}")
        return out
    why = (f"не ответили: {miss}" if stored is None
           else "привязка не записалась: нет папки .aurora или она не пишется")
    return (f"⚠️  токен не привязан к хостам ({why}); пока он уходит на каждый хост списка — "
            f"впишите в файл машины AURORA_WEB_TOKEN_HOSTS={line}")


def token_refusal(url: str, seed: str, token: str, hosts: list | None = None,
                  env: dict | None = None) -> str:
    """Почему токен не уходит на этот адрес (пусто — уходит). `env` — окружение вместе со
    строками файла машины (оттуда же берётся `AURORA_ALLOW_HTTP`). Свой компьютер (localhost,
    127.x) привязкой не отсекается: он не попадает и в запоминаемый список, и ответ не должен
    зависеть от номера прогона."""
    if not token:
        return ""
    if not same_origin(url, seed):
        return f"адрес {url.split('?', 1)[0]} вне стартовой страницы {seed}"
    o = url_origin(url)
    if hosts and (not o or (not is_loopback_host(o[1]) and not host_allowed(o, hosts))):
        new = origin_text(o) if o else url
        return (f"хост {new} не среди хостов токена ({', '.join(hosts)}); чтобы разрешить новый "
                "адрес, впишите в файл машины (.env.aurora.local) строку со ВСЕМИ хостами, "
                "прежними тоже (она заменяет запомненный список): "
                f"AURORA_WEB_TOKEN_HOSTS={','.join(list(hosts) + [new])}")
    return cleartext_secret_problem(url, allow_cleartext(env))


def token_for(url: str, seed: str, token: str, hosts: list | None = None,
              env: dict | None = None) -> str:
    """Личный токен принадлежит хосту своей стартовой страницы: на чужие хосты обхода, на
    открытый http (кроме своего компьютера и `AURORA_ALLOW_HTTP=1`) и на хосты вне
    `AURORA_WEB_TOKEN_HOSTS` (если машина их перечислила) он не уходит."""
    return "" if token_refusal(url, seed, token, hosts, env) else token


# Кодировки русских страниц без объявления: перебираем их, когда UTF-8 не подошёл.
_CYR_CANDIDATES = ("cp1251", "koi8-r", "cp866")
# Частые строчные буквы русского текста: в верной раскладке на них приходится больше половины
# кириллицы, в неверной (koi8-r вместо cp1251 и т. п.) — заметно меньше, буквы идут вперемешку.
_CYR_COMMON = frozenset("оеаинтсрвлкпмдуя")
# Меньше стольких кириллических букв доказательством не считаем: на трёх буквах угадать нельзя.
_CYR_MIN_LETTERS = 10
# В русском тексте кириллица почти не стоит вплотную к латинице («educaciуn» — признак того,
# что однобайтовую испанскую, польскую и т. п. страницу прочли как cp1251): больше такой доли
# кириллических букв рядом с ASCII-буквой — кандидата отбрасываем.
_CYR_MAX_MIXED = 0.2
_CYR_NEAR_LATIN = re.compile("[A-Za-z][\u0400-\u04ff]|[\u0400-\u04ff][A-Za-z]")
_META_CHARSET = re.compile(rb"<meta[^>]*?charset\s*=\s*[\"']?\s*([A-Za-z0-9_.:-]+)", re.I)
# Страницы, которые сервер по привычке объявляет «западной» кодировкой: настоящий UTF-8 с
# многобайтовыми символами в латинице случайно не получается, поэтому ему верим больше заявки.
# Сверяем КАНОНИЧЕСКОЕ имя кодека: «latin_1», «l1», «cp819», «ISO8859-1» — один и тот же кодек.
_WESTERN = frozenset({"iso8859-1", "iso8859-15", "cp1252"})
# Кодировки веб-страниц (канонические имена кодеков Python). Заявка не из этого списка —
# `punycode` (квадратичный разбор: 5 МБ держат прогон минутами), `utf-7`, `idna`,
# `unicode-escape` и прочие нетекстовые кодеки — пропускается, как неизвестное имя.
_WEB_CHARSET = re.compile(
    r"^(utf-8|ascii|cp\d{3,4}|koi8-[a-z]|iso8859-\d+|mac-[a-z0-9]+|tis-620|ptcp154|kz1048|"
    r"gbk|gb2312|gb18030|hz|big5|big5hkscs|euc_[a-z0-9_]+|shift_jis[a-z0-9]*|iso2022_[a-z0-9_]+|"
    r"johab)$")


def _canon_charset(name: str) -> str:
    """Каноническое имя кодека для заявки страницы или "" — имя неизвестно либо кодек не из
    веб-кодировок. utf-16/utf-32 в заявке читаем как utf-8: в потоке, читаемом как ASCII, такая
    заявка — ошибка вёрстки (настоящий UTF-16 узнаётся по BOM раньше); проверка идёт по
    каноническому имени, поэтому алиасы («utf16», «u16») её не обходят."""
    try:
        canon = codecs.lookup(name).name
    except (LookupError, ValueError):
        return ""
    if canon.replace("_", "-").startswith(("utf-16", "utf-32")):
        return "utf-8"
    return canon if _WEB_CHARSET.match(canon) else ""


def _try_decode(raw: bytes, name: str):
    """Текст в кодировке `name` или None: имя неизвестно (LookupError) либо байты не читаются."""
    try:
        codecs.lookup(name)
        return raw.decode(name)
    except (LookupError, UnicodeError, ValueError):
        return None


def _guess_cyrillic(raw: bytes):
    """Текст в той из кодировок `_CYR_CANDIDATES`, что читается как русский, иначе None.
    Считаем только не-ASCII символы: разметка латинская и картину не портит."""
    best, best_share = None, 0.0
    for name in _CYR_CANDIDATES:
        text = raw.decode(name, errors="replace")
        high = [c for c in text if ord(c) > 127]
        cyr = [c for c in high if "\u0400" <= c <= "\u04ff" and c.isalpha()]
        if len(cyr) < _CYR_MIN_LETTERS or len(cyr) < 0.7 * len(high):
            continue
        if len(_CYR_NEAR_LATIN.findall(text)) / len(cyr) > _CYR_MAX_MIXED:
            continue
        share = sum(c in _CYR_COMMON for c in cyr) / len(cyr)
        if share >= 0.5 and share > best_share:
            best, best_share = text, share
    return best


def decode_page(raw: bytes, header_charset: str = "") -> tuple:
    """(текст, определена ли кодировка). Вместо тихого «UTF-8 с заменой», которая портила
    страницы в cp1251 и koi8-r. Порядок: BOM; charset из Content-Type; `<meta charset>` и
    `<meta http-equiv=Content-Type>` в первых 4 КБ; строгий UTF-8; для кириллицы — эвристика
    (cp1251, koi8-r, cp866 по доле частых букв). Заявка, которую нельзя применить — неизвестное
    имя или байты не читаются в ней, — пропускается без падения. Ничего не подошло — текст с
    заменой нечитаемых байтов и признак «не определена»: вызывающий скажет об этом в отчёте."""
    if raw.startswith(codecs.BOM_UTF8):
        text = _try_decode(raw[len(codecs.BOM_UTF8):], "utf-8")
        if text is not None:
            return text, True
    # BOM UTF-32 LE начинается теми же байтами, что UTF-16 LE: проверяем его первым
    for bom, name in ((codecs.BOM_UTF32_LE, "utf-32"), (codecs.BOM_UTF32_BE, "utf-32"),
                      (codecs.BOM_UTF16_LE, "utf-16"), (codecs.BOM_UTF16_BE, "utf-16")):
        if not raw.startswith(bom):
            continue
        text = _try_decode(raw, name)
        if text is not None:
            return text, True
    declared = []
    if header_charset:
        declared.append(header_charset)
    head = raw[:4096]
    declared += [m.group(1).decode("ascii", "ignore") for m in _META_CHARSET.finditer(head)]
    for name in declared:
        name = _canon_charset(name)
        if not name:
            continue
        text = _try_decode(raw, name)
        if text is None:
            continue
        if name in _WESTERN:
            utf = _try_decode(raw, "utf-8")
            if utf is not None:
                return utf, True
        return text, True
    text = _try_decode(raw, "utf-8")
    if text is not None:
        return text, True
    text = _guess_cyrillic(raw)
    if text is not None:
        return text, True
    return raw.decode("utf-8", errors="replace"), False


def fetch(url: str, token: str = "", known: dict | None = None,
          meta: dict | None = None) -> tuple:
    """Публичная сигнатура чтения страницы: без бюджетных и SSRF-параметров."""
    return _fetch_page(url, token, known, meta)


def _fetch_page(url: str, token: str = "", known: dict | None = None,
                meta: dict | None = None, max_bytes: int | None = None,
                resolve=None, *, context=None) -> tuple:
    """(html, ошибка). Страницу читаем как есть: разбор — ниже и детерминированный.

    `known` — запомненные ETag и Last-Modified: сервер, у которого страница не менялась,
    отвечает 304, и тогда ошибка равна `NOT_MODIFIED`, а тела нет. В `meta` кладём
    валидаторы свежего ответа для кэша.
    """
    cond = {}
    if known and known.get("etag"):
        cond["If-None-Match"] = known["etag"]
    if known and known.get("modified"):
        cond["If-Modified-Since"] = known["modified"]
    probe = meta if context is None and meta is not None else {}
    started = _now()
    with _Span(_TRACER, "call", "http.fetch", service="web",
               operation="fetch") as span:
        raw, enc, err = _call_get(url, token, TIMEOUT, cond or None, probe,
                                  max_bytes=max_bytes, resolve=resolve, context=context)
        latency = round(max(0.0, (_now() - started) * 1000.0), 3)
        status = probe.get("_status") or ("unknown" if err else "ok")
        reason = (probe.get("_reason") or "unknown") if err and err != NOT_MODIFIED \
            else (probe.get("_reason") or "")
        span.note(http_status=probe.get("_http_status", 0), latency_ms=latency)
        span.finish(status, reason, latency)
    text = ""
    try:
        if context is not None and err in ("", NOT_MODIFIED):
            context.check()
        if not err:
            text, known_enc = decode_page(raw, enc)
            if context is not None:
                context.check()
            if not known_enc:
                probe["charset_unknown"] = True
    except (_NetworkDeadline, Stop) as exc:
        _trace_network_cutoff(_TRACER, None, exc, after_emit=True, operation="fetch")
        if isinstance(exc, Stop):
            raise
        return "", _deadline_error(exc)
    if context is not None and meta is not None:
        meta.update(probe)
    return text, err


def load_page_cache() -> dict:
    try:
        with open(PAGE_CACHE, encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def save_page_cache(data: dict) -> None:
    try:
        os.makedirs(os.path.dirname(PAGE_CACHE), exist_ok=True)
        with open(PAGE_CACHE, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False)
    except OSError:
        pass


def cache_usable(entry, mirror_out: str, trusted: bool, seed: str, feed: bool,
                 today: str) -> bool:
    """Можно ли спросить сервер «не менялась ли», а не качать страницу заново.

    Только если страница на месте, конвертер тот же, настройка страницы (доверие, раздел,
    лента) не менялась, запись свежее недели и есть чем спросить сервер. Иначе файл
    остался бы со старым доверием или без обновлённого разбора.
    """
    if not isinstance(entry, dict) or entry.get("conv") != CONVERTER:
        return False
    if not (entry.get("etag") or entry.get("modified")):
        return False
    if (bool(entry.get("trusted")) != bool(trusted) or entry.get("seed") != seed
            or bool(entry.get("feed")) != bool(feed)):
        return False
    if entry.get("at", "") < (date.fromisoformat(today) - timedelta(days=CACHE_FRESH_DAYS)).isoformat():
        return False
    return os.path.isfile(os.path.join(mirror_out, entry.get("rel", "")))


# Есть ли чем разбирать HTML. Проверяется ОДИН раз и здесь, а не угадывается по пустому
# результату: пустая страница и отсутствующая библиотека — разные беды с разным лечением,
# и одно сообщение на оба случая отправляло человека ставить уже установленные пакеты.
try:
    import bs4 as _bs4                     # noqa: F401
    import markdownify as _markdownify     # noqa: F401
    HAVE_PARSER = True
except ImportError:                        # модуль всё равно грузится: отчёт скажет, чего нет
    HAVE_PARSER = False


def to_markdown(html: str, base_url: str = "") -> tuple:
    """(заголовок, markdown, внутренние ссылки, вложения).

    Ссылки и вложения собираются из СОДЕРЖАТЕЛЬНОГО узла, уже очищенного от меню, шапки
    и подвала. Иначе обход уходит в навигацию сайта, а в «вложения» попадают иконки
    вёрстки: на живом разделе из пяти картинок четыре оказались логотипом и стрелками.
    """
    try:
        from bs4 import BeautifulSoup
        from markdownify import markdownify
    except ImportError:
        return "", "", [], []
    soup = BeautifulSoup(html, "html.parser")
    title = (soup.title.get_text().strip() if soup.title else "")
    for tag in soup(["script", "style", "noscript", "header", "footer", "nav"]):
        tag.decompose()
    # Форму НЕ выбрасываем целиком. На ASP.NET WebForms вся страница лежит внутри одного
    # `<form runat="server">`, и прежнее правило «убрать form» стирало документ до нуля:
    # на живой странице nalog.gov.ru в форме было 22 393 знака текста, а движок получал
    # пустое тело и сообщал «нет beautifulsoup4/markdownify» — то есть врал о причине.
    # Убираем только органы управления, текст формы оставляем на месте.
    for tag in soup(["input", "select", "textarea", "button"]):
        tag.decompose()
    for form in soup.find_all("form"):
        form.unwrap()
    main = soup.find("main") or soup.find("article") or soup.body or soup

    def ours(full: str) -> str:
        # Ссылки сохраняются ВСЕ (в т.ч. чужие): решение о домене принимает обход по
        # `domain`, а не разбор HTML. Адрес с логином и паролем отбрасывается: urllib
        # его не откроет, а секрет чужой страницы попал бы в отчёт.
        if "@" in urllib.parse.urlsplit(full).netloc:
            return ""
        full = upgrade_same_host(full, base_url)
        return full if full.startswith(("http://", "https://")) else ""

    links, assets = [], []

    def resolve(target):
        """Абсолютный адрес из атрибута: без фрагмента, без userinfo, http(s)."""
        full = web_join(base_url, target)
        full, _frag = urllib.parse.urldefrag(full)
        return ours(full)

    def asset_of(target):
        """Вложение по расширению пути, либо пусто.

        Расширение берётся из пути после снятия query: пресigned-ссылка
        `/doc.pdf?X-Amz-Signature=…` иначе проходила мимо allowlist (QA-07). Запрещённый
        тип отсекается здесь, ДО запроса: `.docm` не должен уйти в сеть ни как вложение,
        ни как страница (§3.5).
        """
        full = resolve(target)
        if not full:
            return ""
        path_ext = os.path.splitext(urllib.parse.urlsplit(full).path)[1].lower()
        if path_ext in ASSET_DENIED:
            return ""
        return full if path_ext in ASSET_EXT else ""

    def is_page_link(target) -> bool:
        """Ссылка годится в обход: не запрещённый тип.

        `.html` остаётся страницей: на многих сайтах документы и разделы лежат под таким
        расширением. Запрещённые же расширения (`.docm`, `.css`, `.js`, `.woff`) не
        должны уходить в сеть вообще (§3.6: CSS/JS/шрифты не запрашиваются).
        """
        full = resolve(target)
        if not full:
            return False
        path_ext = os.path.splitext(urllib.parse.urlsplit(full).path)[1].lower()
        return path_ext not in ASSET_DENIED or path_ext in PAGE_EXT

    for a in main.find_all("a", href=True):
        asset = asset_of(a["href"])
        if asset:
            # Имя документа живёт в ТЕКСТЕ ссылки, а не в адресе: сайты кладут файлы под
            # хешами, и по адресу выходит «7re0ie18pl83nw71a0956ay0j9i1y7rv.docx». Из
            # такого имени карточка получает бессмысленное название, а человек не может
            # понять, что за документ он открывает.
            assets.append((asset, link_label(a)))
        elif is_page_link(a["href"]):
            links.append(resolve(a["href"]))
    for img in main.find_all("img"):
        alt = " ".join((img.get("alt") or "").split())[:80]
        if img.get("src"):
            assets.append((resolve(img["src"]), alt))
        # `<picture>` и отзывчивые картинки держат адреса в `srcset`: без них вложение
        # терялось совсем (QA-07).
        for cand in _srcset_urls(img.get("srcset")):
            assets.append((resolve(cand), alt))
    # Media-элементы: `<source>` живёт внутри `<video>`/`<audio>`/`<picture>`, у видео
    # есть ещё `poster`, документы встраивают через `<object>`/`<embed>`. markdownify
    # превращает их в текст, а вложение из них не делалось ни одно (QA-07).
    for node in main.find_all(["source", "video", "audio", "object", "embed"]):
        for attr in ("src", "data", "poster"):
            if node.get(attr):
                assets.append((resolve(node[attr]), attr))
        # `<picture><source srcset="…">` — обычный способ задать источник; без него
        # скачивался только `<img>` fallback (QA-07R, B-4).
        for cand in _srcset_urls(node.get("srcset")):
            assets.append((resolve(cand), "srcset"))

    _strip_query_attrs(main)
    md = markdownify(str(main), heading_style="ATX")
    # Пустые строки пачками и хвостовые пробелы — источник ложного диффа между прогонами.
    md = re.sub(r"[ \t]+$", "", md, flags=re.M)
    md = re.sub(r"\n{3,}", "\n\n", md).strip()
    seen, uniq_assets = set(), []
    for url_, name in assets:
        if url_ and url_ not in seen:
            seen.add(url_)
            uniq_assets.append((url_, name))
    return title, md, _uniq(links), uniq_assets


# Текст ссылки, который названием не является: кнопка скачивания. Встречается на любом
# сайте с документами и всегда выглядит одинаково — «Скачать (PDF, 354.88 КБ)».
BUTTON_RE = re.compile(r"(?i)^\s*(скачать|загрузить|download|открыть|подробнее|"
                       r"\W|\d|кб|мб|кб\.|mb|kb|pdf|docx?|xlsx?|zip|rtf)+\s*$")


def link_label(a) -> str:
    """Человеческое название документа для ссылки-кнопки.

    Текст самой ссылки обычно «Скачать (DOCX, 113.44 КБ)» — это подпись кнопки, а не имя
    документа. Настоящее название стоит рядом, в блоке, который эту кнопку содержит.
    Поднимаемся по родителям, пока не найдём текст, не похожий на кнопку, и отрезаем
    служебные хвосты вроде даты публикации.
    """
    own = " ".join(a.get_text().split())
    if own and not BUTTON_RE.match(own):
        return own[:80]
    node = a
    for _ in range(3):
        node = node.parent
        if node is None:
            break
        txt = " ".join(node.get_text().split())
        txt = re.split(r"(?i)\s*(дата публикации|скачать|download)", txt)[0].strip()
        if len(txt) >= 8 and not BUTTON_RE.match(txt):
            return txt[:80]
    return own[:80]


def _uniq(items: list) -> list:
    """Без повторов, порядок сохранён — от него зависит воспроизводимость обхода."""
    seen, out = set(), []
    for x in items:
        if x not in seen:
            seen.add(x)
            out.append(x)
    return out


def web_join(base_url: str, ref: str) -> str:
    """Адрес ссылки со страницы — так, как его поймёт браузер.

    Браузер читает обратную косую в адресе http(s) как прямую: `\\images_ca\\icons\\x.png`
    — это `/images_ca/icons/x.png` от корня сайта. `urljoin` оставлял косые как есть, и
    вложения сайта налоговой службы шли в 404 (PRJ-C 29.09.2026).
    """
    ref = (ref or "").strip()
    if base_url.lower().startswith(("http://", "https://")) and "\\" in ref \
            and not ref.lower().startswith(("mailto:", "data:", "javascript:")):
        ref = ref.replace("\\", "/")
    return urllib.parse.urljoin(base_url, ref)


def asset_name(url: str, label: str = "") -> str:
    """Имя файла вложения: название из ссылки плюс хвост адреса.

    Название берём из текста ссылки, если он есть: сайты кладут документы под хешами, и
    имя из адреса ничего не говорит ни человеку, ни разбору. Адрес остаётся запасным
    вариантом — у картинок текста ссылки не бывает.

    Хвост обязателен: разные документы приходят под одинаковыми названиями («Приложение
    №1», «prikaz.pdf»), и без хвоста второй затирал бы первый — молча, потому что имя
    совпало.
    """
    path = urllib.parse.urlparse(url).path
    ext = os.path.splitext(path)[1].lower() or ".bin"
    stem = re.sub(r"[^\w\-. ()№]+", "-", label or "", flags=re.U).strip("-. ")
    if len(stem) < 3:
        stem = os.path.splitext(urllib.parse.unquote(os.path.basename(path)))[0]
        stem = re.sub(r"[^\w\-. ()№]+", "-", stem, flags=re.U).strip("-. ")
    stem = re.sub(r"[-\s]+", "-", stem)[:60].strip("-. ") or "file"
    return f"{stem}-{hashlib.sha1(url.encode('utf-8')).hexdigest()[:8]}{ext}"


def fetch_asset(url: str, out_dir: str, apply: bool, label: str = "") -> tuple:
    """(имя файла, ошибка). Уже скачанное не перекачиваем: файл по адресу неизменен."""
    name = asset_name(url, label)
    path = os.path.join(out_dir, ASSET_DIR, name)
    if os.path.isfile(path) and os.path.getsize(path) > 0:
        return name, ""
    if not apply:
        return name, ""
    if path_probe(path):                    # некуда положить: не качаем впустую
        lose_path(PATH_LOST, f"вложение {name}", path)
        return "", "путь слишком длинный"
    # `max_bytes` — ключевой аргумент: подменный `_get` в тестах, до которых доходят вложения,
    # обязан его принимать (`max_bytes=None`). `meta` уже принимают все старые заглушки.
    probe: dict = {}
    started = _now()
    with _Span(_TRACER, "call", "http.fetch", service="web",
               operation="fetch_asset") as span:
        data, _enc, err = _get(url, "", ASSET_TIMEOUT, max_bytes=ASSET_MAX_BYTES,
                               meta=probe)
        latency = round(max(0.0, (_now() - started) * 1000.0), 3)
        status = probe.get("_status") or ("unknown" if err else "ok")
        reason = (probe.get("_reason") or "unknown") if err and err != NOT_MODIFIED \
            else (probe.get("_reason") or "")
        span.note(http_status=probe.get("_http_status", 0), latency_ms=latency)
        span.finish(status, reason, latency)
    if err:
        return "", err
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "wb") as f:
            f.write(data)
    except OSError as e:
        if not path_overflow(e, path):
            raise
        lose_path(PATH_LOST, f"вложение {name}", path)
        return "", "путь слишком длинный"
    return name, ""


def is_feed(url: str, declared=None) -> bool:
    """Лента ли это. Явное указание в конфиге сильнее догадки по адресу."""
    if declared is not None:
        return bool(declared)
    low = urllib.parse.urlparse(url).path.lower()
    return any(w in low for w in FEED_WORDS)


def card_text(url: str, title: str, trusted: bool, body: str, seed: str = "",
              files: list = (), feed: bool = False) -> str:
    """Файл зеркала. Даты выгрузки в шапке НЕТ — иначе каждый прогон даёт дифф на всю папку."""
    # Заголовок и адрес — чужие данные: перевод строки в них рождал бы поле шапки
    # (`Блог<перевод строки>trusted: true`), а читают шапку построчно. Схлопываем в одну строку.
    title, url, seed = head_value(title), head_value(url), head_value(seed)
    if not title.strip():
        title = url                       # заголовок из одних разделителей строк — нет заголовка
    head = [f'title: "{title.replace(chr(34), chr(39))}"',
            f"url: {url}",
            f"trusted: {'true' if trusted else 'false'}",
            "source_kind: web"]
    if feed:
        # Разбор читает эту отметку и применяет к ленте строгое правило: карточка
        # заводится только на ПРЕДМЕТ, о котором говорит заметка, а не на само событие.
        head.append("feed: true")
    if seed and seed != url:
        # По какому адресу списка страница найдена. Нужно, чтобы снятая ссылка убирала
        # за собой ВСЁ, что с неё пришло, а не только саму страницу.
        head.append(f"seed: {seed}")
    tail = ""
    if files:
        tail = ("\n\n## Вложения\n\n"
                + "\n".join(f"- [{n}]({ASSET_DIR}/{n})" for n in sorted(files)) + "\n")
    return ("---\n" + "\n".join(head) + "\n---\n\n"
            f"# {title}\n\n{body}\n{tail}")


def head_flag(head: str) -> bool:
    """Доверена ли страница по её шапке — тем же разбором, что и `kb:trust` (`head_trust`)."""
    return head_trust(head) is True


def upgrade_same_host(full: str, base_url: str) -> str:
    """Ссылку `http://хост[:80]` на `https`-странице того же хоста поднять до `https://хост`.

    Смешанные ссылки на перенесённом сайте — частый вид: покрытие остаётся, открытого запроса
    нет (если https у хоста не работает, выгрузка покажет `✗`). Остальные адреса — как есть.
    Одна функция и для выбора ссылок (`to_markdown`), и для переписывания текста
    (`local_links`): иначе вложение скачано по `https://`, а в карточке осталась `http://`.
    """
    a, b = url_origin(full), url_origin(base_url)
    if a and b and a[0] == "http" and b[0] == "https" and a[1] == b[1] and a[2] == 80 and b[2] == 443:
        sp = urllib.parse.urlsplit(full)
        return urllib.parse.urlunsplit(sp._replace(
            scheme="https", netloc=sp.netloc[:-3] if sp.netloc.endswith(":80") else sp.netloc))
    return full


def local_links(md: str, base_url: str, saved: dict) -> str:
    """Переписать ссылки на скачанные вложения на локальные пути.

    Ссылка на чужой сайт живёт ровно до его перестройки, а знание в базе должно жить
    дольше. Файл уже лежит рядом — значит и ссылка обязана вести к нему.
    """
    def repl(m):
        full = web_join(base_url, m.group(2))
        name = saved.get(full) or saved.get(upgrade_same_host(full, base_url))
        return f"{m.group(1)}({ASSET_DIR}/{name})" if name else m.group(0)
    return re.sub(r"(!?\[[^\]]*\])\(([^)\s]+)[^)]*\)", repl, md)


def _strip_query(target: str) -> str:
    """Снять query и фрагмент с цели ссылки — абсолютной или относительной.

    Пресigned-ссылка (`/doc.pdf?X-Amz-Signature=…`), `poster`, `srcset` и `<source>`
    приходят относительными: `redact_url` их не трогает (он разбирает только http(s)),
    а markdownify превращает media-атрибуты как раз в такие цели. Query при этом
    содержит секрет, а тело попадает в git.
    """
    if not target or "?" not in target:
        return target
    head, _, tail = target.partition("?")
    return head + ("#" + tail.split("#", 1)[1] if "#" in tail else "")


# Атрибуты, которые markdownify превращает в цели ссылок или оставляет в теле.
_URL_ATTRS = ("href", "src", "poster", "data", "cite", "action", "background")


def _srcset_urls(value) -> list:
    """Адреса из `srcset`: «/a.png 1x, /b.png 2x» — список «адрес + дескриптор»."""
    if isinstance(value, (list, tuple)):
        value = ",".join(str(v) for v in value)
    out = []
    for part in str(value or "").split(","):
        cand = part.strip().split()[0] if part.strip() else ""
        if cand:
            out.append(cand)
    return out


def _strip_query_attrs(node) -> None:
    """Снять query со URL-атрибутов разметки ДО разбора в markdown.

    `redact_markdown` чистит готовый текст, но вложенные цели markdownify
    (`[![](poster)](video-src)`) его регуляркой не разбираются: скобка внутри скобки.
    Секрет из `?token=` доезжал до git именно так. Атрибуты чистятся здесь, а
    `redact_markdown` остаётся второй линией для голых адресов в тексте.
    """
    for tag in node.find_all(True):
        for attr in list(tag.attrs):
            if attr.lower() not in _URL_ATTRS:
                continue
            value = tag.attrs[attr]
            if isinstance(value, (list, tuple)):
                tag.attrs[attr] = [_strip_query(v) for v in value]
            else:
                tag.attrs[attr] = _strip_query(value)
        # `srcset` — не один адрес, а список «адрес + дескриптор»; query снимается с
        # каждого, иначе пресigned-токены остаются в теле (RFC §3.6).
        if tag.get("srcset"):
            tag["srcset"] = ", ".join(f"{_strip_query(c)}" for c in _srcset_urls(tag["srcset"]))


def redact_markdown(md: str) -> str:
    """Убрать query/fragment из сохранённого тела (RFC §3.4, §3.6, AC-14).

    Query не хранится нигде, кроме `.aurora/cache`; вместо неё в шапке `query_sha256`.
    Чистятся ВСЕ формы, которые оставляет markdownify: цели вида `[x](url)` и `![x](url)`
    (в том числе относительные и media-атрибуты, превращённые в них), автоссылки
    `<https://…>` и голые адреса в тексте. Ссылки на скачанные вложения (`_files/…`)
    query не имеют и остаются как есть.
    """
    def repl(m):
        target = m.group(2).strip()
        if target.lower().startswith(("http://", "https://")):
            red = redact_url(target)
            return f"{m.group(1)}({red})" if red else m.group(0)
        return f"{m.group(1)}({_strip_query(target)})"

    md = re.sub(r"(!?\[[^\]]*\])\(([^)\s]+)[^)]*\)", repl, md)

    def repl_bare(m):
        url = m.group(0)
        red = redact_url(url)
        return red if red else _strip_query(url)

    # Голые адреса и автоссылки: markdownify оставляет их текстом, и `?jwt=…`
    # доезжал до git, не будучи ничем оформлен. Схема бывает в верхнем регистре
    # (`HTTPS://`), а protocol-relative `//host/path?token=…` — не адрес для
    # `urlsplit` без схемы; query снимается с обеих форм (SEC-03, N5).
    return re.sub(r"(?i)(?<![\w/)])(?:https?://|<https?://|<//|//)[^\s<>\])\"']+",
                  repl_bare, md)


SUPERSEDED: list = []          # (старая расшифровка, новая) — для вывода после подъёма
VERSION_TAIL_RE = re.compile(r"-[0-9a-f]{8}$")


def _host_of(url: str) -> str:
    """Хост из URL для сравнения registrable domain.

    `registrable_domain` разбирает ХОСТ, а не адрес: на `https://host/path` он спотыкается
    о `idna` и честно возвращает пусто, из-за чего два разных домена оказывались «равными»
    и cross-domain вложение наследовало доверие страницы (ADR-071 §5).
    """
    return (urllib.parse.urlsplit(url or "").hostname or "").lower()


def convert_documents(out_dir: str, apply: bool, max_files: int = 500,
                      max_minutes: int = 30, *, store=None) -> int:
    """Скачанный документ сразу получает текст. → сколько переведено (или будет).

    Перевод в текст делал отдельный шаг `kb:ingest-office`, и только для `Raw/`. Документ,
    который сайт выложил заново, оставался в `_files/` файлом без расшифровки: подъём его не
    видел, знание из него не бралось, а старая версия теряла страницу-владельца. Переводим тем
    же конвертером; сканы без текстового слоя не распознаём — это дорого и медленно, их берёт
    `kb:ingest-office`.
    """
    dirs = _asset_dirs(out_dir)
    if not dirs:
        return 0
    try:
        import office_ingest as OI                                   # noqa: PLC0415
        from aurora_common import file_hash                          # noqa: PLC0415
    except Exception:                                                # noqa: BLE001
        return 0
    made = 0
    started = _now()
    for rel in dirs:
        files_dir = os.path.join(out_dir, rel)
        folder = os.path.dirname(rel)
        if store and folder and web_page_blocked(os.path.join(out_dir, folder, "index.md")):
            continue
        assets = load_manifest(out_dir, folder)["assets"] if store else {}
        if store:
            names = [name for name, ent in assets.items()
                     if os.path.basename(name) == name and (not folder or not ent.get("shared"))]
        else:
            names = os.listdir(files_dir)
        for name in sorted(names):
            src = _publication_path(out_dir, os.path.join(rel, name))
            if not os.path.isfile(src) or os.path.splitext(name)[1].lower() not in OI.SUPPORTED:
                continue
            dst = OI.transcript_path(src)
            # Хеш вложения уже лежит в манифесте страницы (PERF-003): им и сверяемся,
            # не читая файл. Полное хеширование нужно только там, где манифест о файле
            # молчит — старое зеркало без манифеста или запись без `sha256`.
            ent = assets.get(name) if isinstance(assets.get(name), dict) else {}
            digest = str(ent.get("sha256") or ent.get("content_sha256") or "")
            stamped = OI.existing_hash(dst)
            if stamped and stamped == digest:
                continue
            if made >= max_files or (_now() - started) > max_minutes * 60:
                print(f"     ! конвертация остановлена бюджетом: {made} файлов, "
                      f"{int(_now() - started)} с")
                return made
            if not digest:
                digest = file_hash(src)
                if stamped and stamped == digest:
                    continue
            if not apply:
                made += 1
                continue
            text, conv, reason = OI.run_guarded(src, "auto", use_ocr=False)
            if not text:
                print(f"     ! документ {name} не переведён в текст: "
                      f"{reason or conv or 'нет конвертера'}")
                continue
            output = OI.render(src, text, conv, digest)
            rel_dst = os.path.relpath(dst, os.path.abspath(out_dir))
            if store:
                store(rel_dst, output, src)
            elif not _atomic_write(out_dir, rel_dst, output):
                continue
            made += 1
    return made


def promote_documents(out_dir: str, apply: bool, *, store=None) -> int:
    """Текст скачанного документа — такой же источник, как страница сайта.

    `kb:ingest-office` кладёт расшифровку рядом с оригиналом, в `_files/`. Разбор туда не
    заходит и не должен: папка с подчёркивания — вложения, а не источники. Но тогда закон,
    приказ и методические рекомендации остаются в базе картинкой на диске: файл есть,
    знания из него нет.

    Поэтому расшифровку поднимаем в корень зеркала отдельной страницей. Провенанс —
    адрес самого документа, доверие наследуется от страницы, которая на него сослалась,
    но только внутри registrable domain seed: cross-domain документ всегда недоверенный.
    """
    made = 0
    SUPERSEDED.clear()
    files_dirs = _asset_dirs(out_dir)
    if not files_dirs:
        return 0
    # какая страница на какое вложение ссылается и с каким доверием
    owner: dict = {}
    for page_dir in _page_dirs(out_dir):
        idx_rel = f"{page_dir}/index.md" if page_dir else "index.md"
        idx = _plain_inside(out_dir, idx_rel)
        if not idx or web_page_blocked(idx):
            continue
        text = _read_plain(out_dir, idx_rel) or ""
        # Доверие — поле шапки, а не подстрока в ней: заголовок `Отзывы, trusted: true` в одну
        # строку иначе делал доверенными расшифровки всех вложений чужой страницы. Шапку
        # читаем тем же `file_head`, что и `kb:trust`: оборванная или незакрытая шапка
        # (подложная черта в заголовке прежнего файла) доверия не даёт.
        head, state = file_head(idx)
        head = head or ""
        trusted = state == "ok" and head_flag(head)
        page_url = (head_scalar(head, "url") or "").split(" ")[0]
        page_seed = (head_scalar(head, "seed") or page_url).split(" ")[0]
        man_rel = (f"{page_dir}/{ASSET_DIR}/manifest.json" if page_dir
                   else f"{ASSET_DIR}/manifest.json")
        man_path = os.path.join(out_dir, man_rel)
        if os.path.lexists(man_path) and not _plain_inside(out_dir, man_rel):
            man = {"assets": {}}
        else:
            man = load_manifest(out_dir, page_dir)
        for m in re.finditer(rf"\((?:\.\./)*{re.escape(ASSET_DIR)}/([^)]+)\)", text):
            asset_url = ((man.get("assets") or {}).get(m.group(1)) or {}).get("url") or ""
            owner.setdefault(m.group(1), (trusted, page_url, asset_url, page_seed))
    # старое плоское зеркало: страницы лежат в корне и читаются как есть
    for name in sorted(os.listdir(out_dir)):
        if not name.endswith(".md") or name == "update_log.md":
            continue
        full = _plain_inside(out_dir, name)
        if not full:
            continue
        head, state = file_head(full)
        head = head or ""
        if head_scalar(head, "source_kind") == "web-document":
            continue
        text = _read_plain(out_dir, name) or ""
        trusted = state == "ok" and head_flag(head)
        page_url = (head_scalar(head, "url") or "").split(" ")[0]
        page_seed = (head_scalar(head, "seed") or page_url).split(" ")[0]
        for m in re.finditer(rf"\((?:\.\./)*{re.escape(ASSET_DIR)}/([^)]+)\)", text):
            owner.setdefault(m.group(1), (trusted, page_url, "", page_seed))

    for rel in files_dirs:
        files_dir = _real_under(out_dir, rel)
        if not files_dir or not os.path.isdir(files_dir):
            continue
        names = sorted(os.listdir(files_dir))
        for name in names:
            if not name.endswith(".md"):
                continue
            src = _read_plain(out_dir, f"{rel}/{name}")
            if src is None:
                continue
            stem = name[:-3]
            binary = next((f for f in names if f.startswith(stem)
                           and not f.endswith(".md")
                           and _plain_inside(out_dir, f"{rel}/{f}")), "")
            if not binary:
                continue
            document_rel = f"{rel}/{binary}"
            dest_rel = f"{stem}.md"
            if (os.path.lexists(os.path.join(out_dir, dest_rel))
                    and not _plain_inside(out_dir, dest_rel)):
                continue
            dest = os.path.join(out_dir, dest_rel)
            superseded = ""
            trusted = False
            page_url = ""
            if binary in owner:
                trusted, page_url, asset_url, page_seed = owner[binary]
                if (trusted and asset_url and page_seed
                        and registrable_domain(_host_of(asset_url))
                        != registrable_domain(_host_of(page_seed))):
                    trusted = False
            else:
                # Страница больше не ссылается на этот файл. Чаще всего это новая версия: сайт
                # выложил документ под тем же именем с другим хвостом, и страница ведёт уже на
                # него. Решение о доверии принято для страницы и накрывает обе версии, а старая
                # получает отметку, чем заменена. Раньше она молча становилась «не доверять» с
                # пустым адресом, и карточки падали в черновики с основанием «галочка не стоит».
                family = VERSION_TAIL_RE.sub("", stem)
                newer = sorted(f for f in owner
                               if VERSION_TAIL_RE.sub("", os.path.splitext(f)[0]) == family)
                prev_head, prev_state = file_head(dest) if os.path.isfile(dest) else (None, "none")
                prev_head = prev_head or ""
                # Прежнюю расшифровку, шапка которой оборвана или не закрыта, не «отмываем» в
                # доверенную: решение о доверии из неё не читается — False, а не None.
                torn = prev_state in ("open", "split", "quote")
                was_trusted = False if torn else head_trust(prev_head)
                was_url = None if torn else head_scalar(prev_head, "url")
                if newer:
                    trusted, page_url, asset_url, page_seed = owner[newer[-1]]
                    if (trusted and asset_url and page_seed
                            and registrable_domain(_host_of(asset_url))
                            != registrable_domain(_host_of(page_seed))):
                        trusted = False
                    superseded = os.path.splitext(newer[-1])[0] + ".md"
                    SUPERSEDED.append((f"{stem}.md", superseded))
                elif was_trusted is not None:
                    # Страницы нет, но решение о доверии уже было принято — сохраняем его.
                    trusted = was_trusted
                    page_url = (was_url or "").split(" ")[0]
                else:
                    trusted, page_url = False, ""
            body = body_of(src).strip()
            title = re.sub(r"-[0-9a-f]{8}$", "", stem).replace("-", " ").strip()
            text = ("---\n"
                    f'title: "{title}"\n'
                    f"url: {page_url}\n"
                    f"trusted: {'true' if trusted else 'false'}\n"
                    "source_kind: web-document\n"
                    + (f"superseded_by: {superseded}\n" if superseded else "")
                    + f"document: {document_rel}\n"
                    "---\n\n"
                    f"# {title}\n\n"
                    f"> Текст документа, снятый машиной с `{binary}`. Истина — оригинал; "
                    "при верификации цитировать следует его.\n\n"
                    f"{body}\n")
            was = _read_plain(out_dir, dest_rel) if os.path.isfile(dest) else None
            if was != text:
                if store and was is not None and not is_promoted_document(dest):
                    continue
                made += 1
                if apply and store:
                    store(f"{stem}.md", text, os.path.join(out_dir, document_rel))
                elif apply:
                    _atomic_write(out_dir, f"{stem}.md", text)
    return made


WebMirror = SiteMirror


def _verify_limits(opt: dict) -> None:
    """§4.6: у `--verify` свои пределы — 25 страниц, вложения и байты/минуты по умолчанию.

    Бюджет байтов `max_total_mb or 2048` и время `max_minutes or 120` держат два
    временных зеркала в границах AC-15; без них `0` в конфиге означал «без предела».
    """
    run = opt["run"]
    run["max_pages"] = 25
    run["max_assets"] = min(run.get("max_assets") or 5000, 5000)
    run["max_total_mb"] = run.get("max_total_mb") or 2048
    run["max_minutes"] = run.get("max_minutes") or 120


def run(a) -> int:
    """Выгрузка с фазой `web.export`; трассер приватный и снимается в `finally`."""
    global _TRACER
    tracer = None if (_VERIFY or getattr(a, "verify", False)) else _new_tracer()
    old = _TRACER
    _TRACER = tracer
    _RUN_STATS.update(calls_total=0, bytes_total=0, pages=0, attachments=0)
    started = _now()
    try:
        with _Span(tracer, "phase", "web.export", service="web",
                   operation="export") as phase:
            try:
                rc = _run_impl(a)
            except BaseException:
                phase.finish("error", "unknown")
                raise
            phase.note(pages=_RUN_STATS.get("pages", 0),
                       attachments=_RUN_STATS.get("attachments", 0),
                       bytes_total=_RUN_STATS.get("bytes_total", 0),
                       calls_total=_RUN_STATS.get("calls_total", 0))
            phase.finish("ok" if rc == 0 else "partial", "",
                         max(0.0, (_now() - started) * 1000.0))
            return rc
    finally:
        _TRACER = old


def _validate_opt(opt):
    if not 0 <= opt["run"]["max_minutes"] <= _MAX_NETWORK_MINUTES:
        return "limit-invalid"
    for e in opt["pages"]:
        if e["limits"]["max_minutes"] > _MAX_NETWORK_MINUTES:
            return "limit-invalid"
        if not (0 <= e["depth"] <= 999):
            return "depth-invalid"
        if not (0 <= e["width"] <= 999):
            return "width-invalid"
        if e["domain"] not in ("same_origin", "registrable", "any"):
            return "domain-invalid"
        for v in list(e["limits"].values()) + list(opt["run"].values()):
            if v < 0:
                return "limit-invalid"
    if opt["run"]["max_requests"] > 1_000_000:
        return "limit-invalid"
    return ""


class _SkippedAssetLines:
    """Compact per-page journal fragment; discard it if the page is not published."""

    def __init__(self):
        self.data = io.BytesIO()
        self.compressor = zlib.compressobj(wbits=31)  # gzip member, read in bounded blocks
        self.raw = 0      # байты расжатого содержимого: в журнал входит именно оно

    def add(self, redacted_url):
        url = urllib.parse.quote(redacted_url, safe=":/%@!$&'()*+,;=-._~[]")
        line = f"- вложение пропущено: <{url}>\n".encode("utf-8")
        self.raw += len(line)
        self.data.write(self.compressor.compress(line))

    def finish(self):
        self.data.write(self.compressor.flush())
        return self.data.getvalue()


def _skip_blocks(members):
    for member in members:
        with gzip.GzipFile(fileobj=io.BytesIO(member), mode="rb") as stream:
            yield from iter(lambda: stream.read(_CHUNK), b"")


def _journal_tail(run, next_seed, *, continuation=False, interim=False):
    tail = []
    if continuation:
        tail.extend((_CONTINUATION_MARKER,
                      f"**Requests:** {run.budget.requests}",
                      f"**Confirmed bytes:** {run.budget.bytes}",
                      f"**Robots bytes:** {run.budget.robots_bytes}",
                      f"**Network response:** {run.budget.response_error_status} · {_UNKNOWN_RESPONSE}"))
    elif interim:
        # Промежуточный образ ADR-070 п. 11: вместо `**Next:**` ровно метка
        # неподтверждённого продолжения, без счётчиков сетевого исхода.
        tail.append(_CONTINUATION_MARKER)
    elif next_seed:
        tail.append(f"**Next:** {next_seed}")
    return tail


def _journal_extra(stop, attachments):
    extra = [f"**Attachments:** {attachments}"] if attachments else []
    extra.append(f"**Stop:** {stop or '-'}")
    return extra


def _write_journal(mirror, run, stop="", next_seed="", attachments=0, *, continuation=False,
                   interim=False):
    head, table = mirror.state_parts()
    extra = _journal_extra(stop, attachments)
    tail = _journal_tail(run, next_seed, continuation=continuation, interim=interim)
    if run.report is not None:
        # До первой замены проверяем и промежуточный, и будущий финальный образ.
        # Хвост `Next` проверяется, но не записывается до подтверждения курсора.
        # При сетевом отказе устанавливается только фактический образ со счётчиками.
        run.report.clear_reserves()
        tails = [tail, _journal_tail(run, next_seed)] if interim else [tail]
        if run.report.final_check(head=head, extra=extra, table=table,
                                  skip_bytes=run.report.skip_bytes, tails=tails):
            raise _ReportRefusal(run.report.report())
    prefix = (f"{line}\n".encode("utf-8") for line in chain(head, extra))
    suffix = (f"{line}\n".encode("utf-8") for line in chain(tail, table))
    try:
        with closing(_skip_blocks(run.skipped_assets)) as skips:
            run.write_artifact(mirror.state_name, chain(prefix, skips, suffix))
    except (OSError, KeyboardInterrupt) as exc:
        image = "промежуточный" if interim or continuation else "финальный"
        status = ("замена выполнена, итог не подтверждён"
                  if getattr(exc, "replacement_installed", False) else "замена не выполнена")
        print(f"web_export: {image} отчёт: {status}")
        raise


def _finish_unknown_response(run, rc):
    print(f"web_export: {run.budget.response_error_status} · {_UNKNOWN_RESPONSE}")
    if run.stop:
        print(f"⏹ Stop: {run.stop}")
    if rc == 130:
        print("web_export: прервано (SIGINT)")
    if run.a.apply and not _VERIFY and _NETWORK_CONTINUATION_REPORT:
        try:
            _report_rows(run)
            _write_journal(run.mirror, run, run.stop, attachments=run.files_total, continuation=True)
        except KeyboardInterrupt:
            print("web_export: промежуточный отчёт не подтверждён")
            if rc != 130:
                if not run.stop:
                    print("⏹ Stop: interrupted")
                print("web_export: прервано (SIGINT)")
            return 130
        except _ReportRefusal as exc:
            # Допуск отчёта (RFC 0020 §4.2): замена ещё не выполнялась, прежний журнал
            # и курсор действительно целы, RC2.
            print(f"web_export: {exc.reason}: прежний журнал и курсор сохранены")
            return 2
        except Stop:
            print("web_export: промежуточный отчёт не подтверждён")
            return 130 if rc == 130 else 2
        except OSError as exc:
            print("web_export: промежуточный отчёт не подтверждён"
                  + (" (ENOSPC)" if _disk_full(exc) else ""))
            return 130 if rc == 130 else 2
    return 130 if rc == 130 else 1


def _report_rows(run):
    run.mirror.rows = []
    for row in run.rows:
        rec = dict(row)
        t = (run.tree or {}).get(rec.get("id") or "")
        rec["rel"] = t.get("rel", "—") if t else "—"
        run.mirror.rows.append(rec)


def _manifest_bytes(manifest):
    return (json.dumps(manifest, ensure_ascii=False, indent=1) + "\n").encode("utf-8")


def _read_shared_manifest(area):
    path = area.check(os.path.join(area.out, ASSET_DIR, "manifest.json"))
    try:
        stream = area.read(path)
    except FileNotFoundError:
        return {"version": 2, "shared": True, "assets": {}}
    except OSError as exc:
        if _disk_full(exc):
            raise
        raise _UnsafePublicationPath(f"FOREIGN: не подтверждён корневой manifest: {path}") from exc
    try:
        with stream:
            data = json.load(stream)
        if (not isinstance(data, dict) or data.get("version") != 2 or data.get("shared") is not True
                or not isinstance(data.get("assets"), dict)
                or any(not _valid_shared_entry(name, entry) for name, entry in data["assets"].items())):
            raise ValueError("неизвестный формат shared")
    except (OSError, ValueError, RecursionError) as exc:
        if isinstance(exc, OSError) and _disk_full(exc):
            raise
        raise _UnsafePublicationPath(f"FOREIGN: не подтверждён корневой manifest: {path}") from exc
    return data


def _valid_shared_entry(name, entry):
    return (name not in ("", ".", "..", "manifest.json") and not any(c in name for c in "/\\")
            and isinstance(entry, dict) and entry.get("stored") == "shared"
            and entry.get("shared") is True and "owner_page" in entry and entry["owner_page"] is None
            and isinstance(entry.get("url"), str) and bool(entry["url"])
            and isinstance(entry.get("sha256"), str) and re.fullmatch(r"[0-9a-f]{64}", entry["sha256"]) is not None
            and type(entry.get("bytes")) is int and entry["bytes"] >= 0)


def _shared_name(stage, root_man, first_name, url, sha, hashes):
    base, ext = os.path.splitext(first_name)
    for name in (first_name, f"{base}-{sha[:8]}{ext}"):
        rel = f"{ASSET_DIR}/{name}"
        dst = stage.target(rel)
        if not os.path.lexists(dst):
            return name, False
        ent = root_man["assets"].get(name, {})
        if ent.get("url") == url and ent.get("sha256") == sha and _asset_identity(stage, rel, sha, hashes):
            return name, True
    return "", False


def _shared_page(stage, folder, manifest, changes):
    rel = f"{folder}/index.md".lstrip("/")
    idx = stage.target(rel)
    text = TreeRun._read_publication(idx)
    head, _ = file_head(idx)
    title = head_scalar(head or "", "title") or ""
    link = os.path.relpath(os.path.join(stage.root, ASSET_DIR),
                           os.path.abspath(os.path.join(stage.root, folder))).replace(os.sep, "/")
    new = text
    for old, name in changes.items():
        new = new.replace(f"]({ASSET_DIR}/{old})", f"]({link}/{name})")
    prefix = f"# {title}\n\n"
    body = body_of(new).removeprefix(prefix).split("\n\n## Вложения", 1)[0]
    digest = content_hash(body, manifest["assets"])
    return rel, re.sub(r"(?m)^content_sha256: .*$", f"content_sha256: {digest}", new, count=1)


def _file_identity(info):
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns


def _hash_open_asset(stream):
    digest = hashlib.sha256()
    for chunk in iter(lambda: stream.read(_CHUNK), b""):
        digest.update(chunk)
    return digest.hexdigest()


def _asset_identity(stage, rel, sha, hashes, *, staged=False, verified_ctime=None):
    """Дедуп чтения по неизменившемуся inode. Каждое имя проверяется отдельно."""
    try:
        path = stage.area.check(rel) if staged else stage.target(rel)
        before = _physical_lstat(path)
        if not stat.S_ISREG(before.st_mode) or not before.st_ino:
            return None
        win = stage.area.win
        # На Windows ctime/change time меняется при создании каждой hardlink, хотя
        # содержимое остаётся тем же. Кэш хэша поэтому опирается на inode+size+mtime,
        # а change time хранится отдельно для проверки перед удалением.
        key = _file_identity(before)
        path_key = key if win else (*key, before.st_ctime_ns)
        with stage.area.read(path, binary=True) as stream:
            fd = stream.fileno()
            if win:
                if not win.fd_matches(fd, key[:2]):
                    return None
                if _file_identity(os.fstat(fd)) != key:
                    return None
                change = win.fd_change_time(fd)
                hash_key = key
            else:
                opened = os.fstat(fd)
                if (*_file_identity(opened), opened.st_ctime_ns) != path_key:
                    return None
                change = opened.st_ctime_ns
                hash_key = (*key, change)
            digest = hashes.get(hash_key)
            if digest is None:
                digest = _hash_open_asset(stream)
            if win:
                if _file_identity(os.fstat(fd)) != key:
                    return None
            else:
                after = os.fstat(fd)
                if (*_file_identity(after), after.st_ctime_ns) != path_key:
                    return None
        current = _physical_lstat(stage.area.check(path))
        if (key == _file_identity(current) if win
                else path_key == (*_file_identity(current), current.st_ctime_ns)):
            hashes[hash_key] = digest
            if digest == sha:
                if verified_ctime is not None:
                    verified_ctime[key] = change
                return key
    except OSError as exc:
        if _disk_full(exc) or exc.errno == errno.EXDEV or isinstance(exc, WinFSError):
            raise
        # Неподтверждённый файл принадлежит владельцу проекта.
    return None


def _shared_candidates(root, all_seeds, page_seeds):
    owners, manifests = {}, {}
    for folder in _page_dirs(root):
        idx = os.path.join(root, folder, "index.md")
        if web_page_blocked(idx):
            continue
        head, _ = file_head(idx)
        if web_page_blocked(idx) or head_scalar(head or "", "status") != "complete":
            continue
        man = load_manifest(root, folder)
        manifests[folder] = man
        for name, ent in man["assets"].items():
            url, sha = ent.get("url"), ent.get("sha256")
            if url and sha and os.path.basename(name) == name and name not in (".", "..", "manifest.json"):
                owners.setdefault((url, sha), []).append((folder, name, ent))
    page_scopes = {folder: {page_seeds[folder]} if folder in page_seeds else all_seeds for folder in manifests}
    return owners, manifests, page_scopes


def _shared_locals(stage, rows, sha, hashes):
    for folder, name, ent in rows:
        if ent.get("shared") or ent.get("stored") == "shared":
            continue
        rel = f"{folder}/{ASSET_DIR}/{name}".lstrip("/")
        identity = _asset_identity(stage, rel, sha, hashes)
        if identity is not None:
            yield folder, name, ent, rel, identity


def _stage_shared_root(stage, run, root_man, shared, already, src, identity, asset_scopes, all_seeds, hashes):
    name, sha = shared["name"], shared["sha256"]
    asset_rel = f"{ASSET_DIR}/{name}"
    if already:
        existing = stage.target(asset_rel)
        asset_scopes |= run.disk.scopes(existing)
        missing = {k for k in asset_scopes if not run.disk.present(existing, k)}
        stage._charge(os.path.getsize(existing), missing)
        return [], {asset_rel: asset_scopes}
    staged = stage.reuse(stage.target(src), "shared-asset-0", asset_scopes)
    if (not _asset_identity(stage, staged, sha, hashes, staged=True)
            or _asset_identity(stage, src, sha, hashes) != identity):
        raise _UnsafePublicationPath("вложение изменилось во время подготовки shared")
    root_man["assets"][name] = dict(shared, name=name)
    root_rel = f"{ASSET_DIR}/manifest.json"
    manifest = stage.write("shared-manifest", _manifest_bytes(root_man), all_seeds)
    return [(asset_rel, staged), (root_rel, manifest)], {asset_rel: asset_scopes, root_rel: all_seeds}


def _publish_shared_page(stage, folder, manifest, old, name, scope, root_writes=(), root_scopes=None):
    rel, complete = _shared_page(stage, folder, manifest, {old: name})
    incomplete = re.sub(r"(?m)^status: complete$", "status: incomplete", complete, count=1)
    if incomplete == complete:
        raise OSError("не подтверждена шапка complete для shared")
    man_rel = f"{folder}/{ASSET_DIR}/manifest.json".lstrip("/")
    partial = stage.write("shared-incomplete", incomplete.encode(), scope)
    man = stage.write("shared-page-manifest", _manifest_bytes(manifest), scope)
    final = stage.write("shared-complete", complete.encode(), scope)
    stage.publish([(rel, partial), *root_writes, (man_rel, man), (rel, final)], {rel: partial},
                  {**(root_scopes or {}), rel: scope, man_rel: scope})


def _remove_shared_locals(stage, committed, sha, hashes):
    # Сначала проверяем каждое имя. Не хэшируем повторно inode после удаления другой
    # проверенной ссылки: unlink меняет ctime у всех hardlink, а не содержимое.
    ready, verified_ctime = set(), {}
    if not stage.area.win:
        for rel, identity, _ in committed:
            if _asset_identity(stage, rel, sha, hashes, verified_ctime=verified_ctime) == identity:
                ready.add(rel)
    for rel, identity, scope in committed:
        try:
            path = stage.target(rel)
            if stage.area.win and _asset_identity(stage, rel, sha, hashes, verified_ctime=verified_ctime) == identity:
                ready.add(rel)
            if rel in ready:
                try:
                    stage.area.unlink(path, expected=identity, verified_ctime=verified_ctime)
                except FileNotFoundError:
                    pass
            stage.usage.record(path, scope)
        except _MovedPublicationDirectory:
            raise
        except _UnsafePublicationPath:
            continue  # Подменённый родитель не трогаем и не вычитаем из бюджета.


def _share_group(run, root_man, rows, url, sha, page_scopes, manifests, all_seeds):
    asset_scopes = set().union(*(page_scopes[d] for d, _, _ in rows))
    hashes, committed = {}, []
    with run.stage(all_seeds | asset_scopes) as stage:
        local = list(_shared_locals(stage, rows, sha, hashes))
        if not local:
            return False
        _, first_name, first_ent, src, identity = local[0]
        name, already = _shared_name(stage, root_man, first_name, url, sha, hashes)
        valid = [row for row in local if row[1] == name or name not in manifests[row[0]]["assets"]]
        if not name or not valid:
            return False
        shared = dict(first_ent, stored="shared", owner_page=None, shared=True, name=name)
        moves, scopes = _stage_shared_root(stage, run, root_man, shared, already, src, identity,
                                          asset_scopes, all_seeds, hashes)
        _commit_shared_ref(stage, valid[0], shared, page_scopes, manifests, moves, scopes, committed)
        for rel, scope in scopes.items():
            run.disk.record(stage.target(rel), scope)
    for row in valid[1:]:
        with run.stage(page_scopes[row[0]]) as stage:
            _commit_shared_ref(stage, row, shared, page_scopes, manifests, (), {}, committed)
    _remove_shared_locals(stage, committed, sha, hashes)
    return True


def _commit_shared_ref(stage, row, shared, page_scopes, manifests, moves, scopes, committed):
    folder, old, _, rel, identity = row
    name = shared["name"]
    manifest = manifests[folder]
    manifest["assets"].pop(old)
    manifest["assets"][name] = dict(shared)
    scope = page_scopes[folder]
    _publish_shared_page(stage, folder, manifest, old, name, scope, moves, scopes)
    committed.append((rel, identity, scope))


def share_assets(root, run):
    """Одна группа и одно тело страницы в подготовке. Первая ссылка коммитится с целью."""
    all_seeds = run.disk_limits.keys() - {None}
    owners, manifests, page_scopes = _shared_candidates(root, all_seeds, run.page_seeds)
    root_man = _read_shared_manifest(run.area)
    return sum(_share_group(run, root_man, rows, url, sha, page_scopes, manifests, all_seeds)
               for (url, sha), rows in sorted(owners.items()) if len({d for d, _, _ in rows}) >= 2)


def _prune_file_snapshot(area, path, fd):
    if not area.win:
        return _file_identity(os.fstat(fd))
    identity = _file_identity(_physical_lstat(path))
    if not area.win.fd_matches(fd, identity[:2]):
        raise _UnsafePublicationPath(f"файл изменился при классификации prune: {path}")
    return identity


def _prune_identity(area, path):
    if not path.endswith('.md'):
        return None
    with area.read(path, errors='ignore') as stream:
        fd = stream.fileno()
        before = _prune_file_snapshot(area, path, fd)
        if not is_promoted_document(path, stream=stream):
            return None
        if not before[1] or before != _prune_file_snapshot(area, path, fd):
            raise _UnsafePublicationPath(f"файл изменился при классификации prune: {path}")
        return before


def _conversion_artifact(man: dict, name: str) -> bool:
    """Файл в `_files` — расшифровка вложения из этой папки, а не чужой файл.

    Конвертация кладёт текст рядом с оригиналом (`<оригинал>.md`), но в манифесте
    стоит только оригинал: без этого правила расшифровка каждого PDF попадала в
    неучтённые, и `--prune` отказывал на любом обычном дереве (QA-03).
    """
    if not name.endswith(".md"):
        return False
    stem = name[:-3]
    return any(other == stem or other.startswith(stem + ".")
               for other in (man.get("assets") or {}))


def _prune_site(mirror, run, apply: bool) -> int:
    known = {"update_log.md"}
    unaccounted = []
    for pid, rec in (run.tree or {}).items():
        d = rec.get("dir", "")
        known.add(f"{d}/index.md")
        known.add(f"{d}/{ASSET_DIR}/manifest.json")
        man = load_manifest(mirror.out, d)
        for name in man.get("assets", {}):
            known.add(f"{d}/{ASSET_DIR}/{name}")
        files_dir = os.path.join(mirror.out, d, ASSET_DIR)
        if os.path.isdir(files_dir):
            for f in os.listdir(files_dir):
                if f == "manifest.json":
                    continue
                if f not in man.get("assets", {}) and not _conversion_artifact(man, f):
                    unaccounted.append(f"{d}/{ASSET_DIR}/{f}")
    for name in os.listdir(mirror.out) if os.path.isdir(mirror.out) else []:
        if name.endswith(".md"):
            known.add(name)
    extra = mirror.extra_files(known)
    foreign, identities = [], {}
    for rel in extra:
        if rel in unaccounted:
            continue
        if apply:
            path = _publication_path(mirror.out, rel)
            identity = _prune_identity(run.area, path)
            if identity is not None:
                identities[path] = identity
                continue
        elif is_promoted_document(os.path.join(mirror.out, rel)):
            continue
        foreign.append(rel)
    if foreign or unaccounted:
        print("\n⚠️  FOREIGN/неучтённые файлы — --prune их не трогает:")
        for rel in sorted(foreign + unaccounted)[:50]:
            print(f"   {rel}")
        return 1
    if not extra:
        return 0
    cited = mirror.cited_index()
    ok = ("complete", "new", "updated", "unchanged")
    # Строки журнала носят пустой `rel` — путь берётся из дерева зеркала по id.
    touched = {(run.tree or {}).get(r.get("id") or "", {}).get("rel", "")
               for r in run.rows if r.get("status") in ok} - {""}
    live = sorted(touched)
    # Stale — страница зеркала, которую этот прогон не обновил (404/410, снятая с
    # ссылки, сменившийся slug). `keep_set` сохраняет ровно те из них, на которые
    # ссылается карточка; без списка защита не работала вовсе (QA-03).
    stale = [rec.get("rel", "") for rec in (run.tree or {}).values()
             if rec.get("rel") and rec.get("rel") not in touched]
    keep = mirror.keep_set(live=live, stale=stale, cited=cited)
    if not apply:
        print(f"\n(dry-run) будет удалено файлов: {len(extra)}")
        return 0

    def unlink_classified(path):
        deleted = run.area.prune_file(path, identities[path]) if path in identities else False
        if deleted is False:
            raise _UnsafePublicationPath(f"изменился классифицированный файл prune: {path}")
        return deleted

    gone = mirror.prune(extra, keep, unlink=unlink_classified)
    print(f"\nУдалено файлов снятых ссылок: {gone} (карточками занято: {len(cited)})")
    return 0


def _run_impl(a) -> int:
    del PATH_LOST[:]
    cfg = config_text()
    opt = web_config(cfg)
    if getattr(a, "allow_proxy", False):
        opt["allow_proxy"] = True
    bad = _validate_opt(opt)
    if bad:
        print(f"web_export: {bad} — исправьте блок web: в aurora.config.yml")
        return 2
    if not opt["pages"]:
        print("web_export: веб-страниц в конфиге нет — выгружать нечего "
              "(добавить: «Настройки проекта» → «Веб-страницы»; образец блока — --help)")
        return 0
    if not opt["allow_proxy"] and urllib.request.getproxies():
        print("web_export: proxy-refused — в окружении есть прокси, а `allow_proxy` не включён; "
              "разрешить: `allow_proxy: true` (или --allow-proxy)")
        return 2
    area = None
    try:
        if a.apply:
            area = _PublicationArea(a.out)
            if not _VERIFY:
                for path in (LOCK_FILE, QUERY_KEY, PAGE_CACHE, SEEDS_CACHE,
                             os.path.join(STATE_DIR, "trusted-hosts.json"),
                             os.path.join(STATE_DIR, "web_cursor.json")):
                    area.preflight(os.path.abspath(path))
            a.out = area.out
    except (OSError, ValueError) as exc:
        if isinstance(exc, OSError) and path_overflow(exc):
            raise
        print(f"web_export: staging и цель не поддерживают атомарную замену: {exc}")
        return 2
    global ALLOW_PRIVATE
    ALLOW_PRIVATE = list(opt["allow_private"])
    old_proxies = getattr(_common, "EGRESS_PROXIES", None)
    if not opt["allow_proxy"]:
        _common.EGRESS_PROXIES = {}
    lock = Lock()
    if area:
        lock.area = area
    primary_rc = 0
    disk_rows = []
    if a.apply:
        # Первичный допуск по месту (RFC 0020 §4.3): до владения, сети, стадии и записи;
        # прежние байты и курсор неизменны, состояние не пишется. Порядок busy/recovery из
        # 0019 не тронут: под владением ниже только повторная сверка физической привязки.
        # `--verify` проверяет temp обеих копий отдельно от штатной цели, до `TemporaryDirectory`.
        if _VERIFY:
            refused, disk_rows = verify_disk_admission(opt, a.out)
        else:
            disk_rows = disk_admission([a.out, STATE_DIR, CACHE_DIR, os.path.dirname(LOCK_FILE)])
            refused = disk_admission_report(disk_rows)
        if refused:
            print(f"web_export: {refused}")
            return 2
    try:
        if a.apply and not _VERIFY and not lock.acquire():
            print(f"web_export: lock — другой прогон держит {LOCK_FILE}")
            primary_rc = 2
            return primary_rc
        report = None
        if a.apply and not _VERIFY:
            # Under the lock, but before inventory, network or ordinary writes.
            mirror = _BoundedReportMirror(a.out, area)
            mirror.compact = bool(getattr(a, "compact_report", False))
            report = ReportBudget(mirror, compact=mirror.compact)
            if report.load_previous():
                print(f"web_export: {report.report()}")
                primary_rc = 2
                return primary_rc
        else:
            mirror = SiteMirror(a.out)
        if area:
            area.admit()
            _read_shared_manifest(area)
        else:
            blocked = web_recovery_path(a.out)
            if blocked:
                raise _UnsafePublicationPath(f"{WEB_RECOVERY_REQUIRED}: {blocked}")
        if a.apply and disk_rows:
            # Повторная физическая проверка под владением: изменившаяся цель допуск не
            # наследует, мутация запрещена; освобождаются только ресурсы координации (finally).
            diverged = disk_admission_recheck(disk_rows)
            if diverged:
                print(f"web_export: {diverged}: цель изменилась после допуска")
                primary_rc = 2
                return primary_rc
        key = load_query_key(create=bool(a.apply and not _VERIFY), area=area if not _VERIFY else None)
        seeds = load_seeds()
        env = read_env()
        token = env.get("WEB_PERSONAL_TOKEN", "") or env.get("WEB_PAT", "")
        hosts = token_hosts(env)
        learn = bool(token and not hosts and not trusted_hosts("WEB"))
        if token and not hosts:
            hosts = trusted_hosts("WEB")
        if _VERIFY:
            # До TreeRun: `Budget` копирует `opt["run"]` в конструкторе, и правка
            # после него до счётчиков не доходила.
            _verify_limits(opt)
        run = TreeRun(a, opt, mirror, key, seeds, token, env, hosts, learn, area=area)
        if report is not None:
            run.report = report
            run.stop = report.initial_stop
        if area and not area.win:
            run.admit_prune()
        rc = run.run()
        if run.budget.unknown_response:
            primary_rc = _finish_unknown_response(run, rc)
            return primary_rc
        if rc == 130:
            primary_rc = 130
            if run.budget.network_interrupted:
                print(f"⏹ Stop: {run.stop}")
            if a.apply and not _VERIFY and not run.publication_failed:
                try:
                    saved = save_cursor((load_cursor() + run.attempted) % len(opt["pages"]),
                                        interrupted=True, area=area)
                except (OSError, KeyboardInterrupt):
                    saved = False
                if not saved:
                    print("web_export: не удалось сохранить курсор прерванного прогона")
            print("web_export: прервано (SIGINT)")
            return 130
        if rc == 2 or run.publication_failed:
            primary_rc = 2
            return primary_rc
        postprocess = a.apply and not _VERIFY and rc == 0 and not run.stop
        if not _VERIFY and run.learn and run.tried:
            write = (lambda path: _local_state_write(path, area=area)) if area and area.win else None
            stored = remember_hosts("WEB", run.answered, write=write) if run.answered else None
            print(bind_report(run.tried, run.answered, stored,
                              trusted_hosts("WEB") if stored is False else ()))
        _report_rows(run)
        if postprocess:
            try:
                shared = share_assets(mirror.out, run)
                if shared:
                    print(f"\nОбщих вложений в корневом _files: {shared}")
                converted = convert_documents(mirror.out, True,
                                              opt["run"].get("max_convert_files", 500),
                                              opt["run"].get("max_convert_minutes", 30),
                                              store=run.write_artifact)
                if converted:
                    print(f"\nДокументов переведено в текст: {converted}")
                lifted = promote_documents(mirror.out, True, store=run.write_artifact)
                if lifted:
                    print(f"\nРасшифровок документов поднято в источники: {lifted}")
            except _DiskLimit as exc:
                run.stop = run.stop or exc.reason
                print(f"\n⏹ Stop: {exc.reason}")
        if PATH_LOST:
            print("\n" + loss_summary(PATH_LOST, "файлов зеркала"))
        if a.apply and not _VERIFY:
            merged = dict(run.old_cache.get("pages") or {})
            merged.update(run.cache.get("pages") or {})
            run.cache["pages"] = merged
            run.cache["seeds"] = dict(seeds)
            if "robots" in run.old_cache:
                run.cache["robots"] = run.old_cache["robots"]
            next_seed = run.next_seed if not run.seed_cycle_complete else ""
            # ADR-073 п. 3: при `report-budget` продолжение не подтверждается, `Next`
            # не ставится — остаётся метка неподтверждённого продолжения. Финальная
            # замена не делается вовсе: промежуточный образ и есть итог такого прогона.
            # Курсор при этом фиксируется: обычный повтор читает курсор, а не отчёт.
            final_report = run.stop != "report-budget"
            cursor_idx = 0 if run.seed_cycle_complete else ((load_cursor() + run.attempted)
                                                           % max(1, len(opt["pages"])))
            # ADR-070 п. 11 и ADR-073 п. 3: успех даёт ровно две атомарные замены
            # отчёта. Первая — полный промежуточный образ, где вместо `**Next:**`
            # стоит метка неподтверждённого продолжения: она ничего не обещает, пока
            # курсор не подтверждён. Между заменами фиксируются кэш, seeds и курсор;
            # финальный образ прежнего формата ставится только после подтверждения
            # курсора и содержит `Next` ровно этим подтверждённым числом. Отказ первой
            # замены не двигает ни кэш, ни курсор; отказ кэша или подтверждения курсора
            # не вызывает финальной замены; отказ финального образа не откатывает
            # подтверждённый курсор. Каждый из этих сбоев — RC2, а не молчаливый RC0.
            try:
                _write_journal(mirror, run, run.stop, next_seed if final_report else "",
                               run.files_total, interim=True)
                # Замена выполнена: финальный образ не обязан перечитывать то, что
                # записано этим же прогоном (см. `_BoundedReportMirror.state_merge`).
                mirror.image_installed = True
            except _DiskLimit as exc:
                if not run.stop:
                    run.stop = exc.reason
                    print(f"\n⏹ Stop: {run.stop}")
                print("web_export: прежний журнал сохранён: промежуточная версия не "
                      "помещается в бюджет, кэш и курсор не продвинуты")
                primary_rc = 2
                return primary_rc
            except _ReportRefusal as exc:
                # Отказ допуска до мутации: прежний образ, кэш и курсор неизменны, RC2.
                print(f"web_export: {exc.reason}: прежний журнал и курсор сохранены")
                primary_rc = 2
                return primary_rc
            state_error = ""
            try:
                save_cache(run.cache, area=area)
                save_seeds(seeds, area=area)
            except _DiskLimit as exc:
                state_error = exc.reason
            except OSError as exc:
                state_error = "disk-budget" if _disk_full(exc) else "state-write-failed"
            if state_error:
                if not run.stop:
                    run.stop = state_error
                    print(f"\n⏹ Stop: {run.stop}")
                print("web_export: отказ итогового кэша: курсор не записан, "
                      "промежуточный образ остаётся без `Next`")
                primary_rc = 2
                return primary_rc
            try:
                cursor_saved = save_cursor(cursor_idx, area=area)
            except OSError:
                cursor_saved = False   # подтверждение ниже решает по факту чтения
            # ADR-070 п. 11: для `Next` нужны обе записи: успех самой записи и строгое
            # подтверждение перечитанным целым числом. Провал записи (`False` либо
            # `OSError`) не подтверждён никогда, даже когда старый индекс файла
            # совпадает с ожидаемым: молчаливый провал записи не двигает курсор, и
            # NEXT, обещанный таким «подтверждением», вёл бы продолжение не туда.
            # ADR-073 п. 3: первая причина Stop сохраняется, новая его не подменяет.
            cursor_ok = cursor_saved and _cursor_confirmed(cursor_idx)
            if not cursor_ok:
                if not run.stop:
                    run.stop = "cursor-unconfirmed"
                    print(f"\n⏹ Stop: {run.stop}")
                print("web_export: курсор не подтверждён: продолжение не подтверждено, "
                      "финальный образ не записан")
                primary_rc = 2
                return primary_rc
            if run.stop and next_seed:
                # То же сообщение, что и раньше, но после фактического подтверждения:
                # позиция повтора названа числом, которое перечитано из состояния.
                print("web_export: курсор сохранён")
            if final_report:
                try:
                    _write_journal(mirror, run, run.stop, next_seed, run.files_total)
                except _DiskLimit as exc:
                    if not run.stop:
                        run.stop = exc.reason
                        print(f"\n⏹ Stop: {run.stop}")
                    print("web_export: промежуточный образ сохранён: финальная версия "
                          "не помещается в бюджет, подтверждённый курсор не откатывается")
                    primary_rc = 2
                    return primary_rc
                except _ReportRefusal as exc:
                    print(f"web_export: {exc.reason}: промежуточный образ сохранён, "
                          "финальный не записан, подтверждённый курсор не откатывается")
                    primary_rc = 2
                    return primary_rc
        if a.prune and not _VERIFY:
            # A recovery run never reclassifies the just-restored entry for deletion.
            if area and area.prune_recovered:
                print("\n--prune не выполняется в прогоне восстановления карантина")
            elif PATH_LOST:
                print(f"\nНе убираю: страниц не записано из-за длины пути ({len(PATH_LOST)})")
            elif not run.seed_cycle_complete and run.stop:
                print("\n--prune не выполняется: цикл seed не завершён (Stop)")
            else:
                prc = _prune_site(mirror, run, a.apply)
                if prc:
                    rc = max(rc, prc)
        pages_ok = sum(1 for r in run.rows
                       if str(r.get("status", "")).split(" · ")[0]
                       in ("complete", "new", "updated", "unchanged"))
        print(f"\n{'✅' if a.apply else '(dry-run)'} страниц: {run.rows and pages_ok} · "
              f"вложений: {run.files_total} · ошибок: {run.failed} · зеркало: {mirror.out}")
        if not a.apply:
            print("Записать: `--apply`")
        _RUN_STATS["pages"] = run.rows and len(run.rows)
        _RUN_STATS["attachments"] = run.files_total
        return 0 if rc == 0 or run.stop else rc
    except KeyboardInterrupt:
        print("web_export: прервано (SIGINT)")
        primary_rc = 130
        return primary_rc
    except (OSError, _AssetStageIO) as exc:
        interrupted = False
        if isinstance(exc, _AssetStageIO):
            interrupted = run.budget.cancelled
            reason = run.budget.first_stop or run.budget.stop or ("interrupted" if interrupted else "")
            if reason:
                print(f"⏹ Stop: {reason}")
            exc = exc.error
        if _disk_full(exc):
            print("web_export: ENOSPC — недостаточно места на диске")
        elif exc.errno == errno.EXDEV or isinstance(exc, (_UnsafePublicationPath, WinFSError)):
            print(f"web_export: staging и цель не поддерживают атомарную замену: {exc}")
        else:
            print(f"web_export: публикация не завершена: {exc}")
        if interrupted:
            print("web_export: прервано (SIGINT)")
        primary_rc = 130 if interrupted else 2
        return primary_rc
    finally:
        active_error = sys.exc_info()[0] is not None
        try:
            try:
                if area:
                    area.close()
            finally:
                if not opt["allow_proxy"]:
                    _common.EGRESS_PROXIES = old_proxies
                lock.release()
        except (OSError, KeyboardInterrupt) as exc:
            print(f"web_export: очистка прогона не завершена: {exc}")
            if not primary_rc and not active_error:
                return 130 if isinstance(exc, KeyboardInterrupt) else 2

def _legacy_head(path):
    head, state = file_head(path)
    head = head or ""
    return {
        "title": head_scalar(head, "title") or "",
        "url": (head_scalar(head, "url") or "").split(" ")[0],
        "trusted": head_trust(head) is True,
        "feed": head_scalar(head, "feed") == "true",
        "seed": (head_scalar(head, "seed") or "").split(" ")[0],
    }, state


def _plain_inside(out: str, rel: str) -> str:
    """Обычный файл внутри зеркала: путь не выходит за него и не является ссылкой.

    `real_inside` разрешает ссылки целиком, поэтому для чтения чужого дерева его мало:
    старая страница или вложение-симлинк читаются по ссылке наружу, а содержимое затем
    попадает в git. Здесь путь обязан совпасть с собой после `realpath` и быть regular.
    """
    out = _canonical_publication_root(out)
    full = real_inside(out, rel)
    literal = os.path.abspath(os.path.join(out, rel))
    if not full or os.path.normcase(full) != os.path.normcase(literal):
        return ""
    try:
        info = os.lstat(full)
    except OSError:
        return ""
    return full if stat.S_ISREG(info.st_mode) else ""


def _real_under(root: str, rel: str) -> str:
    """Путь внутри `root`, где ни один компонент не является ссылкой.

    `real_inside` разрешает ссылки и проверяет только итог: ссылка на файл ВНУТРИ зеркала
    проходит и подменяет цель записи. Для записи `realpath` обязан совпасть с путём от
    `realpath(root)`. Корень-ссылка разрешается (на macOS `/var` -> `/private/var`).
    """
    full = real_inside(root, rel)
    if not full:
        return ""
    expected = os.path.normpath(os.path.join(
        os.path.realpath(root), (rel or "").lstrip("/\\")))
    return full if os.path.normcase(full) == os.path.normcase(expected) else ""


def _state_full(path: str) -> str:
    root = os.getcwd()
    return _real_under(root, os.path.relpath(os.path.abspath(path), os.path.abspath(root)))


def _ensure_state_dir() -> None:
    if not _state_full(STATE_DIR):
        raise OSError(f"unsafe-path: {STATE_DIR}")
    os.makedirs(STATE_DIR, mode=0o700, exist_ok=True)
    if not _state_full(STATE_DIR):
        raise OSError(f"unsafe-path: {STATE_DIR}")


def _migration_guard(out: str) -> bool:
    """Состояние переноса и `.pre-tree` не пишутся по ссылке (SEC-04, N1)."""
    for path in (STATE_DIR, MIGRATION_JOURNAL, MIGRATION_MAP, MIGRATION_TMP,
                 MIGRATION_PLAN, MIGRATION_ROLLBACK_TMP):
        if not _state_full(path):
            print(f"web_export: unsafe-path: {path} — ссылка вне проекта")
            return False
    pre = _real_under(out, PRE_TREE)
    if not pre:
        print(f"web_export: unsafe-path: {PRE_TREE} — ссылка вне зеркала")
        return False
    if os.path.lexists(pre) and not stat.S_ISDIR(os.lstat(pre).st_mode):
        print(f"web_export: unsafe-path: {PRE_TREE} — не каталог")
        return False
    return True


def _migration_claims_page(out: str, page_rel: str, pid: str, index=None) -> bool:
    """Целевая страница — прежний результат этого же переноса (продолжение после падения).

    Совпадение slug само по себе ничего не доказывает: в дереве могла уже лежать чужая
    страница. Своя — только та, чья шапка несёт id плана и для которой в карте есть
    запись `begin`/`apply` (N2).
    """
    page = _plain_inside(out, page_rel)
    if not page:
        return False
    head, _state = file_head(page)
    if head_scalar(head or "", "id") != pid:
        return False
    return bool(_migration_record(page_rel, pid, index))


def _migration_record(page_rel: str, pid: str, index=None) -> dict:
    """Последняя запись `begin`/`apply` этой миграции для целевой страницы."""
    if index is not None:
        row = index.get((page_rel, pid), {})
        return row if isinstance(row, dict) else {}
    return _migration_index().get((page_rel, pid), {})


def _migration_index() -> dict:
    """Однопроходный индекс `(to, id)` → последняя `begin`/`apply` запись карты.

    Восстановление после падения не должно перечитывать всю карту на каждую
    страницу: иначе 1000 ожидающих страниц дают O(страниц × карта).
    """
    full = _state_full(MIGRATION_MAP)
    if not full:
        return {}
    index = {}
    try:
        with gzip.open(full, "rt", encoding="utf-8") as f:
            for line in f:
                if not line.strip():
                    continue
                item = json.loads(line)
                if (isinstance(item, dict)
                        and item.get("step") in ("begin", "apply")):
                    index[(item.get("to"), item.get("id"))] = item
    except (OSError, ValueError):
        return {}
    return index


def _clear_own_partials(out: str, page_rel: str, pid: str, asset_names=(),
                        index=None) -> bool:
    """Убрать `.part` незавершённой копии, если карта подтверждает владение страницей.

    Без записи `begin`/`apply` тот же `.part` может быть чужим: его не трогают, и
    вызывающий код сообщает FOREIGN. После очистки пустые каталоги страницы и
    вложений удаляются, чтобы повторный перенос не принял их за занятый путь.
    """
    rec = _migration_record(page_rel, pid, index)
    if not rec:
        return False
    page = _real_under(out, page_rel)
    if not page:
        raise OSError(f"unsafe-path: {page_rel} — ссылка вне зеркала")
    if os.path.lexists(page):
        page_plain = _plain_inside(out, page_rel)
        if not page_plain:
            raise OSError(f"unsafe-path: {page_rel} — не обычный файл")
        head, _state = file_head(page_plain)
        if head_scalar(head or "", "id") != pid:
            return False
    rels = [page_rel + ".part"]
    backup_rel = rec.get("backup")
    if isinstance(backup_rel, str) and backup_rel:
        rels.append(backup_rel + ".part")
    assets = rec.get("assets")
    page_dir_rel = os.path.dirname(page_rel)
    names = [name for name in asset_names if isinstance(name, str) and name]
    if isinstance(assets, dict):
        names.extend(assets)
    rels.extend(f"{page_dir_rel}/{ASSET_DIR}/{name}.part"
                for name in set(names))
    for rel in rels:
        if not os.path.lexists(os.path.join(out, rel.lstrip("/\\"))):
            continue
        full = _real_under(out, rel)
        if not full:
            raise OSError(f"unsafe-path: {rel} — ссылка вне зеркала")
        _remove_own_partial(full)
    if os.path.lexists(page):
        return True
    page_dir = os.path.dirname(page)
    for directory in (os.path.join(page_dir, ASSET_DIR), page_dir):
        try:
            os.rmdir(directory)
        except OSError:
            pass
    return True


def _has_named_partial(out: str, page_rel: str, backup_rel: str = "",
                       asset_names=()) -> bool:
    """Есть ли `.part` по точным именам плана: по одному `lstat`, без `realpath`."""
    rels = [page_rel + ".part"]
    if backup_rel:
        rels.append(backup_rel + ".part")
    page_dir_rel = os.path.dirname(page_rel)
    for name in asset_names:
        if isinstance(name, str) and name:
            rels.append(f"{page_dir_rel}/{ASSET_DIR}/{name}.part")
    for rel in rels:
        if os.path.lexists(os.path.join(out, rel.lstrip("/\\"))):
            return True
    return False


def _remove_own_partial(path: str) -> None:
    """Убрать `.part`, принадлежащий этой миграции; ссылку или каталог не трогать."""
    try:
        info = os.lstat(path)
    except FileNotFoundError:
        return
    if not stat.S_ISREG(info.st_mode):
        raise OSError(f"unsafe-path: {os.path.basename(path)} — не обычный файл")
    os.remove(path)


def _open_private_tmp(path: str):
    """Временный файл рядом с целью: не следовать ссылке и не затирать чужой `.part`."""
    _remove_own_partial(path)
    flags = (os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_BINARY", 0)
             | getattr(os, "O_NOFOLLOW", 0))
    return os.fdopen(os.open(path, flags, 0o600), "wb")


def _read_plain(out: str, rel: str, binary: bool = False):
    """Прочитать файл внутри зеркала, отказав на ссылке (`O_NOFOLLOW`)."""
    full = _plain_inside(out, rel)
    if not full:
        return None
    try:
        fd = os.open(full, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
    except OSError:
        return None
    try:
        mode = "rb" if binary else "r"
        kwargs = {} if binary else {"encoding": "utf-8", "errors": "replace"}
        with os.fdopen(fd, mode, **kwargs) as f:
            return f.read()
    except OSError:
        return None


def _migration_asset_names(out: str, body: str) -> tuple:
    """Имена вложений из старого тела: только `basename`, обычный файл внутри зеркала.

    Имя приходит регуляркой из враждебного тела: `../../secret.txt` читалось за
    пределами `Sources/Web`, а запись возвращала файл внутрь зеркала. Манифест при этом
    получал имя с `..`. Возвращает (имена, отказ) — отказ прерывает весь перенос.
    """
    names = []
    for name in re.findall(rf"\({re.escape(ASSET_DIR)}/([^)]+)\)", body):
        if name != os.path.basename(name) or name in ("", ".", ".."):
            return names, f"unsafe-path: {ASSET_DIR}/{name}"
        if not _plain_inside(out, f"{ASSET_DIR}/{name}"):
            return names, f"unsafe-path: {ASSET_DIR}/{name}"
        names.append(name)
    return names, ""


class _MigrationPlanRefused(Exception):
    """План не построен: сообщение готово для вывода, зеркало ещё не тронуто."""


def _remove_migration_plan() -> None:
    full = _state_full(MIGRATION_PLAN)
    try:
        os.remove(full or MIGRATION_PLAN)
    except OSError:
        pass


def _migration_plan(out, key):
    """План переноса потоком в `MIGRATION_PLAN`: (путь, число) или (None, причина).

    Строка пишется после проверки страницы, поэтому отказ на любой странице
    останавливает перенос до первой записи в зеркало. Слаг назначается в том же
    проходе: файлы идут отсортированными, повторный план даёт те же имена.
    """
    files = old_flat_layout(out)
    if os.path.islink(os.path.join(out, ASSET_DIR)):
        return None, f"unsafe-path: {ASSET_DIR}"
    plan_path = _state_full(MIGRATION_PLAN)
    if not plan_path:
        return None, f"unsafe-path: {MIGRATION_PLAN}"
    taken = set()
    count = 0
    try:
        with _open_private_tmp(plan_path) as raw, \
                io.TextIOWrapper(raw, encoding="utf-8") as f:
            for name in files:
                full = _plain_inside(out, name)
                if not full:
                    raise _MigrationPlanRefused(f"unsafe-path: {name}")
                meta, state = _legacy_head(full)
                url = meta["url"]
                red = redact_url(url)
                if not red:
                    continue
                qh = query_sha256(url, key) if url_query(url) else ""
                if url_query(url) and not key:
                    raise _MigrationPlanRefused("seed-secret-missing")
                scan = _legacy_body_scan(full)
                if scan is None:
                    raise _MigrationPlanRefused(f"unsafe-path: {name}")
                assets, err = _migration_asset_names(
                    out, "\n".join(f"({ASSET_DIR}/{n})" for n in scan[2]))
                if err:
                    raise _MigrationPlanRefused(err)
                pid = legacy_id(url, key)
                # SEC-10: доверие пересчитывается по границе seed, а не переносится из старой
                # шапки. Прежний `domain: any` мог доверить чужой домен; после переноса такая
                # страница осталась бы доверенной навсегда — до неё обход мог не дойти никогда.
                seed_full = redact_url(meta["seed"] or url)
                policy = _domain_policy(seed_full, "registrable")
                sp = urllib.parse.urlsplit(url)
                trusted = bool(meta["trusted"]) and policy.trusts(sp.hostname or "", url_port(url))
                feed = bool(meta["feed"]) and trusted
                st = os.stat(full)
                row = {"from": name, "url": red, "id": pid,
                       "title": redact_markdown(meta["title"]), "trusted": trusted,
                       "feed": feed, "seed": seed_full, "q": qh,
                       "state": state, "assets": assets,
                       "body_start": scan[0], "body_end": scan[1],
                       "size": st.st_size, "mtime_ns": st.st_mtime_ns,
                       "slug": unique_slug(slug_from_url(url), pid, taken)}
                f.write(json.dumps(row, ensure_ascii=False) + "\n")
                count += 1
        return plan_path, count
    except _MigrationPlanRefused as exc:
        _remove_migration_plan()
        return None, str(exc)
    except OSError as exc:
        _remove_migration_plan()
        return None, str(exc)
    except BaseException:
        _remove_migration_plan()
        raise


def _write_migration_map(records):
    _ensure_state_dir()
    tmp = _state_full(MIGRATION_TMP)
    dst = _state_full(MIGRATION_MAP)
    if not tmp or not dst:
        raise OSError(f"unsafe-path: {MIGRATION_MAP}")
    with _open_private_tmp(tmp) as raw, gzip.GzipFile(fileobj=raw, mode="wb") as f:
        for r in records:
            f.write((json.dumps(r, ensure_ascii=False) + "\n").encode("utf-8"))
        f.flush()
        os.fsync(raw.fileno())
    os.replace(tmp, dst)


_MIGRATION_PENDING = {"journal": 0, "map": 0}
_MIGRATION_BUFFER = {"journal": [], "map": []}


def _reset_migration_logs() -> None:
    _MIGRATION_PENDING["journal"] = 0
    _MIGRATION_PENDING["map"] = 0
    _MIGRATION_BUFFER["journal"].clear()
    _MIGRATION_BUFFER["map"].clear()


def _fsync_migration(path) -> None:
    """Столкнуть уже закрытый файл журнала/карты на диск."""
    with open(path, "ab") as f:
        f.flush()
        os.fsync(f.fileno())


def _write_migration_records(path: str, records: list, kind: str) -> None:
    """Записать пакет записей журнала или карты одним открытием файла."""
    if not records:
        return
    _ensure_state_dir()
    full = _state_full(path)
    if not full:
        raise OSError(f"unsafe-path: {path}")
    flags = (os.O_WRONLY | os.O_APPEND | os.O_CREAT | getattr(os, "O_BINARY", 0)
             | getattr(os, "O_NOFOLLOW", 0))
    if kind == "map":
        with os.fdopen(os.open(full, flags, 0o600), "ab") as raw:
            f = gzip.GzipFile(fileobj=raw, mode="wb")
            for record in records:
                f.write((json.dumps(record, ensure_ascii=False) + "\n").encode("utf-8"))
            f.close()
            raw.flush()
        return
    with os.fdopen(os.open(full, flags, 0o600), "a", encoding="utf-8") as f:
        for record in records:
            f.write(json.dumps(record, ensure_ascii=False) + "\n")
        f.flush()


def _sync_migration_logs() -> None:
    """Чекпоинт §3.11: записать пакет и столкнуть его на диск до удаления исходников."""
    for kind, path in (("journal", MIGRATION_JOURNAL), ("map", MIGRATION_MAP)):
        records = _MIGRATION_BUFFER[kind]
        if records:
            _write_migration_records(path, records, kind)
            records.clear()
        if _MIGRATION_PENDING[kind]:
            _fsync_migration(path)
            _MIGRATION_PENDING[kind] = 0


def _note_migration_log(kind: str) -> None:
    _MIGRATION_PENDING[kind] += 1
    if _MIGRATION_PENDING[kind] >= MIGRATION_CHECKPOINT:
        _sync_migration_logs()


def _append_migration_map(record) -> None:
    """Дописать запись переноса в карту; `begin` — сразу, `apply` — пакетом.

    `begin` должен попасть в файл до первой записи в дерево (B-2.2). `apply` можно
    копить до чекпоинта: исходник удаляется только после `_sync_migration_logs`,
    поэтому окно падения закрыто, а открытий файла на 100 000 страниц втрое меньше.
    """
    if record.get("step") == "begin":
        _write_migration_records(MIGRATION_MAP, [record], "map")
    else:
        _MIGRATION_BUFFER["map"].append(record)
    _note_migration_log("map")


def _journal(record):
    _MIGRATION_BUFFER["journal"].append(record)
    _note_migration_log("journal")


def migrate_layout(a) -> int:
    """План/apply/rollback старого плоского зеркала (RFC §3.9, AC-16)."""
    out = a.out
    # Guard до lock: сам lock лежит в `.aurora/state`, и ссылка в этом каталоге увела бы
    # запись PID наружу ещё до первой проверки состояния переноса (SEC-04, N1).
    if not _migration_guard(out):
        return 2
    # Перенос перекраивает всё дерево зеркала сразу, поэтому берёт тот же
    # `web-sync.lock`, что и публикация: иначе параллельный sync успевает дописать
    # страницу между планом и переездом, и её данные теряются при удалении.
    lock = Lock()
    if not lock.acquire():
        print(f"web_export: lock — другой прогон держит {LOCK_FILE}")
        return 2
    try:
        return _migrate_layout_locked(a, out)
    finally:
        lock.release()


def _scan_asset_names(path: str, start: int, end: int) -> list:
    """Имена `_files/...` из потока: блок 64 КБ + хвост для ссылки на границе."""
    names, carry = [], ""
    pattern = re.compile(rf"\({re.escape(ASSET_DIR)}/([^)]+)\)")
    with open(path, "rb") as f:
        f.seek(start)
        left = end - start
        while left > 0:
            chunk = f.read(min(MIGRATION_CHUNK, left))
            if not chunk:
                break
            text = carry + chunk.decode("utf-8", "replace")
            for name in pattern.findall(text):
                if name not in names:
                    names.append(name)
            carry = text[-512:]
            left -= len(chunk)
    return names


def _legacy_body_scan(path: str):
    """(начало тела, конец тела, имена вложений) без чтения страницы целиком.

    Шапка ограничена 4 КБ, блок `## Вложения` — 64 КБ; сам файл читается только
    блоками по 64 КБ назад от конца. Возвращает None, если разметка не похожа на
    старую плоскую страницу или блок вложений больше лимита.
    """
    size = os.path.getsize(path)
    with open(path, "rb") as f:
        head = f.read(4096)
        if not head.startswith(b"---"):
            return None
        lines = head.split(b"\n")
        header_end = None
        for i in range(1, len(lines)):
            if lines[i].strip() == b"---":
                header_end = sum(len(x) + 1 for x in lines[:i + 1])
                break
        if header_end is None or header_end > size:
            return None
        while header_end < size:
            f.seek(header_end)
            byte = f.read(1)
            if byte not in (b"\n", b"\r"):
                break
            header_end += 1
        body_start = header_end
        marker = "\n## Вложения".encode("utf-8")
        pos, carry, found = size, b"", -1
        while pos > body_start:
            step = min(MIGRATION_CHUNK, pos - body_start)
            pos -= step
            f.seek(pos)
            chunk = f.read(step) + carry
            idx = chunk.rfind(marker)
            if idx >= 0:
                found = pos + idx
                break
            carry = chunk[:len(marker) - 1]
        body_end = found if found >= 0 else size
        names = _scan_asset_names(path, body_start, size)
        # Старый код отрезал пробелы и переносы в конце тела.
        while body_end > body_start:
            begin = max(body_start, body_end - 4096)
            f.seek(begin)
            chunk = f.read(body_end - begin)
            stripped = chunk.rstrip(b" \t\r\n")
            body_end = begin + len(stripped)
            if len(stripped) == len(chunk):
                break
        return body_start, body_end, names


def _copy_redacted_body(f, g, left: int, digest) -> None:
    """Тело старой страницы в новую без query, строкой за строкой (AC-14, B-2.1).

    `redact_markdown` работает построчно: адрес в markdown не содержит перевода строки,
    поэтому совпадение не рвётся на границе блока. Строка без `\\n` длиннее предела —
    отказ: иначе пришлось бы держать в памяти файл целиком.
    """
    carry = ""
    while left > 0:
        chunk = f.read(min(MIGRATION_CHUNK, left))
        if not chunk:
            raise OSError("страница короче шапки")
        left -= len(chunk)
        text = carry + chunk.decode("utf-8", "surrogateescape")
        cut = text.rfind("\n")
        if cut < 0:
            if len(text) > MIGRATION_LINE_MAX:
                raise OSError("строка тела длиннее предела")
            carry = text
            continue
        ready, carry = text[:cut + 1], text[cut + 1:]
        data = redact_markdown(ready).encode("utf-8", "surrogateescape")
        g.write(data)
        digest.update(data)
    if carry:
        data = redact_markdown(carry).encode("utf-8", "surrogateescape")
        g.write(data)
        digest.update(data)


def _copy_legacy_page(src: str, dst: str, header: str, start: int, end: int,
                      assets: dict) -> str:
    """Пишет новую страницу потоком: шапка, тело без query, блок вложений.

    `content_sha256` в шапке — от записанного тела и вложений. Дайджест известен только
    после тела, поэтому место под него в шапке фиксированной длины и переписывается
    в конце: второго чтения страницы нет.
    """
    tmp = dst + ".part"
    h = hashlib.sha256()
    marker = "\ncontent_sha256: "
    hash_at = header.find(marker)
    if hash_at < 0:
        raise OSError("шапка без content_sha256")
    hash_at = len(header[:hash_at + len(marker)].encode("utf-8"))
    try:
        with open(src, "rb") as f, _open_private_tmp(tmp) as g:
            g.write(header.encode("utf-8"))
            f.seek(start)
            _copy_redacted_body(f, g, end - start, h)
            g.write(b"\n")
            h.update(b"\n")
            for name in sorted(assets):
                h.update(b"\0" + name.encode("utf-8") + b"\0"
                         + assets[name]["sha256"].encode("ascii"))
            if assets:
                tail = ("\n\n## Вложения\n\n"
                        + "\n".join(f"- [{n}]({ASSET_DIR}/{n})" for n in sorted(assets))
                        + "\n")
                g.write(tail.encode("utf-8"))
            g.seek(hash_at)
            g.write(h.hexdigest().encode("ascii"))
        os.replace(tmp, dst)
    except OSError:
        try:
            os.remove(tmp)
        except OSError:
            pass
        raise
    return h.hexdigest()


def _copy_redacted_file(src: str, dst: str) -> None:
    """Копия старой страницы для отката — тоже без query (AC-14).

    Резерв лежит в `.pre-tree/pages` внутри зеркала и попадает в git. Если оставить в нём
    исходное тело, секрет из `?token=` переезжает из удалённого `old.md` в новый файл и
    продолжает жить в репозитории. Откат возвращает уже очищенную страницу.
    """
    tmp = dst + ".part"
    os.makedirs(os.path.dirname(dst), exist_ok=True)
    if _backup_can_be_hardlink(src):
        try:
            os.link(src, dst)
            return
        except OSError:
            pass
    try:
        with open(src, "rb") as f, _open_private_tmp(tmp) as g:
            _copy_redacted_body(f, g, os.path.getsize(src), hashlib.sha256())
        os.replace(tmp, dst)
    except OSError:
        try:
            os.remove(tmp)
        except OSError:
            pass
        raise


def _backup_can_be_hardlink(src: str) -> bool:
    """Резерв можно связать с исходником: редакция не изменит ни одного байта.

    Сравнивается точный результат `redact_markdown`: заголовок `#` не мешает, а
    query, fragment и userinfo в ссылке дают различие и уходят в копию. Большая
    страница не читается целиком — для неё остаётся потоковая копия.
    """
    try:
        if os.path.getsize(src) > PAGE_MAX_BYTES:
            return False
    except OSError:
        return False
    try:
        with open(src, encoding="utf-8", errors="surrogateescape") as f:
            text = f.read()
    except OSError:
        return False
    return redact_markdown(text) == text


def _move_legacy_asset(src: str, dst: str) -> None:
    """Перенос вложения без чтения байтов; копия только на другой файловой системе."""
    os.makedirs(os.path.dirname(dst), exist_ok=True)
    try:
        os.replace(src, dst)
        return
    except OSError as exc:
        if exc.errno not in (errno.EXDEV, errno.EPERM, errno.EACCES):
            raise
    tmp = dst + ".part"
    try:
        with open(src, "rb") as f, _open_private_tmp(tmp) as g:
            while True:
                chunk = f.read(MIGRATION_CHUNK)
                if not chunk:
                    break
                g.write(chunk)
            g.flush()
            os.fsync(g.fileno())
        os.replace(tmp, dst)
        os.remove(src)
    except OSError:
        try:
            os.remove(tmp)
        except OSError:
            pass
        raise


def _seal_flat_tree(out: str) -> None:
    """Старый отчёт и корневые `_files` уходят в `.pre-tree`, чтобы не быть FOREIGN."""
    pre = _real_under(out, PRE_TREE)
    if not pre:
        raise OSError(f"unsafe-path: {PRE_TREE} — ссылка вне зеркала")
    for name in ("update_log.md", ASSET_DIR):
        src = os.path.join(out, name)
        if not os.path.exists(src):
            continue
        os.makedirs(pre, exist_ok=True)
        if not _real_under(out, PRE_TREE):
            raise OSError(f"unsafe-path: {PRE_TREE} — ссылка вне зеркала")
        dst = os.path.join(pre, name)
        if os.path.islink(dst):
            raise OSError(f"unsafe-path: {PRE_TREE}/{name} — ссылка")
        if os.path.exists(dst):
            continue
        os.replace(src, dst)


def _restore_flat_tree(out: str) -> str:
    """Вернуть всё, что `.pre-tree` укрыл при переносе, и убрать его (B-2.4).

    Корневой `_files` после возврата вложений уже существует, поэтому прежний код
    оставлял `.pre-tree/_files` и неиспользованные старые вложения навсегда. Здесь
    содержимое сливается по именам: совпавшие байты — дубль, разные — FOREIGN.
    """
    pre = _real_under(out, PRE_TREE)
    if not pre:
        raise OSError(f"unsafe-path: {PRE_TREE} — ссылка вне зеркала")
    if not os.path.isdir(pre):
        return ""
    for name in ("update_log.md", ASSET_DIR):
        src = os.path.join(pre, name)
        if not os.path.lexists(src):
            continue
        if os.path.islink(src):
            raise OSError(f"unsafe-path: {PRE_TREE}/{name} — ссылка")
        dst = os.path.join(out, name)
        if os.path.islink(dst):
            raise OSError(f"unsafe-path: {name} — ссылка")
        if name == ASSET_DIR and os.path.isdir(src):
            os.makedirs(dst, exist_ok=True)
            if not _real_under(out, ASSET_DIR):
                raise OSError(f"unsafe-path: {ASSET_DIR}")
            for child in sorted(os.listdir(src)):
                s = os.path.join(src, child)
                d = os.path.join(dst, child)
                if os.path.islink(s):
                    raise OSError(f"unsafe-path: {PRE_TREE}/{ASSET_DIR}/{child}")
                if os.path.lexists(d):
                    if (os.path.isfile(s) and os.path.isfile(d)
                            and _same_bytes(s, d)):
                        os.remove(s)
                        continue
                    return f"FOREIGN: {ASSET_DIR}/{child}"
                os.replace(s, d)
            try:
                os.rmdir(src)
            except OSError:
                return f"FOREIGN: {PRE_TREE}/{ASSET_DIR}"
        elif os.path.lexists(dst):
            if os.path.isfile(src) and os.path.isfile(dst) and _same_bytes(src, dst):
                os.remove(src)
            else:
                return f"FOREIGN: {name}"
        else:
            os.replace(src, dst)
    try:
        os.rmdir(os.path.join(pre, "pages"))
    except FileNotFoundError:
        pass
    except OSError:
        return f"FOREIGN: {PRE_TREE}/pages"
    try:
        os.rmdir(pre)
    except OSError:
        return f"FOREIGN: {PRE_TREE}"
    return ""


def _same_bytes(left: str, right: str) -> bool:
    """Два файла побайтово равны (потоком, без чтения целиком)."""
    try:
        if os.path.getsize(left) != os.path.getsize(right):
            return False
        with open(left, "rb") as a, open(right, "rb") as b:
            while True:
                x, y = a.read(MIGRATION_CHUNK), b.read(MIGRATION_CHUNK)
                if x != y:
                    return False
                if not x:
                    return True
    except OSError:
        return False


def _rollback_begin(out: str, r: dict, index=None) -> int:
    """Откатить запись `begin`: убрать частичную страницу, вернуть исходник (B-2.2)."""
    page_rel = r["to"]
    old_rel = r["from"]
    pid = r.get("id") or ""
    page = _real_under(out, page_rel)
    old = _real_under(out, old_rel)
    root = os.path.realpath(out)
    if (not page or not old
            or os.path.normcase(page) == os.path.normcase(root)
            or os.path.normcase(old) == os.path.normcase(root)):
        print(f"✗ {page_rel}: путь вне зеркала или по ссылке — откат остановлен")
        return 1
    page_lex = page
    page_dir = os.path.dirname(page_lex)
    if os.path.islink(page_lex) or os.path.islink(page_dir):
        print(f"✗ {page_rel}: путь занят ссылкой — откат остановлен")
        return 1
    files_dir = os.path.join(page_dir, ASSET_DIR)
    has_part = _has_named_partial(out, page_rel, r.get("backup") or "")
    if not has_part:
        has_part = any(
            os.path.isdir(directory)
            and any(name.endswith(".part") for name in os.listdir(directory))
            for directory in (page_dir, files_dir))
    if has_part:
        try:
            _clear_own_partials(out, page_rel, pid, index=index)
        except OSError as exc:
            print(f"✗ {page_rel}: {exc}")
            return 1
    if os.path.lexists(page_lex):
        page = _plain_inside(out, page_rel)
        if not page:
            print(f"✗ {page_rel}: страница не обычный файл — откат остановлен")
            return 1
        head, _state = file_head(page)
        if head_scalar(head or "", "id") != pid:
            print(f"✗ {page_rel}: FOREIGN — откат остановлен")
            return 1
        foreign = set(os.listdir(page_dir)) - {"index.md", ASSET_DIR}
        if foreign:
            print(f"✗ {page_rel}: новые файлы {sorted(foreign)} — откат остановлен")
            return 1
        if os.path.isdir(files_dir):
            extra = set(os.listdir(files_dir)) - {"manifest.json"}
            if extra:
                print(f"✗ {page_rel}: FOREIGN {sorted(extra)} — откат остановлен")
                return 1
    elif os.path.lexists(page_dir) and not os.path.isdir(page_dir):
        print(f"✗ {page_rel}: путь занят — откат остановлен")
        return 1
    old_lex = old
    if os.path.islink(old_lex):
        print(f"✗ {old_rel}: путь занят ссылкой — откат остановлен")
        return 1
    backup_rel = r.get("backup") or ""
    backup = _plain_inside(out, backup_rel) if backup_rel else ""
    try:
        if not os.path.lexists(old_lex):
            if backup and os.path.isfile(backup):
                os.makedirs(os.path.dirname(old_lex), exist_ok=True)
                os.replace(backup, old_lex)
            else:
                print(f"✗ {old_rel}: исходник и резерв отсутствуют — откат остановлен")
                return 1
        for path in (os.path.join(files_dir, "manifest.json"), page_lex):
            try:
                os.remove(path)
            except FileNotFoundError:
                pass
        for d in (files_dir, page_dir):
            try:
                os.rmdir(d)
            except FileNotFoundError:
                pass
            except OSError:
                print(f"✗ {page_rel}: каталог не пуст — откат остановлен")
                return 1
        if backup and os.path.isfile(backup):
            os.remove(backup)
        _journal({"step": "rollback-begin", "from": page_rel, "to": old_rel})
    except OSError as exc:
        print(f"✗ {page_rel}: {exc}")
        return 1
    return 0


def _rss_kb() -> int:
    if os.name == "nt":
        import ctypes as C  # noqa: PLC0415

        class Counters(C.Structure):
            _fields_ = [("cb", C.c_uint32), ("faults", C.c_uint32),
                        ("peak", C.c_size_t), ("current", C.c_size_t),
                        ("peak_paged", C.c_size_t), ("paged", C.c_size_t),
                        ("peak_nonpaged", C.c_size_t), ("nonpaged", C.c_size_t),
                        ("pagefile", C.c_size_t), ("peak_pagefile", C.c_size_t)]

        kernel, psapi = C.WinDLL("kernel32"), C.WinDLL("psapi")
        kernel.GetCurrentProcess.restype = C.c_void_p
        psapi.GetProcessMemoryInfo.argtypes = [C.c_void_p, C.POINTER(Counters), C.c_uint32]
        psapi.GetProcessMemoryInfo.restype = C.c_int
        counters = Counters()
        counters.cb = C.sizeof(Counters)
        if psapi.GetProcessMemoryInfo(kernel.GetCurrentProcess(), C.byref(counters),
                                      C.sizeof(Counters)):
            return int(counters.peak) // 1024
        return 0
    # На Linux `ru_maxrss` наследуется от родителя через fork+exec: тестовый
    # раннер с полным suite держит сотни мегабайт, и дочерний `web_export.py`
    # показывал его пик вместо своего. `VmHWM` живёт в новом mm после exec и
    # измеряет именно этот процесс.
    if sys.platform.startswith("linux"):
        try:
            with open("/proc/self/status", encoding="ascii", errors="ignore") as f:
                for line in f:
                    if line.startswith("VmHWM:"):
                        return int(line.split()[1])
        except (OSError, ValueError, IndexError):
            pass
    import resource
    rss = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
    # macOS считает байты, Linux — килобайты.
    return rss // 1024 if sys.platform == "darwin" else int(rss)


def _report_migration_rss() -> int:
    try:
        rss = _rss_kb()
        print(f"max_rss_kb: {rss}")
        return rss
    except Exception:
        return 0


def _migration_over_budget(rss: int) -> bool:
    """RFC §3.11/AC-11: превышение RSS или сжатой карты — код 2, не предупреждение.

    `VmHWM`/`ru_maxrss`/`PeakWorkingSetSize` — пик всего процесса, а не переноса: в тестовом
    раннере и библиотечном вызове он мог быть высоким до миграции. Гейт AC-11 относится
    к отдельному процессу `web_export.py --migrate-layout`, там он и включён.
    """
    if _MIGRATION_RSS_GATE and rss > RSS_MAX_KB:
        print(f"web_export: max_rss_kb {rss} > {RSS_MAX_KB} — предел памяти миграции")
        return True
    try:
        size = os.path.getsize(MIGRATION_MAP)
    except OSError:
        return False
    if size > MIGRATION_MAP_MAX_BYTES:
        print(f"web_export: карта {size} Б > {MIGRATION_MAP_MAX_BYTES} — предел сжатой карты")
        return True
    return False


def _migrate_layout_locked(a, out) -> int:
    if not _migration_guard(out):
        return 2
    if a.rollback:
        return _rollback_layout(a)
    # Ключ здесь только читается: если у старой страницы есть query, а ключа нет,
    # миграция обязана остановиться до первой записи и не создавать его.
    key = load_query_key(create=False)
    plan_path, plan_count = _migration_plan(out, key)
    if plan_path is None:
        err = str(plan_count)
        if err == "seed-secret-missing":
            print(f"web_export: {err} — без ключа id старой страницы с query не вычислить")
        else:
            print(f"web_export: {err} — перенос остановлен: вне зеркала или по ссылке")
        return 2
    if not plan_count:
        _remove_migration_plan()
        print("web_export: старого плоского зеркала нет — переносить нечего")
        return 0
    if not a.apply:
        def plan_map_rows():
            with open(plan_path, encoding="utf-8") as f:
                for line in f:
                    if not line.strip():
                        continue
                    p = json.loads(line)
                    print(f"  {p['from']} → {p['slug']}/index.md  (id {p['id'][:20]}…)")
                    yield {"step": "plan", "from": p["from"],
                           "to": f"{p['slug']}/index.md", "id": p["id"],
                           "content_sha256": "pending"}
        try:
            _write_migration_map(plan_map_rows())
        except OSError as exc:
            print(f"web_export: {exc}")
            return 2
        finally:
            _remove_migration_plan()
        print(f"\n(dry-run) страниц к переносу: {plan_count}; "
              f"журнал: {MIGRATION_JOURNAL}, карта: {MIGRATION_MAP}")
        rss = _report_migration_rss()
        return 2 if _migration_over_budget(rss) else 0
    _reset_migration_logs()
    migration_index = _migration_index()
    moved = 0
    pending = []
    rss = 0
    try:
        with open(plan_path, encoding="utf-8") as f:
            for line in f:
                if not line.strip():
                    continue
                p = json.loads(line)
                src_rel = p["from"]
                page_dir = p["slug"]
                src = _plain_inside(out, src_rel)
                page_rel = f"{page_dir}/index.md"
                page_full = real_inside(out, page_rel)
                if not src or not page_full:
                    print(f"✗ unsafe-path: {p['from']}")
                    return 2
                backup_rel = f"{PRE_TREE}/pages/{src_rel}"
                backup = real_inside(out, backup_rel)
                if not backup:
                    print(f"✗ unsafe-path: {backup_rel}")
                    return 2
                # Свои `.part` от прерванной копии (страница, резерв, вложение) убираются
                # до проверки занятости: иначе повторный apply видит свой же хвост как
                # FOREIGN, а успешный проход оставляет `.part` рядом с готовым файлом.
                if _has_named_partial(out, page_rel, backup_rel, p.get("assets") or ()):
                    try:
                        _clear_own_partials(out, page_rel, p["id"],
                                            p.get("assets") or (), migration_index)
                    except OSError:
                        pass
                # Чужой `slug/index.md` или каталог `slug/` перенос не затирает: совпадение
                # slug не доказывает, что это прежний результат ЭТОГО переноса (N2).
                if ((os.path.lexists(page_full) or os.path.lexists(os.path.join(out, page_dir)))
                        and not _migration_claims_page(out, page_rel, p["id"],
                                                       migration_index)):
                    print(f"✗ {page_rel}: путь занят — перенос остановлен")
                    return 2
                # Запись `begin` до первой записи в дерево: падение между копией страницы и
                # `apply` иначе оставляло `slug/index.md`, которого карта не знает (B-2.2).
                try:
                    _append_migration_map({"step": "begin", "from": p["from"],
                                           "to": page_rel, "id": p["id"],
                                           "backup": backup_rel})
                except OSError as exc:
                    print(f"✗ состояние переноса не записано: {exc}")
                    return 2
                src_st = os.stat(src)
                body_start = p.get("body_start")
                body_end = p.get("body_end")
                names = p.get("assets")
                if (not isinstance(body_start, int) or not isinstance(body_end, int)
                        or not isinstance(names, list)
                        or not all(isinstance(n, str) for n in names)
                        or src_st.st_size != p.get("size")
                        or src_st.st_mtime_ns != p.get("mtime_ns")):
                    scan = _legacy_body_scan(src)
                    if scan is None:
                        print(f"✗ unsafe-path: {p['from']} — разметка не читается потоком")
                        return 2
                    body_start, body_end, names = scan
                assets = {}
                for name in names:
                    full = _plain_inside(out, f"{ASSET_DIR}/{name}")
                    if not full:
                        print(f"✗ unsafe-path: {ASSET_DIR}/{name}")
                        return 2
                    assets[name] = {"sha256": _sha256_file(full),
                                    "bytes": os.path.getsize(full)}
                manifest = {"version": 2, "shared": False, "assets": {}}
                for name in sorted(assets):
                    manifest["assets"][name] = {
                        "url": "", "query_sha256": None,
                        "sha256": assets[name]["sha256"],
                        "bytes": assets[name]["bytes"],
                        "content_type": "", "etag": "", "modified": "",
                        "stored": "copy", "owner_page": p["id"]}
                rec = {"id": p["id"], "id_scheme": "legacy", "url": p["url"],
                       "title": p["title"] or p["url"], "seed": p["seed"],
                       "parent_id": "", "trusted": p["trusted"], "status": "complete",
                       "feed": p["feed"], "query_sha256": p["q"],
                       "content_sha256": "0" * 64, "dir": page_dir}
                header = page_header(rec) + f"# {_one_line(rec['title'])}\n\n"
                # Исходная плоская страница нужна откату: перенесённая страница уже имеет id
                # и не считается старым layout. Копия очищена от query (SEC-03).
                try:
                    _copy_redacted_file(src, backup)
                    os.makedirs(os.path.dirname(page_full), exist_ok=True)
                    rec["content_sha256"] = _copy_legacy_page(
                        src, page_full, header, body_start, body_end, assets)
                except OSError as exc:
                    print(f"✗ {p['from']}: {exc}")
                    return 2
                files_dir = os.path.join(out, page_dir, ASSET_DIR)
                if assets or os.path.lexists(os.path.join(files_dir, "manifest.json")):
                    save_manifest(out, page_dir, manifest)
                st = os.stat(page_full)
                row = {"step": "apply", "from": p["from"], "to": page_rel, "id": p["id"],
                       "size": st.st_size, "mtime": int(st.st_mtime),
                       "sha256": _sha256_file(page_full), "backup": backup_rel,
                       "assets": {n: assets[n]["sha256"] for n in sorted(assets)}}
                # Журнал и карта живут до переноса вложений и удаления исходника: падение
                # на любом шаге оставляет откату и старую страницу, и записи о переносе.
                try:
                    _journal(row)
                    _append_migration_map(row)
                except OSError as exc:
                    print(f"✗ состояние переноса не записано: {exc}")
                    return 2
                for name in names:
                    old = _plain_inside(out, f"{ASSET_DIR}/{name}")
                    new = real_inside(out, f"{page_dir}/{ASSET_DIR}/{name}")
                    if not old or not new:
                        print(f"✗ unsafe-path: {ASSET_DIR}/{name}")
                        return 2
                    try:
                        _move_legacy_asset(old, new)
                    except OSError as exc:
                        print(f"✗ {ASSET_DIR}/{name}: {exc}")
                        return 2
                pending.append(src)
                if len(pending) >= MIGRATION_CHECKPOINT:
                    # §3.11: fsync пакетом, только потом удаляем пакет исходников.
                    _sync_migration_logs()
                    for old_src in pending:
                        os.remove(old_src)
                    moved += len(pending)
                    pending.clear()
        if pending:
            _sync_migration_logs()
            for old_src in pending:
                os.remove(old_src)
            moved += len(pending)
            pending.clear()
        if moved:
            _seal_flat_tree(out)
    finally:
        _remove_migration_plan()
        _sync_migration_logs()
        rss = _report_migration_rss()
    if _migration_over_budget(rss):
        return 2
    print(f"✅ перенесено страниц: {moved}; карта: {MIGRATION_MAP}")
    return 0


def _reverse_lines(path):
    """Строки текстового файла от последней к первой, блоками `MIGRATION_CHUNK`."""
    with open(path, "rb") as f:
        f.seek(0, os.SEEK_END)
        pos = f.tell()
        tail = b""
        while pos > 0:
            step = min(MIGRATION_CHUNK, pos)
            pos -= step
            f.seek(pos)
            chunk = f.read(step) + tail
            lines = chunk.split(b"\n")
            tail = lines[0]
            for line in reversed(lines[1:]):
                yield line
        if tail:
            yield tail


def _rollback_layout(a) -> int:
    if not os.path.isfile(MIGRATION_MAP):
        print(f"web_export: карты переноса нет ({MIGRATION_MAP}) — откатывать нечего")
        return 2
    _reset_migration_logs()
    # Карту откат читает потоком и разворачивает через временный файл: список всех
    # записей на 100 000 страниц не должен целиком лежать в памяти (§3.11).
    rows_path = _state_full(MIGRATION_ROLLBACK_TMP)
    if not rows_path:
        print(f"web_export: unsafe-path: {MIGRATION_ROLLBACK_TMP} — ссылка вне проекта")
        return 2
    applied = set()
    migration_index = {}
    try:
        with gzip.open(MIGRATION_MAP, "rt", encoding="utf-8") as f, \
                _open_private_tmp(rows_path) as raw, \
                io.TextIOWrapper(raw, encoding="utf-8") as out:
            for line in f:
                if not line.strip():
                    continue
                row = json.loads(line)
                step = row.get("step")
                if step not in ("apply", "begin"):
                    continue
                if step == "apply":
                    applied.add(row.get("to"))
                migration_index[(row.get("to"), row.get("id"))] = row
                out.write(line if line.endswith("\n") else line + "\n")
    except (OSError, ValueError) as e:
        try:
            os.remove(rows_path)
        except OSError:
            pass
        print(f"web_export: карта не читается: {e}")
        return 2
    moved = 0
    lines = _reverse_lines(rows_path)
    try:
        for line in lines:
            if not line.strip():
                continue
            r = json.loads(line)
            if r.get("step") == "begin":
                if r.get("to") in applied:
                    continue
                rc = _rollback_begin(a.out, r, migration_index)
                if rc:
                    return rc
                continue
            page_rel = r["to"]
            old_rel = r["from"]
            page = real_inside(a.out, page_rel)
            old = real_inside(a.out, old_rel)
            if not page or not old:
                print(f"✗ {page_rel}: путь вне зеркала — откат остановлен")
                return 1
            if not os.path.isfile(page):
                continue
            if not a.deep:
                st = os.stat(page)
                if (st.st_size != r.get("size") or int(st.st_mtime) != r.get("mtime")):
                    print(f"✗ {r['to']} изменён после переноса — откат остановлен")
                    return 1
            elif _sha256_file(page) != r.get("sha256"):
                print(f"✗ {r['to']} изменён после переноса — откат остановлен")
                return 1
            page_dir = os.path.dirname(page)
            if _has_named_partial(a.out, page_rel, r.get("backup") or "",
                                  r.get("assets") or ()):
                try:
                    _clear_own_partials(a.out, page_rel, r.get("id") or "",
                                        index=migration_index)
                except OSError as exc:
                    print(f"✗ {page_rel}: {exc}")
                    return 1
            manifest = load_manifest(a.out, os.path.dirname(page_rel))
            for name, sha in (r.get("assets") or {}).items():
                entry = (manifest.get("assets") or {}).get(name)
                asset = os.path.join(page_dir, ASSET_DIR, name)
                root_asset = os.path.join(a.out, ASSET_DIR, name)
                if (not entry or entry.get("sha256") != sha
                        or not ((os.path.isfile(asset) and _sha256_file(asset) == sha)
                                or (os.path.isfile(root_asset)
                                    and _sha256_file(root_asset) == sha))):
                    print(f"✗ {r['to']}: вложение {name} изменено — откат остановлен")
                    return 1
            foreign = set(os.listdir(page_dir)) - {"index.md", ASSET_DIR}
            if foreign:
                print(f"✗ {r['to']}: новые файлы {sorted(foreign)} — откат остановлен")
                return 1
            files_dir = os.path.join(page_dir, ASSET_DIR)
            extra = (set(os.listdir(files_dir)) - {"manifest.json"}
                     - set(manifest.get("assets") or {})
                     if os.path.isdir(files_dir) else set())
            if extra:
                print(f"✗ {r['to']}: FOREIGN {sorted(extra)} — откат остановлен")
                return 1
            old_lex = os.path.abspath(os.path.join(a.out, old_rel))
            if os.path.islink(old_lex):
                print(f"✗ {old_rel}: путь занят ссылкой — откат остановлен")
                return 1
            occupied = os.path.lexists(old_lex)
            backup_rel = r.get("backup") or ""
            backup = real_inside(a.out, backup_rel) if backup_rel else ""
            if occupied and not (backup and os.path.isfile(backup)
                                 and _same_bytes(backup, old_lex)):
                # Файл на старом месте — не наш исходник: откат его не затирает (N3).
                print(f"✗ {old_rel}: файл занят — откат остановлен")
                return 1
            try:
                os.makedirs(os.path.dirname(old), exist_ok=True)
                if backup and os.path.isfile(backup):
                    if occupied:
                        # Старый путь уже несёт те же байты: backup — дубль, его место
                        # в `.pre-tree` освобождаем, иначе откат оставит FOREIGN.
                        os.remove(backup)
                    else:
                        os.replace(backup, old)
                    try:
                        os.remove(page)
                    except OSError:
                        pass
                else:
                    os.replace(page, old)
                for name in (r.get("assets") or {}):
                    src_asset = os.path.join(page_dir, ASSET_DIR, name)
                    if os.path.isfile(src_asset):
                        dst_asset = os.path.join(a.out, ASSET_DIR, name)
                        os.makedirs(os.path.join(a.out, ASSET_DIR), exist_ok=True)
                        if os.path.lexists(dst_asset):
                            if not _same_bytes(src_asset, dst_asset):
                                print(f"✗ {r['to']}: FOREIGN {ASSET_DIR}/{name} — откат остановлен")
                                return 1
                            os.remove(src_asset)
                        else:
                            os.replace(src_asset, dst_asset)
                try:
                    os.remove(os.path.join(page_dir, ASSET_DIR, "manifest.json"))
                except OSError:
                    pass
                for d in (os.path.join(page_dir, ASSET_DIR), page_dir):
                    try:
                        os.rmdir(d)
                    except OSError:
                        pass
                _journal({"step": "rollback", "from": r["to"], "to": r["from"]})
                moved += 1
            except OSError as e:
                print(f"✗ {r['to']}: {e}")
                return 1
    finally:
        lines.close()
        try:
            os.remove(rows_path)
        except OSError:
            pass
        _sync_migration_logs()
    try:
        err = _restore_flat_tree(a.out)
    except OSError as exc:
        print(f"✗ {exc} — откат остановлен")
        return 1
    if err:
        print(f"✗ {err} — откат остановлен")
        return 1
    print(f"✅ откат: возвращено файлов {moved}")
    return 0


def _unlisted_assets(mirror, folder, names, known, short_names=None):
    """Различать отдельные имена, но не считать псевдоним того же имени лишним."""
    import unicodedata

    def key(value):
        # Ключ лишь выбирает кандидатов. Однобуквенный регистр объединяет
        # σ/ς, но не смешивает разные жёсткие ссылки ß и ss. Решает сам том.
        if value.isascii():
            return value.upper()
        if os.name != "nt":
            value = unicodedata.normalize("NFD", value)
            value = (ch for ch in value if unicodedata.category(ch) != "Cf")
        return "".join(up if len(up := ch.upper()) == 1 else ch for ch in value)

    aliases = None
    for name in names:
        if name in known:
            continue
        if aliases is None:
            # Только для расхождений; работаем в пределах вложений одной страницы.
            aliases = {}
            for ref in known.keys() - set(names):
                if ref and os.path.basename(ref) == ref and ref not in (".", "..") and "\0" not in ref:
                    aliases.setdefault(key(ref), []).append(ref)
        for spelling in (name, short_names.get(name)) if short_names else (name,):
            if not spelling:
                continue
            candidates = aliases.get(key(spelling), ())
            for ref in candidates:
                if mirror._same_entry(folder, name, ref):
                    candidates.remove(ref)
                    break
            else:
                continue
            break
        else:
            yield name


def _diagnostic_epoch(previous=None):
    """Наблюдать за созданием и снятием lock, не создавая файлов диагностики."""
    folder = os.path.dirname(os.path.abspath(LOCK_FILE))
    while True:
        try:
            info = os.stat(folder)
            break
        except FileNotFoundError:
            parent = os.path.dirname(folder)
            if parent == folder:
                print(f"web_export: недоступен каталог lock: {folder}")
                return None
            folder = parent
        except OSError as exc:
            print(f"web_export: не проверен каталог lock: {exc}")
            return None
    if os.name == "nt":
        # st_ctime на Windows обозначает создание, а mtime можно восстановить.
        # Сравниваем NTFS ChangeTime и ID одного открытого каталога.
        from web_winfs import WinFS
        try:
            win = WinFS()
            with win.directory(folder) as handle:
                stamp = folder, win.identity(handle), win.change_time(handle)
        except OSError as exc:
            print(f"web_export: не проверен каталог lock: {exc}")
            return None
    else:
        stamp = folder, info.st_dev, info.st_ino, info.st_mtime_ns, info.st_ctime_ns
    if previous is not None and previous != stamp:
        print(f"web_export: изменился каталог lock {LOCK_FILE}, полный обход не подтверждён")
        return None
    try:
        os.lstat(LOCK_FILE)
    except FileNotFoundError:
        return stamp
    except OSError as exc:
        print(f"web_export: не проверен lock {LOCK_FILE}: {exc}")
        return None
    print(f"web_export: lock — не подтверждена доступность зеркала ({LOCK_FILE})")
    return None


def diagnose_tree(a) -> int:
    """Печатаем по одному каталогу, не строя дерево записей и множество всех путей."""
    from sources_core import SERVICE_RE

    epoch = _diagnostic_epoch()
    if epoch is None:
        return 2
    mirror = SiteMirror(a.out)

    def publication_clear():
        # Пока читается последняя страница, на первой мог появиться маркер.
        # Обходим только каталоги, без повторного чтения шапок и manifest.
        for rel, _, _, error in mirror.iter_scan_folders(recovery_only=True):
            if error:
                print(f"web_export: {WEB_RECOVERY_REQUIRED}: {rel or '.'}: {error}")
                return False
        return _diagnostic_epoch(epoch) is not None

    if not publication_clear():
        return 2
    print(f"# Дерево {a.out}\n")
    damaged = unreadable = 0
    for rel, files, assets, error in mirror.iter_scan_folders():
        if error:
            print(f"web_export: не читается каталог {rel or '.'}: {error}")
            unreadable += 1
            continue
        prefix = f"{rel}/" if rel else ""
        rec = None
        page = "index.md" in files
        if page:
            try:
                rec = mirror.page_record(rel, diagnostic=True)
                if rec is None:
                    raise OSError("путь страницы не подтверждён")
            except OSError as exc:
                print(f"web_export: не читается страница {prefix}index.md: {exc}")
                unreadable += 1
            else:
                print(f"{rec['rel']}  id={rec['id'][:16]}…  status={rec['status']}  "
                      f"parent={rec['parent'] or '-'}  trusted={rec['trusted']}")
        for name in files:
            if name not in ("index.md", "manifest.json", mirror.state_name) and not SERVICE_RE.search(name):
                print(f"⚠ лишний: {prefix}{name}")

        if not assets:
            continue
        asset_rel = prefix + ASSET_DIR
        # Сохраняем написание корня в аргументе CLI, включая системный /var на macOS.
        folder = os.path.join(os.path.abspath(a.out), asset_rel)
        try:
            names = []
            short_names = {} if os.name == "nt" else None
            for entry in mirror._scan_entries(folder):
                if entry.is_file(follow_symlinks=False):
                    names.append(entry.name)
                    if short_names is not None and entry.short:
                        short_names[entry.name] = entry.short
                elif mirror._scan_leaves.get("manifest.json", (None,))[0] == entry.name:
                    # Проверить тип при открытии; не терять остальные имена из-за плохого manifest.
                    names.append(entry.name)
            mirror._canonical_name(folder, names, "manifest.json")
            manifest = "manifest.json" in names
            if manifest:
                names.remove("manifest.json")
            names.sort()
        except OSError as exc:
            print(f"web_export: не читается каталог {asset_rel}: {exc}")
            unreadable += 1
            continue
        # Проверяем manifest даже без index.md. Само расположение в корне
        # не подтверждает принадлежность файла общему хранилищу.
        known = {}
        if manifest:
            man, why = _read_manifest(a.out, rel, diagnostic=mirror)
            if why:
                damaged += 1
                print(f"   ⚠ manifest: {why}")
                if page:
                    continue
            else:
                if not rel and man.get("shared") is True:
                    continue
                known = man["assets"]
        if not page:
            for name in names:
                print(f"⚠ сирота: {asset_rel}/{name}")
        elif rec is not None and rec["status"] != "incomplete":
            for name, ent in sorted(known.items()):
                print(f"   {ASSET_DIR}/{name}  {ent.get('stored')}  {ent.get('bytes')}б")
            try:
                for name in _unlisted_assets(mirror, folder, names, known, short_names):
                    print(f"   ⚠ неучтённый {ASSET_DIR}/{name}")
            except OSError as exc:
                print(f"web_export: не проверены вложения {asset_rel}: {exc}")
                unreadable += 1
    if _diagnostic_epoch(epoch) is None:
        return 2
    if damaged or unreadable:
        print(f"\nweb_export: повреждённых manifest'ов: {damaged}, ошибок чтения: {unreadable} — дерево показано не полностью")
        return 2
    return 0 if publication_clear() else 2

def main() -> int:
    global _VERIFY
    ap = argparse.ArgumentParser(
        description="Веб-страницы в кеш проекта",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="Блок в aurora.config.yaml:\n\n"
               "  web:\n    depth: 2          # идти ли по внутренним ссылкам\n"
               "    assets: true      # скачивать картинки и документы\n"
               "    allow_private: [wiki.example.com]   # внутренние адреса, разрешённые обходу "
               "(по умолчанию запрещены)\n"
               "    pages:\n      - url: https://example.org/razdel/\n"
               "        trusted: true\n\n"
               "Правится в панели: «Настройки проекта» → «Веб-страницы».")
    ap.add_argument("--out", default=DEFAULT_OUT, help=f"папка зеркала (по умолчанию {DEFAULT_OUT.replace(os.sep, '/')})")
    ap.add_argument("--apply", action="store_true", help="записать файлы")
    ap.add_argument("--prune", action="store_true", help="убрать файлы снятых ссылок")
    ap.add_argument("--verify", action="store_true", help="гейт детерминизма: две выгрузки подряд")
    ap.add_argument("--force", action="store_true",
                    help="не спрашивать сервер «не менялась ли»: скачать и разобрать всё заново")
    ap.add_argument("--deep", action="store_true",
                    help="rollback: пересчитать содержимое, а не доверять manifest+size+mtime")
    ap.add_argument("--allow-proxy", action="store_true",
                    help="разрешить прокси из окружения (по умолчанию sync отказывает)")
    ap.add_argument("--migrate-layout", action="store_true",
                    help="план переноса старого плоского зеркала; с --apply — перенос")
    ap.add_argument("--rollback", action="store_true",
                    help="откат переноса по карте (--migrate-layout --rollback)")
    ap.add_argument("--diagnose-tree", action="store_true",
                    help="read-only: показать дерево страниц, вложений и сирот")
    ap.add_argument("--compact-report", action="store_true",
                    help="компактная отбивка разделителей в строках данных отчёта "
                         "(только обычный Apply; RFC 0020 §4.2)")
    a = ap.parse_args()
    # Компактная отбивка меняет записанный журнал, а dry-run журнал не пишет: режим без
    # действия объявляется прямо, а не молча.
    if a.compact_report and (not a.apply or a.prune or a.migrate_layout or a.rollback
                             or a.verify):
        print("web_export: --compact-report только для обычного Apply: не с dry-run, prune, "
              "migrate, rollback или --verify")
        return 2
    if a.migrate_layout:
        return migrate_layout(a)
    if a.diagnose_tree:
        return diagnose_tree(a)
    if a.verify:
        class VerifyFailed(Exception):
            pass

        goal = a.out

        def verify_once(out):
            rc = run(argparse.Namespace(out=out, apply=True, prune=False))
            if rc:
                raise VerifyFailed(rc)

        def verify_admit(temp_root):
            """Допуск `--verify` до создания temp (RFC 0020 §4.3, B04).

            Корень temp известен заранее, поэтому томы и границы сверяются до первой
            записи. Штатная цель передаётся исходным `--out`: внутри копий `a.out`
            заменён на каталог копии, и цель оттуда не видна.

            Пределы `--verify` (§4.6) применяются здесь же: граница копии обязана
            считаться из тех же `opt["run"]`, с которыми копии потом побегут, иначе
            допуск проверяет одну границу, а прогон живёт по другой.
            """
            opt = web_config(config_text())
            _verify_limits(opt)
            refused, _rows = verify_disk_admission(opt, goal, temp_root)
            return refused

        _VERIFY = True
        try:
            return verify(verify_once, admit=verify_admit)
        except VerifyFailed as exc:
            return exc.args[0]
        finally:
            _VERIFY = False
    return run(a)



def _ext_for_type(ctype):
    table = {"application/pdf": ".pdf",
             "application/vnd.openxmlformats-officedocument.wordprocessingml.document": ".docx",
             "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet": ".xlsx",
             "application/vnd.openxmlformats-officedocument.presentationml.presentation": ".pptx",
             "text/plain": ".txt", "text/csv": ".csv", "application/zip": ".zip",
             "image/png": ".png", "image/jpeg": ".jpg", "image/gif": ".gif",
             "image/webp": ".webp", "video/mp4": ".mp4", "video/webm": ".webm",
             "audio/mpeg": ".mp3"}
    return table.get(ctype, "")


def _cursor_state():
    try:
        with open(os.path.join(STATE_DIR, "web_cursor.json"), encoding="utf-8") as f:
            data = json.load(f)
        return max(0, int(data.get("next_seed", 0))), data.get("interrupted") is True
    except (OSError, ValueError, TypeError, AttributeError):
        return 0, False


def load_cursor():
    return _cursor_state()[0]


def _cursor_confirmed(idx) -> bool:
    """Курсор подтверждён: файл перечитан и содержит ровно записанное число.

    ADR-070 п. 11: `Next` в отчёте обещает продолжение от подтверждённого курсора,
    а поглощённая ошибка и значение по умолчанию при чтении фиксацию не
    подтверждают. Поэтому читается сам файл, а не `load_cursor`: отсутствующий или
    битый файл даёт 0 по умолчанию, и для завершённого цикла (индекс 0) это было бы
    подтверждением несуществующей записи.
    """
    try:
        with open(os.path.join(STATE_DIR, "web_cursor.json"), encoding="utf-8") as f:
            data = json.load(f)
    except (OSError, ValueError):
        return False
    if not isinstance(data, dict):
        return False
    # Строгое подтверждение: ровно записанное ЦЕЛОЕ число. Строка, float и bool
    # молча приводились бы `int(...)` и подтверждали позицию, которой в состоянии
    # нет; `interrupted` означает прерванный курсор, а не подтверждённое продолжение.
    value = data.get("next_seed")
    if isinstance(value, bool) or not isinstance(value, int):
        return False
    if data.get("interrupted") is True:
        return False
    return value == int(idx)


def save_cursor(idx, *, interrupted=False, area=None):
    try:
        with _local_state_write(os.path.join(STATE_DIR, "web_cursor.json"), area=area) as f:
            data = {"next_seed": int(idx)}
            if interrupted:
                data["interrupted"] = True
            json.dump(data, f)
        return True
    except OSError as exc:
        if not interrupted:
            _local_state_error(exc, area)
        return False


if __name__ == "__main__":
    from sources_core import run_main
    sys.exit(run_main(main))

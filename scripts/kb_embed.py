#!/usr/bin/env python3
"""kb_embed.py — семантический индекс базы знаний (фреймворк «Аврора»).

Поиск по словам находит то, что человек назвал. Он не найдёт «как вернуть деньги за
несостоявшуюся поставку», если в карточке написано «возврат обеспечительного платежа при
аннулировании»: общих слов нет, а тема одна. Это не недостаток словесного поиска — это
его граница, и закрывается она эмбеддингами.

  python3 .aurora/scripts/kb_embed.py --status     # что в индексе, что устарело
  python3 .aurora/scripts/kb_embed.py --apply      # досчитать недостающее
  python3 .aurora/scripts/kb_embed.py --apply --all # пересчитать всё заново

Зависимостей не добавляет: вектора считает та же модель, к которой уже ходит агент
(`AURORA_AGENT_EMBED_MODEL`, по умолчанию `bge-m3`), скалярное произведение — stdlib.
Вектора хранятся нормированными, поэтому близость — это одно умножение на пару чисел.
Поиск не перебирает базу целиком: в тот же файл индекса упакованы оси главных
компонент и проекции карточек на них, точное скалярное — только по кандидатам
(см. `search`). Старый индекс без проекций — обычный полный перебор.

Индекс лежит в `.aurora/cache/` и **не идёт в git**: это
производная от карточек, она пересобирается за минуты и меняется целиком при смене
модели. Потеряли — соберите заново.

Что уходит наружу: заголовок, синонимы и начало тела каждой карточки — на тот самый
шлюз, куда агент и так носит их целиком. Если контур это запрещает, не включайте
семантику: словесный поиск работает без неё.

Панель: `kb:embed`
"""
from __future__ import annotations

import argparse
import array
import hashlib
import json
import math
import os
import random
import re
import struct
import sys
import threading
import time
from itertools import repeat
from operator import add, mul, sub
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import agent_core as AG  # noqa: E402
from aurora_common import KB_ROOT, body, frontmatter, is_placeholder  # noqa: E402
import project_storage as storage  # noqa: E402

META = os.path.join(KB_ROOT, "meta")
VECTORS = os.path.join(META, "embeddings.bin")
INDEX = os.path.join(META, "embeddings.json")
from aurora_common import TODAY, replace_file  # noqa: E402 — дата в UTC, одна на движок
from aurora_common import safe_walk  # noqa: E402 — обход без ссылок за пределы проекта
from aurora_common import http_mapping as _http_mapping  # noqa: E402 — код HTTP в статус
BATCH = 32                 # столько текстов за один запрос: шлюз отвечает ~секунду
PIECE = 1500               # символов в одном куске карточки
PIECE_OVERLAP = 200        # нахлёст: мысль, разрезанная границей, найдётся хотя бы раз
MAX_PIECES = 8             # потолок кусков на карточку: свалка не должна съедать индекс
PIECE_SEP = "¶"            # «Карточка¶2» — второй кусок; в именах карточек знака нет
TAIL_DISCOUNT = 0.90       # скидка хвостовому куску: у длинной карточки иначе больше бросков

# Скалярное произведение — самая частая арифметика поиска: запрос сверяется с каждым
# куском индекса, 5558 кусков × 1024 измерения на живой базе PRJ-A. Генератор по
# измерениям стоил секунду на запрос, и под общим замком интерпретатора шестнадцать
# потоков переосмысления ждали его по очереди. `math.sumprod` (Python 3.12+) считает то
# же на C в шесть раз быстрее; на старом Python — `map(mul)`, втрое быстрее генератора.
dot = getattr(math, "sumprod", None) or (lambda a, b: sum(map(mul, a, b)))

BIN_MAGIC = b"AVEM"        # заголовок embeddings.bin v2: вектора + предфильтр
BIN_VER = 2
PF_K = 8                    # сколько осей предфильтру: главные компоненты данных
PF_ITERS = 12               # шагов итераций мощности на ось
PF_SAMPLE = 512             # строк в подвыборке итераций: больше — те же оси, дольше
PF_EPS = 1e-6               # запас на округление: связка консервативна, хиты не теряем


def index_paths() -> tuple[str, str]:
    if storage.active("."):
        return storage.local_rel("embeddings.bin"), storage.local_rel("embeddings.json")
    return VECTORS, INDEX


def _section_at(text: str, pos: int) -> str:
    """Последний заголовок `##` перед позицией куска — его раздел."""
    heads = re.findall(r"(?m)^##\s+(.+?)\s*$", text[:pos])
    return heads[-1].strip() if heads else ""


def card_texts(root: str = KB_ROOT) -> dict:
    """{имя карточки: текст для вектора}. Заголовок и синонимы весомее хвоста тела."""
    out = {}
    for dirpath, dirs, files in safe_walk(root):
        dirs[:] = [d for d in dirs if not d.startswith((".", "_"))]
        if "/meta" in dirpath.replace("\\", "/"):
            continue
        for f in sorted(files):
            if not f.endswith(".md") or f.startswith("_") or f == "index.md":
                continue
            path = os.path.join(dirpath, f).replace("\\", "/")
            text = open(path, encoding="utf-8", errors="ignore").read()
            fm = frontmatter(text)
            # Пустышка — занятое имя без знания. В индексе она вредна вдвойне: всплывает
            # в выдаче как термин, у которого есть определение, и оттесняет карточку, где
            # определение действительно написано. На живом проекте таких имён тысячи.
            if is_placeholder(fm, text):
                continue
            head = " · ".join(x for x in (
                (fm.get("title") or f[:-3]).strip('"'),
                (fm.get("summary") or "").strip('"'),
                (fm.get("aliases") or "").strip("[]"),
            ) if x)
            whole = body(text)
            step = max(1, PIECE - PIECE_OVERLAP)
            for i, part in enumerate(pieces(whole)):
                # Кусок без своего раздела теряет, о чём он: «его сумма», «в этом
                # разделе». Заголовок `##` перед началом куска возвращает этот контекст
                # без вызова модели. Длина не режется до PIECE: иначе заголовок съедал
                # хвост куска, и знание пропадало из индекса.
                sec = _section_at(whole, i * step)
                piece_head = head + (f" · {sec}" if sec else "")
                #
                # Заголовок и синонимы приписываются к КАЖДОМУ куску: иначе второй кусок
                # теряет, о чём он вообще, и находится как безымянный абзац.
                out[f[:-3] if i == 0 else f"{f[:-3]}{PIECE_SEP}{i}"] = \
                    (piece_head + "\n" + part)[:PIECE + 500]
    return out


def piece_owner(key: str) -> str:
    """Имя карточки по ключу индекса: «Карточка¶2» → «Карточка»."""
    return key.split(PIECE_SEP, 1)[0]


def pieces(text: str) -> list:
    """Тело карточки кусками с нахлёстом. Один кусок — карточка короче окна.

    Нахлёст нужен, чтобы мысль, разрезанная границей, всё-таки нашлась целиком хотя бы
    в одном куске. Число кусков ограничено: карточка на двести тысяч знаков — это не
    сущность, а свалка, и заводить под неё полсотни векторов значит платить за чужую
    ошибку разбором всей базы.
    """
    text = text or ""
    step = max(1, PIECE - PIECE_OVERLAP)
    out = [text[i:i + PIECE] for i in range(0, max(1, len(text)), step)]
    return [p for p in out[:MAX_PIECES] if p.strip()] or [""]


def digest(text: str) -> str:
    return hashlib.md5(text.encode("utf-8")).hexdigest()[:16]


# Индекс, вектора и предфильтр перечитывались на КАЖДЫЙ запрос, а сборка контекста
# делает их пачками: один вопрос — десятки поисков, и каждый заново читал мегабайты с
# диска и распаковывал оси. Держим разобранное в процессе, а свежесть проверяем по
# отпечатку файла (размер и время правки) — пересборка индекса отпечаток меняет, и
# кеш сам себя выбрасывает. Ключ на файл: в одном процессе может жить не один проект.
_FILE_CACHE: dict = {}


def _stamp(path: str):
    """Отпечаток файла: (размер, время правки, inode). Нет файла — None.

    Файлы подменяются целиком (`os.replace`), поэтому inode меняется, даже когда размер тот же
    и файловая система не успела сдвинуть время правки."""
    try:
        st = os.stat(path)
        return (st.st_size, st.st_mtime_ns, st.st_ino)
    except OSError:
        return None


def _cached(path: str, kind: str, make):
    """Разобранное содержимое файла, пока файл не изменился."""
    key, stamp = (path, kind), _stamp(path)
    hit = _FILE_CACHE.get(key)
    if hit is not None and hit[0] == stamp:
        return hit[1]
    value = make()
    _FILE_CACHE[key] = (stamp, value)
    return value


def _digest(path: str) -> str:
    """Отпечаток содержимого файла векторов; нет файла — пусто."""
    h = hashlib.md5()
    try:
        with open(path, "rb") as f:
            for chunk in iter(lambda: f.read(1 << 20), b""):
                h.update(chunk)
    except OSError:
        return ""
    return h.hexdigest()


def load_index() -> dict:
    """{имя: {hash, row}} плюс размерность и модель. Битый индекс — просто пустой.

    Карта хранит отпечаток файла векторов, с которым записана. Обрыв между подменой двух
    файлов оставлял новые вектора при старой карте: число строк то же, порядок другой, и
    `kb:embed` доверял старым хешам. Расхождение отпечатка — индекс чужой, то есть пустой."""
    vectors, index = index_paths()
    idx = _cached(index, "index", lambda: _read_index(index))
    want = idx.get("bin")
    if want and _cached(vectors, "digest", lambda: _digest(vectors)) != want:
        return {"model": "", "dim": 0, "built": "", "cards": {}}
    return idx


def _read_index(index: str) -> dict:
    try:
        with open(index, encoding="utf-8") as f:
            data = json.load(f)
        if isinstance(data, dict) and "cards" in data:
            return data
    except (OSError, ValueError):
        pass
    return {"model": "", "dim": 0, "built": "", "cards": {}}


def load_vectors(dim: int, rows: int) -> array.array:
    """Вектора по карточкам, из кеша по отпечатку файла."""
    vectors, _ = index_paths()
    return _cached(vectors, f"vectors-{dim}-{rows}", lambda: _read_vectors(vectors, dim, rows))


def _read_vectors(vectors: str, dim: int, rows: int) -> array.array:
    """Файл v2 начинается с заголовка (там же предфильтр); старый v1 — вектора сразу."""
    v = array.array("f")
    try:
        with open(vectors, "rb") as f:
            head = f.read(20)
        off = 0
        if head[:4] == BIN_MAGIC:
            ver, d, k, r = struct.unpack("<IIII", head[4:20])
            if ver != BIN_VER or d != dim or r != rows:
                return array.array("f")
            off = 20 + k * d * 8
        with open(vectors, "rb") as f:
            f.seek(off)
            v.fromfile(f, dim * rows)
    except (OSError, EOFError, struct.error):
        return array.array("f")
    return v


def normalize(vec: list) -> list:
    s = sum(x * x for x in vec) ** 0.5
    return [x / s for x in vec] if s else vec


def endpoints(cfg: dict) -> list:
    """Куда ходить за векторами. Правило одно и живёт в `agent_core.embed_ring`.

    Свой сервис векторов либо кольцо чата, а при включённом `AURORA_EMBED_FALLBACK` —
    ещё и шлюзы, объявившие ТУ ЖЕ модель. Своего разбора здесь быть не должно: два места
    с одним вопросом дают два разных ответа, и это уже случалось в движке со «служебным
    файлом».
    """
    return AG.embed_ring(cfg)


# Шлюзы векторов, не ответившие в этом процессе вовсе (сеть, таймаут). Второй раз их не
# спрашиваем: замер качества поиска зовёт векторы на каждую карточку, и при упавшем шлюзе
# PRJ-B 25.09.2026 он два часа ждал таймаута на каждом запросе. Поиск без векторов идёт
# словами — так же, как когда векторов нет вовсе.
DEAD: set = set()
DEAD_LOCK = threading.Lock()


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
        except Exception:  # noqa: BLE001 — замер не имеет права ронять сборку
            self._cm = self._span = None

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        if self._cm is not None:
            try:
                self._cm.__exit__(exc_type, exc, tb)
            except Exception:  # noqa: BLE001, S110
                pass  # noqa: S110 — замер не имеет права ронять сборку
        return False

    def note(self, **metrics) -> None:
        try:
            if self._span is not None:
                self._span.metrics.update({k: v for k, v in metrics.items() if v is not None})
        except Exception:  # noqa: BLE001, S110
            pass  # noqa: S110 — замер не имеет права ронять сборку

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
            pass  # noqa: S110 — замер не имеет права ронять сборку


def _auto_tracer():
    """Трассер индекса только при наличии папки или id прогона."""
    if not (os.environ.get("AURORA_RUN_DIR") or os.environ.get("AURORA_RUN_ID")):
        return None
    try:
        import timing as T
        return T.Tracer()
    except Exception:  # noqa: BLE001 — старая копия кита без timing не ломает индекс
        return None


def _transport_mapping(err) -> tuple:
    kind = str(getattr(err, "kind", "") or "").lower()
    text = str(err or "").lower()
    if kind == "incomplete" or "incomplete" in text:
        return "unavailable", "incomplete"
    if kind in ("egress", "egress_refused") or "egress" in text:
        return "error", "egress_refused"
    if kind == "quota" or "quota" in text:
        return "quota", "quota"
    if kind == "dns" or "name or service" in text or "getaddrinfo" in text:
        return "unavailable", "dns"
    if kind == "tls" or "certificate" in text:
        return "unavailable", "tls"
    if kind == "proxy" or "proxy" in text:
        return "unavailable", "proxy"
    if kind == "reset" or "reset" in text or "disconnect" in text \
            or "remote end closed" in text or "closed connection" in text:
        return "unavailable", "reset"
    if kind in ("connect_timeout", "silent") or "timeout" in text \
            or "timed out" in text:
        return "timeout", "timeout"
    return "unknown", "unknown"


def _request_bytes(payload: dict) -> int:
    return len(json.dumps(payload, ensure_ascii=False).encode("utf-8"))


def _tokens_in(body) -> int:
    try:
        value = ((body or {}).get("usage") or {}).get("prompt_tokens")
        return int(value or 0)
    except (AttributeError, TypeError, ValueError):
        return 0


def embed(texts: list, cfg: dict, model: str, partial: bool = False, *,
          tracer=None) -> list:
    """Вектора для списка текстов. Идём по кольцу, как остальной агент.

    `partial` — при обрыве вернуть посчитанное начало, а не пусто: сборке индекса оно
    нужно, чтобы следующий запуск не считал заново уже готовое.

    Размерность ответа сверяется с индексом. Шлюз может ответить «200 OK» и отдать вектора
    ДРУГОЙ модели — под тем же именем или из другого пространства; лечь в общий индекс им
    нельзя: поиск после этого не падает, а тихо перестаёт находить. Такой ответ
    отбрасывается, и работа идёт к следующему шлюзу кольца.
    """
    want_dim = load_index().get("dim") or 0
    out = []
    for i in range(0, len(texts), BATCH):
        chunk = texts[i:i + BATCH]
        got = None
        started = time.monotonic()
        with _Span(tracer, "call", "embeddings.embed", service="embeddings",
                   operation="embed") as call:
            attempts = 0
            latency_total = 0.0
            tokens_total = 0
            last_status, last_reason = "unknown", "unknown"
            for backend_index, backend in enumerate(endpoints(cfg)):
                if backend["url"] in DEAD:
                    continue
                payload = {"model": model, "input": chunk}
                request_bytes = _request_bytes(payload)
                st, data, err, _dt = AG.http_json(backend["url"] + "/embeddings",
                                                  payload, backend["key"],
                                                  cfg["request_timeout"])
                attempts += 1
                latency = round(max(0.0, float(_dt or 0.0) * 1000.0), 3)
                latency_total += latency
                vecs = None
                if st is None:
                    status, reason = _transport_mapping(err)
                else:
                    status, reason = _http_mapping(int(st))
                    if st == 200:
                        if isinstance(data, dict) and (data.get("data") or []):
                            try:
                                vecs = [normalize(d["embedding"]) for d in
                                        sorted(data["data"],
                                               key=lambda d: d.get("index", 0))]
                                dim = len(vecs[0]) if vecs else 0
                                if want_dim and dim != want_dim:
                                    print(f"  бэкенд {backend['url']}: размерность {dim} "
                                          f"вместо {want_dim} — это другая модель векторов, "
                                          "в общий индекс её нельзя", file=sys.stderr)
                                    status, reason = "error", "content"
                                    vecs = None
                            except (KeyError, TypeError, ValueError):
                                status, reason = "error", "content"
                                vecs = None
                        else:
                            status, reason = "error", "content"
                with _Span(tracer, "attempt", "embeddings.attempt",
                           service="embeddings", operation="embed",
                           attempt=attempts) as span:
                    span.note(http_status=int(st or 0), bytes=request_bytes,
                              bytes_basis="request", latency_ms=latency,
                              backend_index=backend_index)
                    span.finish(status, reason, latency)
                if st is None:
                    # Потоков много, и упавший шлюз они узнают разом: проверка «уже мёртв?» и
                    # запись — под одним замком, а строка — только у первого. Иначе шестнадцать
                    # потоков печатали шестнадцать одинаковых строк (PRJ-C 09.10.2026).
                    with DEAD_LOCK:
                        first = backend["url"] not in DEAD
                        DEAD.add(backend["url"])
                    if first:
                        where = f"№{backend['n']}" if backend.get("n") else backend["url"]
                        print(f"  бэкенд {where}: {err} — до конца прогона без него",
                              file=sys.stderr)
                    last_status, last_reason = status, reason
                    continue
                if vecs is not None:
                    got = vecs
                    tokens_total = _tokens_in(data) if isinstance(data, dict) else 0
                    last_status, last_reason = "ok", ""
                    break
                last_status, last_reason = status, reason
                if not (st == 200 and isinstance(data, dict) and (data.get("data") or [])):
                    print(f"  бэкенд {backend['url']}: {err or 'пустой ответ'}",
                          file=sys.stderr)
            call.note(vectors=len(got) if got else 0, tokens_in=tokens_total,
                      model=model, retries=max(0, attempts - 1),
                      latency_ms=round(latency_total, 3))
            call.finish("ok" if got is not None else last_status,
                        "" if got is not None else last_reason,
                        max(latency_total,
                            max(0.0, (time.monotonic() - started) * 1000.0)))
        if got is None or len(got) != len(chunk):
            return out if partial else []
        out += got
        # Прогресс — про сборку индекса, где батчей сотни. Один вопрос поиска это
        # один батч, и строка «посчитано 1 из 1» на каждый запрос забивает вывод
        # тому, кто спрашивает базу: замер качества печатал её двести раз подряд.
        if len(texts) > BATCH:
            print(f"  посчитано {len(out)} из {len(texts)}", flush=True)
    return out


LAST_SEARCH = {"prefilter": False, "candidates": 0, "total": 0}


def load_prefilter(dim: int, rows: int):
    """(k, оси, по_строкам) или None, из кеша по отпечатку файла."""
    vectors, _ = index_paths()
    return _cached(vectors, f"prefilter-{dim}-{rows}", lambda: _read_prefilter(vectors, dim, rows))


def _read_prefilter(vectors: str, dim: int, rows: int):
    """(k, оси, по_строкам) или None. Предфильтр — производный слой: его отсутствие
    или рассинхрон с json — не ошибка, поиск просто делает полный перебор.
    по_строкам: для каждой строки (порядка row) k проекций на оси и норма остатка."""
    try:
        with open(vectors, "rb") as f:
            head = f.read(20)
            if head[:4] != BIN_MAGIC:
                return None
            ver, d, k, r = struct.unpack("<IIII", head[4:20])
            if ver != BIN_VER or d != dim or r != rows or k < 1:
                return None
            axes = list(struct.unpack(f"<{k * d}d", f.read(k * d * 8)))
            f.seek(20 + k * d * 8 + d * rows * 4)
            per_row = array.array("f")
            per_row.fromfile(f, rows * (k + 1))
            if len(per_row) < rows * (k + 1):
                return None
    except (OSError, EOFError, struct.error):
        return None
    return k, axes, per_row


def _power_axis(out, dim: int, sample: list, prev: list, rng: random.Random) -> list:
    """Одна ось методом итераций мощности на подвыборке строк. None — направление
    исчерпано (ранг данных меньше числа запрошенных осей)."""
    v = [rng.uniform(-1.0, 1.0) for _ in range(dim)]
    v = [x / sum(x * x for x in v) ** 0.5 for x in v]
    for _ in range(PF_ITERS):
        w = [sum(map(mul, v, out[i * dim:(i + 1) * dim])) for i in sample]
        v2 = [0.0] * dim
        for i, wi in zip(sample, w):
            if wi:
                v2 = list(map(add, v2, map(mul, repeat(wi), out[i * dim:(i + 1) * dim])))
        for a in prev:  # дефляция: новая ось ортогональна прежним
            d = sum(map(mul, v2, a))
            if d:
                v2 = list(map(sub, v2, map(mul, repeat(d), a)))
        n = sum(map(mul, v2, v2)) ** 0.5
        if n < 1e-12:
            return None
        v2 = [x / n for x in v2]
        if abs(abs(sum(map(mul, v2, v))) - 1.0) < 1e-9:
            return v2
        v = v2
    return v


def build_prefilter(out: array.array, dim: int, rows: int):
    """Оси главных компонент (метод итераций, stdlib) и построчные проекции.
    Возвращает (оси, по_строкам) или None, если база слишком мала для осей.
    Итерации идут по подвыборке строк: ось — статистическая характеристика базы,
    и пятьсот строк дают те же оси, что десять тысяч, за долю времени. Всё
    детерминировано: фиксированные старты, порядок и число шагов — пересборка
    индекса воспроизводима."""
    k = min(PF_K, dim, rows)
    if k < 2:
        return None
    step = max(1, rows // PF_SAMPLE)
    sample = list(range(0, rows, step))
    axes = []
    for t in range(k):
        a = _power_axis(out, dim, sample, axes, random.Random(41 + t))
        if a is None:
            break
        axes.append(a)
    if not axes:
        return None
    per_row = array.array("f")
    for r in range(rows):
        row = out[r * dim:(r + 1) * dim]
        proj = [sum(map(mul, a, row)) for a in axes]
        norm2 = sum(map(mul, row, row))
        slack = max(1e-6, (dim * 5e-16) ** 0.5) * norm2 ** 0.5
        perp = max(0.0, norm2 - sum(map(mul, proj, proj))) ** 0.5 + slack + 1e-12
        per_row.extend(proj)
        per_row.append(perp)
    return axes, per_row


PF_USEFUL_AT = 0.70        # доля базы, которую предфильтр обязан отсечь, чтобы остаться
PF_MIN_STALE = 64          # меньше кусков — пересборка слоя дороже, чем даст


def prefilter_plan(all_flag: bool, stale: int, gone: int, cards: int,
                   pf_valid: bool) -> str:
    """Что делать с предфильтром на этом прогоне: build, reuse или drop.

    Слой производный: его польза зависит от осей базы, а не от трёх новых векторов.
    Живой замер: `--apply` с тремя устаревшими кусками строил предфильтр 10,15 с, после
    чего `prefilter_pays_off` говорил «кандидатов 100 % базы» — работа выбрасывалась.

    Переиспользовать прежний слой можно ТОЛЬКО когда не изменился ни один вектор и не
    сдвинулась ни одна строка: проекции лежат по номерам строк. Если вектора изменились,
    старые проекции врут, и слой нужно снять (drop), а не пересчитывать на малой
    досборке. Пересчёт (build) — по `--all`, после большой досборки и когда прежнего
    слоя нет, а база уже велика.
    """
    if all_flag or not cards:
        return "build"
    if pf_valid and not stale and not gone:
        return "reuse"
    if (stale + gone) >= max(PF_MIN_STALE, cards // 10):
        return "build"
    return "drop"


def prefilter_pays_off(out: array.array, dim: int, rows: int, pf) -> tuple:
    """Отсекает ли предфильтр хоть что-нибудь на ЭТИХ векторах. → (стоит ли, доля, пояснение).

    Связка карточки — «проекция ± |остаток запроса| × |остаток карточки|». Если оси
    забирают малую часть нормы, остатки велики, связка шире всего разброса близостей — и
    кандидатами остаются все. Такой предфильтр не ускоряет, а замедляет: к полному
    перебору он добавляет свою арифметику и лишнее чтение с диска.

    Именно это и вышло на живой базе: bge-m3 раскладывается по восьми осям всего на 63 %
    нормы, кандидатов оставалось 3156 из 3156, замер дал 0.97×. Заявленные 3.23× меряли
    на синтетике, где данные ложатся по осям куда охотнее.

    Поэтому предфильтр обязан доказать пользу на своих же векторах, а не на чужих. Проба
    берёт вектора самих карточек как запросы: сети для этого не нужно.
    """
    if not pf or rows < 50:
        return False, 1.0, "база мала — перебор дешевле любой подготовки"
    axes, per_row = pf
    k = len(axes)
    probes = [i * max(1, rows // 24) for i in range(min(24, rows))]
    limit = min(40, max(1, rows // 4))
    seen = []
    for r in probes:
        qv = out[r * dim:(r + 1) * dim]
        qproj = [dot(a, qv) for a in axes]
        qperp = max(0.0, sum(x * x for x in qv) - sum(x * x for x in qproj)) ** 0.5
        lower = []
        for i in range(rows):
            base = i * (k + 1)
            pr = sum(qproj[j] * per_row[base + j] for j in range(k))
            lower.append((pr - qperp * per_row[base + k], pr + qperp * per_row[base + k]))
        thr = sorted((lo for lo, _ in lower), reverse=True)[limit - 1]
        seen.append(sum(1 for _, hi in lower if hi >= thr) / rows)
    share = sum(seen) / len(seen)
    if share <= PF_USEFUL_AT:
        return True, share, f"кандидатов {share*100:.0f} % базы"
    return False, share, (f"кандидатов {share*100:.0f} % базы — связки шире разброса "
                          f"близостей, отсекать нечего")


def save_index(model: str, dim: int, cards: dict, out: "array.array", pf) -> None:
    """Индекс на диск: файл v2 (заголовок, оси, вектора, проекции) и json-карта.
    Файлы производные: битые считываются как пустые, пересобираются --apply.

    Каждый файл пишется во временный и подменяется целиком: читатель (MCP-поиск, панель)
    в середине записи видел обрезанный файл. Сначала вектора, потом карта — карта
    называет число строк, и заголовок векторов её сверяет."""
    vectors, index = index_paths()
    os.makedirs(os.path.dirname(vectors), exist_ok=True)
    axes, per_row = pf if pf else ([], array.array("f"))
    flat = [x for a in axes for x in a]
    tmp = vectors + ".tmp"
    with open(tmp, "wb") as f:
        f.write(struct.pack("<4sIIII", BIN_MAGIC, BIN_VER, dim, len(axes), len(cards)))
        if flat:
            f.write(struct.pack(f"<{len(flat)}d", *flat))
        out.tofile(f)
        per_row.tofile(f)
    digest = _digest(tmp)
    replace_file(tmp, vectors)
    tmp = index + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump({"model": model, "dim": dim, "built": TODAY,
                   "cards": cards, "pf": len(axes), "bin": digest},
                  f, ensure_ascii=False, indent=1, sort_keys=True)
    replace_file(tmp, index)


_RERANK_MODEL: dict = {}


def rerank_model(cfg: dict) -> str:
    """Модель реранкера: из настройки либо первая с «rerank» в списке шлюза."""
    r = cfg.get("rerank") or {}
    if r.get("model"):
        return str(r["model"])
    url = str(r.get("url") or "").rstrip("/")
    if not url:
        return ""
    if url in _RERANK_MODEL:
        return _RERANK_MODEL[url]
    model = ""
    st, body, _err, _dt = AG.http_json(url + "/models", None, r.get("key", ""), 10)
    if st == 200 and isinstance(body, dict):
        ids = [str(x.get("id") or "") for x in body.get("data") or [] if isinstance(x, dict)]
        model = next((x for x in ids if "rerank" in x.lower()), "")
    _RERANK_MODEL[url] = model
    return model


def rerank(query: str, docs: list, cfg: dict, limit: int = 20):
    """Переставить документы по релевантности. → [(имя, счёт)] или None.

    `docs` — [(имя, текст)]. Ошибка сети, чужая ручка, пустой ответ — None: поиск
    остаётся прежним, а не падает из-за необязательного слоя.
    """
    r = cfg.get("rerank") or {}
    if not r.get("enabled", True) or len(docs) < 2:
        return None
    url = str(r.get("url") or "").rstrip("/")
    model = rerank_model(cfg)
    if not url or not model:
        return None
    payload = {"model": model, "query": str(query)[:2000],
               "documents": [" ".join(str(text or "").split())[:1800]
                             for _name, text in docs]}
    st, body, _err, _dt = AG.http_json(url + "/rerank", payload, r.get("key", ""), 20)
    if st != 200 or not isinstance(body, dict):
        return None
    rows = []
    for item in body.get("results") or []:
        if not isinstance(item, dict):
            continue
        try:
            idx = int(item.get("index"))
            score = float(item.get("relevance_score"))
        except (TypeError, ValueError):
            continue
        if 0 <= idx < len(docs):
            rows.append((docs[idx][0], score))
    rows.sort(key=lambda x: -x[1])
    return rows[:limit] or None


def search(query: str, cfg: dict, model: str, limit: int = 40, *,
           tracer=None) -> list:
    """[(имя карточки, близость)] по убыванию. Пустой список — индекса нет или он чужой.

    Полный перебор O(карточки × dim) заменён предфильтром: каждая карточка даёт
    нижнюю и верхнюю связки «проекция ± наихудший остаток»; кандидаты — лидеры по
    нижней связке, и набор растёт, пока связка не докажет, что вне него нет карточки,
    способной попасть в топ-`limit`. Точное скалярное считается только по кандидатам,
    и результат совпадает с полным перебором до места в выдаче. Лимит больше числа
    карточек или индекс без предфильтра (старый файл) — обычный полный перебор."""
    idx = load_index()
    if not idx["cards"] or idx.get("model") != model:
        return []
    dim, cards = idx["dim"], idx["cards"]
    vectors = load_vectors(dim, len(cards))
    if len(vectors) < dim * len(cards):
        return []
    if limit < 1:
        return []
    q = embed([query], cfg, model, tracer=tracer)
    if not q:
        return []
    qv = q[0]
    n = len(cards)
    # Внутри ищем по кускам, наружу отдаём карточки: у длинной карточки кусков несколько,
    # и близость её — лучшая из них. Просить у машины ровно `limit` кусков нельзя — они
    # могут оказаться кусками одной карточки; берём с запасом и режем после склейки.
    #
    # Запас берём ТОЛЬКО когда в индексе есть куски. Индекс без них (собран до 1.100.39)
    # ведёт себя ровно как прежде: лишний запас там ничего не находит, зато обесценивает
    # предфильтр — он перестаёт сужать, и поиск скатывается в полный перебор.
    want = min(n, max(limit * 3, limit + 8)) if any(
        PIECE_SEP in k for k in cards) else limit

    def by_card(scored: list) -> list:
        """[(кусок, близость)] → [(карточка, лучшая близость)], без повторов.

        Хвостовому куску — скидка. Без неё у длинной карточки просто больше попыток
        совпасть случайно: восемь кусков — восемь бросков против одного у короткой, и
        выдача кренится в сторону длинных. Голова карточки (заголовок, синонимы, начало
        тела) отвечает за то, о чём карточка вообще, поэтому она без скидки.
        """
        best: dict = {}
        for value, key in scored:
            owner = piece_owner(key)
            if key != owner:
                value *= TAIL_DISCOUNT
            if value > best.get(owner, -2.0):
                best[owner] = value
        rows = sorted(((v, nm) for nm, v in best.items()), reverse=True)
        return [(nm, round(v, 4)) for v, nm in rows[:limit]]

    rows = memoryview(vectors)      # срез без копии: сверка читает вектор на месте

    def full_scan() -> list:
        scored = []
        for name, rec in cards.items():
            off = rec["row"] * dim
            scored.append((dot(qv, rows[off:off + dim]), name))
        scored.sort(reverse=True)
        return by_card(scored)

    pf = load_prefilter(dim, n) if idx.get("pf") else None
    if pf is None or want >= n:
        LAST_SEARCH.update(prefilter=False, candidates=n, total=n)
        return full_scan()
    k, axes, per_row = pf
    qproj = [sum(map(mul, qv, axes[a * dim:(a + 1) * dim])) for a in range(k)]
    qperp = max(0.0, sum(map(mul, qv, qv)) - sum(map(mul, qproj, qproj))) ** 0.5 \
              + max(1e-6, (dim * 5e-16) ** 0.5)
    lower, upper, names = [], [], []
    for name, rec in cards.items():
        base = rec["row"] * (k + 1)
        p = sum(map(mul, qproj, per_row[base:base + k]))
        m = qperp * per_row[base + k] + PF_EPS
        lower.append(p - m)
        upper.append(p + m)
        names.append(name)
    order = sorted(range(n), key=lower.__getitem__, reverse=True)
    cands = [names[i] for i in order[:want]]
    rest = sorted(((upper[i], names[i]) for i in order[want:]), reverse=True)
    exact = {}

    def exact_of(name: str) -> float:
        v = exact.get(name)
        if v is None:
            off = cards[name]["row"] * dim
            v = dot(qv, rows[off:off + dim])
            exact[name] = v
        return v

    pos, rounds = 0, 0
    while len(cands) < n:
        rounds += 1
        thr = sorted((exact_of(nm) for nm in cands), reverse=True)[want - 1]
        grew = 0
        while pos < len(rest) and rest[pos][0] >= thr:
            cands.append(rest[pos][1])
            pos += 1
            grew += 1
        if not grew:
            break
        if rounds >= 64:  # связка на этом запросе слишком широка — берём всех
            cands = names[:]
            break
    scored = sorted(((exact_of(nm), nm) for nm in cands), reverse=True)
    LAST_SEARCH.update(prefilter=True, candidates=len(exact), total=n)
    return by_card(scored)


def main() -> int:
    ap = argparse.ArgumentParser(description="Семантический индекс базы знаний")
    ap.add_argument("--status", action="store_true", help="что в индексе и что устарело")
    ap.add_argument("--apply", action="store_true", help="досчитать недостающие вектора")
    ap.add_argument("--all", action="store_true", help="пересчитать всё заново")
    ap.add_argument("--query", metavar="ТЕКСТ", help="проверить поиск по индексу")
    a = ap.parse_args()
    tracer = _auto_tracer()

    if not os.path.isdir(KB_ROOT):
        print(f"kb_embed: нет {KB_ROOT}/ — запускайте из корня проекта", file=sys.stderr)
        return 1
    cfg = AG.config()
    model = cfg["embed"]["model"]
    texts = card_texts()
    idx = load_index()
    stale = [n for n, t in texts.items()
             if a.all or idx["cards"].get(n, {}).get("hash") != digest(t)]
    gone = [n for n in idx["cards"] if n not in texts]

    print(f"# Семантический индекс — {TODAY}\n")
    ring = AG.embed_ring(cfg)
    where = ring[0]["url"] if ring else "—"
    owners = {piece_owner(k) for k in texts}
    in_idx = {piece_owner(k) for k in idx["cards"]}
    print(f"Карточек в базе: {len(owners)} (кусков {len(texts)}) · в индексе: "
          f"{len(in_idx)} (кусков {len(idx['cards'])}) · модель: {idx.get('model') or '—'}")
    print(f"Считает: {model} на {where}"
          + (f" ({ring[0]['why']})" if ring else "")
          + (f" · запасных в кольце: {len(ring) - 1}" if len(ring) > 1 else ""))
    print(f"Пересчитать: {len(stale)} · выбыло: {len(gone)}")
    pf = load_prefilter(idx["dim"], len(idx["cards"])) if idx["cards"] else None
    print(f"Предфильтр: {pf[0]} осей" if pf else "Предфильтр: — (полный перебор)")

    if a.query:
        hits = search(a.query, cfg, model, tracer=tracer)
        if not hits:
            print("\nИндекса нет или он собран другой моделью — соберите: `kb:embed --apply`")
            return 1
        print(f"\n## Ближайшие по смыслу — «{a.query}»\n")
        for name, score in hits[:15]:
            print(f"- {score:.3f} · {name}")
        return 0

    if not a.apply:
        print("\n(dry-run) Ничего не записано. Досчитать: `kb:embed --apply`")
        return 0
    if not endpoints(cfg):
        print("kb_embed: некуда идти за векторами: у роли эмбеддингов нет бэкендов. "
              "Раздел «Модели» панели → «Эмбеддинги»", file=sys.stderr)
        return 1
    if not stale and not gone:
        print("\n✅ Индекс актуален.")
        return 0

    # Пересборка целиком: индекс — производная, и держать его частями сложнее, чем
    # пересчитать. Считаем только устаревшие, но пишем файл заново, чтобы номера строк
    # не разъезжались с содержимым.
    keep = {n: r for n, r in idx["cards"].items() if n in texts and n not in stale}
    old_dim = idx.get("dim") or 0
    old = load_vectors(old_dim, len(idx["cards"])) if idx["cards"] else array.array("f")
    # Посчитанное до обрыва не выбрасывается. Прогон PRJ-A 29.09.2026: шлюз отвечал
    # медленно, 192 куска из 543 были готовы, а один запрос не уложился в срок — всё
    # посчитанное пропадало, и каждый повтор маршрута начинал заново с тем же исходом.
    fresh = embed([texts[n] for n in stale], cfg, model, partial=True,
                  tracer=tracer) if stale else []
    if stale and not fresh:
        # Код 1, а не 2: шлюз векторов не ответил — это не поломка шага, а связь. Индекс —
        # производная, прежний цел и работает, досчитает следующий `kb:embed`. Код 2
        # маршрут понимает как «команда не отработала» и встаёт: «Обновить базу» PRJ-A
        # 21.09.2026 остановился так на мигнувшем шлюзе — проверка после остановки нашла
        # шлюз живым. На код 1 с признаком обрыва связи маршрут ждёт сеть и повторяет
        # шаг, без признака — идёт дальше.
        print("kb_embed: вектора не получены — индекс не тронут, досчитает следующий "
              "запуск", file=sys.stderr)
        return 1

    dim = len(fresh[0]) if fresh else old_dim
    done = {n: i for i, n in enumerate(stale[:len(fresh)])}
    short = len(fresh) < len(stale)
    out, cards = array.array("f"), {}
    for name in sorted(texts):
        was = idx["cards"].get(name)
        if name in done:
            vec, mark = array.array("f", fresh[done[name]]), digest(texts[name])
        elif was and old_dim == dim and (name in keep or short):
            # Недосчитанная карточка держит прежний вектор с прежним отпечатком: искать по
            # нему можно, а следующий запуск увидит её устаревшей и досчитает.
            off = was["row"] * dim
            vec, mark = old[off:off + dim], (digest(texts[name]) if name in keep else was["hash"])
        else:
            continue            # новой карточки вектора ещё нет — досчитает следующий запуск
        cards[name] = {"hash": mark, "row": len(out) // dim}
        out.extend(vec)

    old_pf = load_prefilter(dim, len(cards)) if idx["cards"] else None
    # Прежний слой годен, только если не сдвинулась ни одна строка: его проекции лежат
    # по номерам строк. Совпало число строк, но карточка выбыла и другая добавилась —
    # номера уже чужие, и такой слой хуже отсутствующего.
    same_rows = (bool(old_pf) and not gone and len(cards) == len(idx["cards"])
                 and all(n in idx["cards"] for n in cards))
    plan = prefilter_plan(a.all, len(stale), len(gone), len(cards), same_rows)
    if plan == "build":
        pf = build_prefilter(out, dim, len(cards))
        # Записываем предфильтр, только если он себя оправдал на этих самых векторах:
        # бесполезный слой не нейтрален — он стоит арифметики и чтения с диска на каждый поиск.
        pays, share, why = prefilter_pays_off(out, dim, len(cards), pf)
        if not pays:
            pf = None
    elif plan == "reuse":
        pf = old_pf
        why = "прежний слой годен: вектора и строки не изменились"
    else:
        # Старые проекции для изменившихся векторов врут; полный перебор честнее и дешевле
        # десяти секунд пересборки, которую всё равно придётся выбросить.
        pf = None
        why = "вектора изменились — слой снят, пересборка на малой досборке не окупается"
    save_index(model, dim, cards, out, pf)
    print(f"\n✅ Индекс собран: карточек {len({piece_owner(k) for k in cards})} "
          f"(кусков {len(cards)}), размерность {dim}, модель {model}"
          + (f" · предфильтр {len(pf[0])} осей ({why})" if pf
             else f" · предфильтр не пригодился: {why}") + ".")
    vectors, index = index_paths()
    print(f"   Файлы: {vectors} и {index} (в git не идут — это производная).")
    if short:
        # Код 1 с обрывом связи в выводе — маршрут переждёт сеть и повторит шаг, а повтор
        # досчитает только остаток.
        print(f"kb_embed: посчитано {len(fresh)} из {len(stale)} — посчитанное в индексе, "
              "остальное досчитает следующий запуск", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())

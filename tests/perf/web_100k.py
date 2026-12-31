#!/usr/bin/env python3
"""web_100k.py — гейт нагрузки web-зеркала (RFC 0020 §6, пакет G).

Запускается отдельно от `tests/run_tests.py` и не входит в CI по умолчанию:

    python3 tests/perf/web_100k.py --profile 1k --oracle g20
    python3 tests/perf/web_100k.py --profile 100k --oracle all

Здесь три вещи, без которых остальные пакеты (U/R/W) не принимаются:

* генератор фикстуры — фиксированный seed, пишет порциями, не материализует дерево
  путей и вложений целиком, считает RSS и контрольные хеши;
* метрики — wall по монотонным часам, пик RSS процесса по платформе, байты вывода;
* оракулы — `g20` проверяет допуск отчёта на положительной геометрии AC-4 и на
  заведомом переполнении, `fixture` измеряет генерацию профиля.

Сырые замеры пишутся в приватный scratch вне checkout и зеркала. Наружу выходит только
обезличенная сводка: `gate_artifact_safe` отбрасывает абсолютные пути, хосты, адреса с
query и любые значения вне фиксированного списка полей.

Сводка fail-closed (B06): `complete` и `rc` выводятся из фактических замеров, а не
выставляются безусловно. Пустой список замеров, отсутствующий или неполный профиль,
неизмеренный wall или пик RSS, неотвергнутый контроль переполнения, отсутствующий
контрольный хеш, неизвестная версия кандидата и незакрытые обязательные этапы
(`sync`, `sync-repeat`, `audit`, `paths`) дают `complete=false` и `rc=2`. Этапы вне этого стенда
допускаются только заверением `--attest` для заранее выбранного `--run-id` (32 hex).
Каждый этап указывает SHA, профиль, контрольный хеш фикстуры, ОС/ФС и замеры.
Файл заверений содержит `schema_version: 1` и `stages`; у каждой записи этапа
также `schema_version: 1`. Пометка `synthetic` допускается только со значением false.
Первый синк и отдельный неизменный повтор подтверждают полноту независимо.
"""
from __future__ import annotations

import argparse
import ctypes
import hashlib
import json
import math
import os
import platform
import re
import shutil
import sys
import tempfile
import time
import uuid
from pathlib import Path

HERE = Path(__file__).resolve().parent
TESTS = HERE.parent
KIT = TESTS.parent
SCRIPTS = KIT / "scripts"

# Профили: страницы и вложений на страницу (RFC 0020 §6: 1k/10k/100k, по пять вложений).
PROFILES = {"1k": (1_000, 5), "10k": (10_000, 5), "100k": (100_000, 5)}

# Геометрия G-20 (RFC 0020 §5): 1 000 корней `p000`…`p999`, по 99 двухсимвольных
# дочерних slug из base36, `https://example.com` без query.
G20_ROOTS = 1_000
G20_WIDTH = 99
G20_HOST = "https://example.com"
BASE36 = "0123456789abcdefghijklmnopqrstuvwxyz"

# Верхняя оценка из RFC для сравнения с фактом без подгонки: 1000×125 + 99000×194 +
# 488895 + 131072.
G20_UPPER_ESTIMATE = 19_950_967

# Контроли допуска отчёта: положительная геометрия и заведомое переполнение (§5).
G20_CONTROLS = (
    {"name": "g20_clean", "query": "", "status": "new", "trusted": False},
    {"name": "g20_overflow", "query": "0123456789abcdef", "status": "kept", "trusted": True},
)

# Этапы, которые этот стенд не исполняет, но без которых сводка не полна (AC-3):
# полный синк, аудит и обход путей. Каждый закрывается отдельным заверением с фактом.
STAGE_LIMITS = {"sync": (7200, 1 << 30), "sync-repeat": (7200, 1 << 30),
                "audit": (120, 500_000_000), "paths": (60, 200_000_000)}
EXTERNAL_STAGES = tuple(STAGE_LIMITS)
ATTESTATION_VERSION = 1

# Страница до 4 КиБ полезного тела, вложение около 1 КиБ (§6).
PAGE_BODY_BYTES = 4 * 1024
ASSET_BYTES = 1024
CHUNK_PAGES = 500

# Допуск отчёта (RFC 0020 §4.2): 100 000 строк и 20 000 000 байт UTF-8 на каждый
# устанавливаемый образ. В b04-integration сериализация отчёта не покрывает
# совместимый счётный интерфейс, поэтому G держит его локально на той же геометрии.
REPORT_ROWS_MAX = 100_000
REPORT_BYTES_MAX = 20_000_000
REPORT_DIGITS = len(str(REPORT_ROWS_MAX))
REPORT_NEXT_MAX = 2048
REPORT_QUERY_MAX = 16


class ReportBudget:
    """Оценка обоих устанавливаемых образов отчёта для оракула G-20."""

    def __init__(self, mirror, *, compact=False, rows_max=None, bytes_max=None, digits=None):
        self.mirror = mirror
        self.compact = compact
        self.rows_max = REPORT_ROWS_MAX if rows_max is None else rows_max
        self.bytes_max = REPORT_BYTES_MAX if bytes_max is None else bytes_max
        self.digits = REPORT_DIGITS if digits is None else digits
        self.columns = mirror.columns
        self.rows = {}
        self.row_total = 0
        self.problem = ""
        self.extra = []
        self._init_cache()

    @staticmethod
    def line_bytes(text) -> int:
        return len(str(text).encode("utf-8")) + 1

    def row_cells(self, rec) -> list:
        query = (rec.get("query") or "-")[:REPORT_QUERY_MAX]
        return [str(rec.get("id", "")), str(rec.get("url", "")), query,
                "yes" if rec.get("trusted") else "no", str(rec.get("depth", "")),
                str(rec.get("parent") or "-"), str(rec.get("rel", "")),
                str(rec.get("status", ""))]

    def data_row(self, cells) -> str:
        if self.compact:
            return "|" + "|".join(cells) + "|"
        return "| " + " | ".join(cells) + " |"

    @staticmethod
    def row_key(rec) -> str:
        return str(rec.get("id") or f"path:{rec.get('rel', '')}")

    def unrepresentable(self, cells) -> bool:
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
        return self.line_bytes(self.data_row(["9" * self.digits, *[str(c) for c in cells]]))

    def _set_row(self, key, nbytes):
        self.row_total += nbytes - self.rows.get(key, 0)
        self.rows[key] = nbytes

    def _drop_row(self, key):
        self.row_total -= self.rows.pop(key, 0)

    def add(self, rec):
        cells = self.row_cells(rec)
        if self.unrepresentable(cells):
            self.problem = self.problem or "report-row-unrepresentable"
        else:
            self._set_row(self.row_key(rec), self.row_bytes(cells))
        return self.check()

    def head_lines(self, count) -> list:
        from aurora_common import TODAY
        return [f"<!-- {self.mirror.banner} -->", f"**Sync Date:** {TODAY}",
                f"**{self.mirror.count_label}:** {count}"]

    def _init_cache(self):
        self._prefix = self.head_lines(0)[:2]
        self._count_label = self.head_lines(0)[2].rsplit(" ", 1)[0] + " "
        n = "9" * self.digits
        wide = "9" * (self.digits + 12)
        self._tail_cont = ["**Continuation:** не подтверждено этим отчётом",
                           f"**Requests:** {n}",
                           f"**Confirmed bytes:** {wide}",
                           f"**Robots bytes:** {wide}",
                           "**Network response:** " + "x" * 8
                           + " · ошибка сетевого ответа: расход байтов неизвестен"]
        self._tail_next = [f"**Next:** {'x' * REPORT_NEXT_MAX}"]
        self._frame = ["", "| " + " | ".join(self.columns) + " |",
                       "|" + "---|" * len(self.columns)]
        self._prefix_bytes = sum(self.line_bytes(x) for x in self._prefix)
        self._frame_bytes = sum(self.line_bytes(x) for x in self._frame)
        self._cont_bytes = sum(self.line_bytes(x) for x in self._tail_cont)
        self._next_bytes = sum(self.line_bytes(x) for x in self._tail_next)

    def head_bytes(self, count) -> int:
        return self._prefix_bytes + self.line_bytes(f"{self._count_label}{count}")

    def continuation_tail(self) -> list:
        return list(self._tail_cont)

    def next_tail(self) -> list:
        return list(self._tail_next)

    def table_frame(self) -> list:
        return list(self._frame)

    def form_bytes(self, tail_bytes, count) -> int:
        return self.head_bytes(count) + self._frame_bytes + tail_bytes + self.row_total

    def forms(self) -> tuple:
        n = len(self.rows)
        return (self.form_bytes(self._cont_bytes, n),
                self.form_bytes(self._next_bytes, n))

    def check(self):
        if len(self.rows) > self.rows_max:
            return "report-too-large"
        if self.rows and self.head_bytes(len(self.rows)) + self._frame_bytes + self._next_bytes + self.row_total > self.bytes_max:
            return "report-too-large"
        return self.problem


# ----------------------------------------------------------------------- метрики
def rss_from_maxrss(peak: int) -> int:
    """`ru_maxrss` в байтах: Linux отдаёт кибибайты, macOS — байты.

    Отрицательное, нецелое или логическое значение — отсутствие метрики (`None`), а не
    подставная оценка: ноль или выдуманное число обязательно видно в сводке как
    неизмеренный замер.
    """
    if not isinstance(peak, int) or isinstance(peak, bool) or peak < 0:
        return None
    if platform.system() == "Linux":
        return peak * 1024
    if platform.system() == "Darwin":
        return peak
    return 0


def windows_peak(handle: int) -> int:
    """PeakWorkingSetSize по ещё открытому дескриптору, в байтах."""
    class Counters(ctypes.Structure):
        _fields_ = [("cb", ctypes.c_uint32), ("faults", ctypes.c_uint32), ("peak", ctypes.c_size_t),
                    ("rest", ctypes.c_size_t * 7)]

    read = ctypes.WinDLL("psapi", use_last_error=True).GetProcessMemoryInfo
    read.argtypes = [ctypes.c_void_p, ctypes.POINTER(Counters), ctypes.c_uint32]
    read.restype = ctypes.c_int
    counters = Counters(cb=ctypes.sizeof(Counters))
    if not read(handle, ctypes.byref(counters), counters.cb):
        raise ctypes.WinError(ctypes.get_last_error())
    return counters.peak


def rss_bytes() -> int:
    """Пик RSS текущего процесса в байтах; неизвестный — `None`, а не ноль.

    На обеих платформах отказ источника (нет `resource`, WinAPI вернул ошибку) — явная
    неполнота замера, а не тихий ноль: сводка обязана это увидеть (AC-5).
    """
    if os.name == "nt":
        try:
            return windows_peak(-1)  # псевдодескриптор GetCurrentProcess()
        except OSError:
            return None
    try:
        import resource
    except ImportError:
        return None
    return rss_from_maxrss(resource.getrusage(resource.RUSAGE_SELF).ru_maxrss)


def free_bytes(path: Path) -> int:
    """Свободные байты тома: до старта и после, чтобы увидеть фактическое занятие.

    Ошибку тома (`OSError`, ENOSPC и прочее) не проглатываем: допуск по диску обязан
    видеть сбой измерения, а не считать его отсутствием (AC-7). Отрицательный или
    логический «ответ» тома — тоже отсутствие измерения: промолчать о нём нельзя,
    поэтому он превращается в `ValueError`, а сводка остаётся неполной.
    """
    free = shutil.disk_usage(path).free
    if not isinstance(free, int) or isinstance(free, bool) or free < 0:
        raise ValueError(f"недопустимое свободное место тома: {free!r}")
    return free


class Meter:
    """Стена часов и пик RSS одного замера."""

    def __init__(self, name: str):
        self.name = name
        self.wall = 0.0
        self.rss = 0
        self.rows = 0
        self.bytes = 0

    def __enter__(self):
        self._start = time.monotonic()
        self._rss = rss_bytes()
        return self

    def __exit__(self, *exc):
        self.wall = round(time.monotonic() - self._start, 3)
        # Оба значения проверяются до максимума: один испорченный источник не должен
        # маскироваться хорошим вторым (AC-5).
        finish = rss_bytes()
        start = self._rss
        self.rss = max(start, finish) if all(map(_measured_rss, (start, finish))) else None
        return False

    def as_dict(self) -> dict:
        return {"name": self.name, "wall_s": self.wall, "rss_peak_bytes": self.rss,
                "rows": self.rows, "bytes": self.bytes}


# ------------------------------------------------------------------ генератор
def slug_pairs() -> list:
    """Двухсимвольные slug в base36: 1 296 значений, берём первые `G20_WIDTH`."""
    return [a + b for a in BASE36 for b in BASE36]


def page_id(url: str) -> str:
    """Тот же id страницы, что считает журнал: sha256 нормализованного конечного URL."""
    if re.fullmatch(r"https://example\.com/[a-z0-9/]+", url):
        return hashlib.sha256(url.encode("utf-8")).hexdigest()
    if str(SCRIPTS) not in sys.path:
        sys.path.insert(0, str(SCRIPTS))
    from web_export import page_id as real_page_id
    return real_page_id(url)


def g20_records(*, query: str = "", status: str = "new", trusted: bool = False):
    """Поток строк геометрии G-20: по одному корню за порцию, дерево не материализуется.

    Каждый корень — отдельно заданный seed (`depth=1`, `width>=99`), как требует §5 для
    чистого синка. Ячейки ASCII: id 64 Б, `Parent` 1/64 Б, `Query` 1 Б, `Trusted` до 3 Б,
    `Depth` 1 Б, `Status` до 12 Б.
    """
    slugs = slug_pairs()[:G20_WIDTH]
    for root_index in range(G20_ROOTS):
        root = f"p{root_index:0{len(str(G20_ROOTS - 1))}d}"
        root_url = f"{G20_HOST}/{root}"
        root_id = page_id(root_url)
        yield {"id": root_id, "url": root_url, "query": query, "trusted": trusted,
               "depth": 1, "parent": "-", "rel": f"{root}/index.md", "status": status}
        for slug in slugs:
            url = f"{root_url}/{slug}"
            yield {"id": page_id(url), "url": url, "query": query, "trusted": trusted,
                   "depth": 2, "parent": root_id,
                   "rel": f"{root}/{slug}/index.md", "status": status}


def volume_format(path: Path) -> str:
    """Проверяем сам том scratch, а не принимаем тип ФС из внешнего отчёта."""
    if os.name == "nt":
        import ctypes as C
        root, fs = C.create_unicode_buffer(32768), C.create_unicode_buffer(32)
        k = C.windll.kernel32
        if (k.GetVolumePathNameW(C.c_wchar_p(str(path.resolve())), root, len(root))
                and k.GetDriveTypeW(root) == 3
                and k.GetVolumeInformationW(root, None, 0, None, None, None, fs, len(fs))):
            return fs.value
    elif sys.platform == "darwin":
        import plistlib
        import subprocess
        try:
            df = subprocess.check_output(["/bin/df", "-P", str(path.resolve())], timeout=10)
            device = df.splitlines()[1].split()[0]
            if re.fullmatch(rb"/dev/disk[0-9]+(?:s[0-9]+)*", device):
                data = subprocess.check_output(["/usr/sbin/diskutil", "info", "-plist", device], timeout=10)
                return plistlib.loads(data).get("FilesystemType", "").upper()
        except (OSError, IndexError, ValueError, subprocess.SubprocessError, plistlib.InvalidFileException):
            pass
    return ""


def profile_pages(profile: str):
    """Поток корней и дочерних страниц по геометрии G-20, без дерева в памяти.

    Имена синтетические и относительные: реальных путей, хостов и query в фикстуре нет.
    """
    pages, assets = PROFILES[profile]
    body = "Я" * (PAGE_BODY_BYTES // 2)
    children = slug_pairs()[:G20_WIDTH]
    for n in range(pages):
        root, child = divmod(n, G20_WIDTH + 1)
        slug = f"p{root:03d}" + (f"/{children[child - 1]}" if child else "")
        yield {"rel": f"{slug}/index.md", "url": f"{G20_HOST}/{slug}",
               "body": body,
               "assets": [f"{slug}/_files/a{i}.bin" for i in range(assets)]}


def generate_fixture(profile: str, scratch: Path) -> dict:
    """Записать фикстуру профиля порциями и вернуть фактические числа с контрольным хешем.

    Генератор не держит в памяти ни список путей, ни содержимое вложений: каждая страница
    пишется сразу после генерации, хеш считается по мере записи. Допуск по тому вынесен
    в `oracle_fixture` до вызова этого генератора (AC-7): при нехватке места запись
    не начинается вовсе.
    """
    root = scratch / "fixture"
    root.mkdir(parents=True, exist_ok=True)
    digest = hashlib.sha256()
    payload = b"\0" * ASSET_BYTES
    with Meter("generate_fixture") as meter:
        for page in profile_pages(profile):
            index = root / page["rel"]
            (index.parent / "_files").mkdir(parents=True)
            data = page["body"].encode("utf-8")
            index.write_bytes(data)
            digest.update(page["rel"].encode("utf-8"))
            digest.update(data)
            for asset in page["assets"]:
                target = root / asset
                target.write_bytes(payload)
                digest.update(asset.encode("utf-8"))
                digest.update(payload)
            meter.rows += 1
            meter.bytes += len(data) + len(page["assets"]) * ASSET_BYTES
    return {**meter.as_dict(), "profile": profile, "assets": meter.rows * PROFILES[profile][1],
            "control_sha256": digest.hexdigest(),
            "files_on_disk": sum(1 for _ in root.rglob("*") if _.is_file())}


# --------------------------------------------------------------------- оракулы
def _g20_case(W, control: dict, compact: bool) -> dict:
    """Один замер допуска: геометрия G-20 в одном формате и одном контроле.

    `fits` считается по факту замера, а не по `budget.problem`: `add` возвращает признак
    перерасхода, а решение об отказе выносит `check`, поэтому `problem` пуст и
    в переполненном случае.
    """
    mirror = W.SiteMirror(str(Path(tempfile.gettempdir()) / "нет-такого-зеркала"))
    mirror.compact = compact
    budget = ReportBudget(mirror, compact=compact)
    refused = ""
    with Meter(f"{control['name']}/{'compact' if compact else 'plain'}") as meter:
        for rec in g20_records(query=control["query"], status=control["status"],
                               trusted=control["trusted"]):
            meter.rows += 1
            refused = budget.add(rec)
            if refused:
                break
        cont, nxt = budget.forms()
        meter.bytes = max(cont, nxt)
    fits = (not refused and not budget.problem
            and len(budget.rows) <= REPORT_ROWS_MAX
            and max(cont, nxt) <= REPORT_BYTES_MAX)
    return {**meter.as_dict(), "format": "compact" if compact else "plain",
            "control": control["name"], "rows_generated": G20_ROOTS * (1 + G20_WIDTH),
            "rows_admitted": len(budget.rows), "form_continuation_bytes": cont,
            "form_next_bytes": nxt, "fits": fits, "reason": budget.problem or refused}


def oracle_g20() -> dict:
    """AC-4 на геометрии G-20: допуск обеих форм в обоих форматах плюс контроль переполнения.

    Порог строгий и не зависит от геометрии (решение владельца `1A`), поэтому результат
    обязан быть измерен, а не подогнан: фактические байты сравниваются с верхней оценкой
    RFC отдельно для каждой формы и каждого формата.
    """
    if str(SCRIPTS) not in sys.path:
        sys.path.insert(0, str(SCRIPTS))
    import web_export as W

    return {"oracle": "g20", "rows_max": REPORT_ROWS_MAX, "bytes_max": REPORT_BYTES_MAX,
            "upper_estimate_bytes": G20_UPPER_ESTIMATE,
            "cases": [_g20_case(W, control, compact) for control in G20_CONTROLS
                      for compact in (False, True)]}


# Запас сверх полезного тела фикстуры: метаданные ФС, округление блоков и каталоги.
# Допуск по диску (AC-7) сравнивает с ним подтверждённый запас тома до любой записи.
FIXTURE_MARGIN_BYTES = 1024 * 1024


class FixtureDiskLow(ValueError):
    """Measured free space is below the fixture admission threshold."""


def fixture_required_bytes(profile: str) -> int:
    """Сколько байт обязан подтвердить том до генерации профиля.

    Число выводится из геометрии профиля (страницы и вложения), а не подбирается под
    результат: порог обязан быть предсказуемым, чтобы граница «ровно хватает / не
    хватает на байт» была проверяемой.
    """
    pages, assets = PROFILES[profile]
    return pages * (PAGE_BODY_BYTES + assets * ASSET_BYTES) + FIXTURE_MARGIN_BYTES


def oracle_fixture(profile: str, scratch: Path) -> dict:
    """Метрики генерации профиля: wall, RSS, байты, число файлов, свободное место тома.

    Допуск по тому (AC-7) выносится ДО генерации и любой записи: том обязан подтвердить
    запас профиля, иначе `ValueError` и ни одного созданного файла.
    """
    volume_path = scratch
    while not volume_path.exists() and volume_path != volume_path.parent:
        volume_path = volume_path.parent
    filesystem = volume_format(volume_path)
    before = free_bytes(volume_path)
    required = fixture_required_bytes(profile)
    if before < required:
        raise FixtureDiskLow(f"disk-low: {before} < {required} bytes")
    scratch.mkdir(mode=0o700, parents=True, exist_ok=True)
    result = generate_fixture(profile, scratch)
    result["volume_free_before_bytes"] = before
    result["volume_free_after_bytes"] = free_bytes(scratch)
    result["filesystem"] = filesystem
    result["oracle"] = "fixture"
    result["profile"] = profile
    return result


# ------------------------------------------------------- приватность сводки
# Наружу выходят только эти поля. Всё остальное остаётся в приватном scratch.
SAFE_FIELDS = {"oracle", "profile", "name", "control", "format", "wall_s", "rss_peak_bytes",
               "rows", "bytes", "rows_max", "bytes_max", "upper_estimate_bytes",
               "rows_generated", "rows_admitted", "form_continuation_bytes", "form_next_bytes", "fits",
               "reason", "assets", "control_sha256", "files_on_disk", "cases",
               "volume_free_before_bytes", "volume_free_after_bytes", "host_class", "filesystem",
               "platform", "candidate_sha", "rc", "complete", "gate_wall_s", "gate_rss_peak_bytes",
               "stages", "defects", "attested"}

# Учебные метки реального пути, хоста и query: сводка с ними не считается безопасной.
UNSAFE_PATTERNS = (
    re.compile(r"(?:^|[\s\"'=:])/Users/|/home/|[A-Za-z]:\\\\", re.M),
    re.compile(r"\bhttps?://(?!(?:a\.test)\b)[a-z0-9.-]+", re.I),
    re.compile(r"[?&]\w+="),
    re.compile(r"\bseed\b|\.env\.aurora|\.aurora/(?:cache|state)", re.I),
    # Запрещённые RFC метки: `models`/`current`, имена раннеров и локальные версии
    # окружения не проходят даже в обезличенном виде — ни в одном поле.
    re.compile(r"\bmodels\b|\bcurrent\b|\brunner\b|\bnode\b|\.venv|python3?\.\d", re.I),
)


# Схема значений: скан ключей и regex по путям не равны проверке значений (B06).
# Поля с фиксированным словарём значений и поля с форматом. Значение вне схемы —
# сводка недопустима: синтетическая метка, имя раннера или «версия» вроде
# `models/current` не должны проходить как обезличенные.
ENUM_FIELDS = {
    "oracle": {"g20", "fixture", "summary"},
    "control": {control["name"] for control in G20_CONTROLS},
    "format": {"compact", "plain"},
    "profile": set(PROFILES),
    "platform": {"Darwin", "Windows"},
    "filesystem": {"APFS", "NTFS", ""},
    "host_class": {"local"},
}
SHA_FIELDS = {"candidate_sha": 40, "control_sha256": 64}

# Имя замера и причины отказа — из закрытых списков: схема по значениям обязана
# отвергать имя вне списка и причину вне фиксированного перечня, а не пропускать их
# как «обезличенные строки» (AC-2, независимое ревью G-r1).
MEASURE_NAMES = {"gate", "generate_fixture"} | {
    f"{control['name']}/{'compact' if compact else 'plain'}"
    for control in G20_CONTROLS for compact in (False, True)
}
DEFECT_REASONS = {
    "stage-missing", "duplicate-oracle", "g20-incomplete", "g20-unmeasured",
    "g20-positive-refused", "g20-rows-short", "g20-overflow-accepted",
    "g20-over-budget", "fixture-incomplete", "fixture-files-short",
    "fixture-unhashed", "fixture-unmeasured", "fixture-volume-unmeasured",
    "fixture-volume-inconsistent", "fixture-disk-low", "gate-unmeasured", "candidate-unknown",
    "summary-unsafe", "incomplete",
} | {f"stage-{stage}-missing" for stage in EXTERNAL_STAGES}
REFUSAL_REASONS = {"report-too-large", "report-read-failed", "report-row-unrepresentable"}


def _schema_ok(node) -> bool:
    """Схема значений: перечислимые поля из фиксированного словаря, хеши — hex нужной длины."""
    if isinstance(node, dict):
        for key, value in node.items():
            if key in ENUM_FIELDS and not isinstance(value, (dict, list)):
                if value not in ENUM_FIELDS[key]:
                    return False
            if key in SHA_FIELDS:
                if not re.fullmatch(f"[0-9a-f]{{{SHA_FIELDS[key]}}}", str(value or "")):
                    return False
            if key in NUMERIC_FIELDS:
                # Строго конечное неотрицательное число и не логическое: `True` — не замер,
                # bool-подкласс int иначе прошёл бы как «положительное значение» (AC-2).
                valid = _nonneg_number if key in {"wall_s", "gate_wall_s"} else _nonneg_int
                if not valid(value):
                    return False
            if key == "name" and value not in MEASURE_NAMES:
                return False
            if key == "defects":
                if isinstance(value, list) and any(reason not in DEFECT_REASONS for reason in value):
                    return False
            if key == "reason" and isinstance(value, str) and value \
                    and value not in REFUSAL_REASONS:
                return False
            if not _schema_ok(value):
                return False
    elif isinstance(node, list):
        return all(_schema_ok(item) for item in node)
    return True


# Поля замера обязаны быть числами: строковая метка вместо замера — не результат.
NUMERIC_FIELDS = {"wall_s", "rss_peak_bytes", "rows", "bytes", "rows_max", "bytes_max",
                  "upper_estimate_bytes", "rows_generated", "rows_admitted",
                  "form_continuation_bytes", "form_next_bytes", "assets", "files_on_disk",
                  "volume_free_before_bytes", "volume_free_after_bytes", "gate_wall_s",
                  "gate_rss_peak_bytes"}


def gate_artifact_safe(summary: dict, allowed=None) -> tuple:
    """Разрешённые поля и значения: вернуть (безопасно, причина).

    Проверяются и ключи, и сериализованное представление: учебная метка реального пути
    или хоста не должна пройти через вложенное значение или экранирование.

    Отдельно проверяется схема значений: перечислимые поля берутся из фиксированного
    словаря, хеши — только нужной длины, поля замера — только числа. Без этого
    синтетическое значение, имя раннера или строковая метка версии проходили как
    обезличенные, и `gate_artifact_safe` не был допуском по значениям.

    `allowed` — набор полей другого гейта того же семейства (например, замера плана):
    правила приватности общие, а список разрешённых полей у каждого стенда свой.
    """
    allowed = SAFE_FIELDS if allowed is None else allowed

    def keys_ok(node) -> bool:
        if isinstance(node, dict):
            return all(key in allowed and keys_ok(value) for key, value in node.items())
        if isinstance(node, list):
            return all(keys_ok(item) for item in node)
        return True

    if not keys_ok(summary):
        return False, "поле вне разрешённого списка"
    if allowed is SAFE_FIELDS and not _schema_ok(summary):
        return False, "значение вне схемы полей"
    text = json.dumps(summary, ensure_ascii=False)
    for pattern in UNSAFE_PATTERNS:
        if pattern.search(text):
            return False, f"значение похоже на реальный путь, хост или query: {pattern.pattern}"
    return True, ""


_CANDIDATE_SHA: list = []


def candidate_sha() -> str:
    """SHA кандидата из git; вне git — пустая строка, а не выдуманное значение.

    Значение кэшируется: оно сверяется с каждым заверением, а вызов `git` внутри
    проверки сводки не должен повторяться и не должен зависеть от того, что рабочий
    каталог сменился в середине прогона.
    """
    if not _CANDIDATE_SHA:
        try:
            import subprocess
            sha = subprocess.run(["git", "-C", str(KIT), "rev-parse", "HEAD"],
                                 capture_output=True, text=True, timeout=20).stdout.strip()
        except Exception:
            sha = ""
        _CANDIDATE_SHA.append(sha.lower())
    return _CANDIDATE_SHA[0]


def _patch_rss(value):
    """Подменить источник RSS на константу: self-test не должен зависеть от платформы.

    На машинах без `resource` (или при отказе WinAPI) реальный источник даёт `None`, и
    честная сводка становится неполной. Здесь проверяется логика полноты, а не доступность
    метрики, поэтому замер подменяется положительной константой.
    """
    import contextlib

    @contextlib.contextmanager
    def _apply():
        original = globals()["rss_bytes"]
        globals()["rss_bytes"] = lambda: value
        try:
            yield
        finally:
            globals()["rss_bytes"] = original

    return _apply()


def _self_attestation(fixture: dict, run_id: str) -> dict:
    """Только положительный контроль самопроверки; CLI никогда не дополняет файл."""
    system = platform.system()
    profile = fixture["profile"]
    pages, count = PROFILES[profile]
    stages = {}
    for stage in EXTERNAL_STAGES:
        row = dict(schema_version=ATTESTATION_VERSION, stage=stage, rc=0,
                   candidate_sha=candidate_sha(), wall_s=1.0,
                   rss_peak_bytes=1024, profile=profile, control_sha256=fixture["control_sha256"],
                   platform=system, filesystem=fixture["filesystem"],
                   run_id=run_id, pages=pages, assets=pages * count, complete=True)
        if stage in ("sync", "sync-repeat"):
            row.update(seed_cycle_complete=True, stop=None, report_run_id=run_id,
                       report_stage=stage, report_pages=pages, report_assets=pages * count,
                       unchanged=stage == "sync-repeat")
        elif stage == "paths":
            row.update(full_site_admitted=True, walk_completed=True, partial=False, unreadable=False, refused="")
        elif stage == "audit":
            row.update(audit_heads=pages, tree_walks=1, control_findings_verified=True)
        stages[stage] = row
    return stages


def summary_defects(results: list, *, stages: dict | None = None, run_id: str = "") -> list:
    """Причины, по которым сводка не полна. Пусто — только при закрытых этапах и факте замеров.

    Признаки независимы друг от друга и не выводятся из `rc`: пустой список замеров,
    отсутствующий или неполный профиль, неизмеренный wall или пик RSS, неотвергнутый
    контроль переполнения, отсутствующий контрольный хеш, неизвестный SHA кандидата и
    незакрытые этапы `sync`, `audit`, `paths` дают отказ. Названия причин — из
    фиксированного списка, поэтому список причин сам проходит проверку значений.
    """
    defects: list = []
    stages = stages or {}
    by_oracle: dict = {}
    for result in results if isinstance(results, list) else []:
        if not isinstance(result, dict) or result.get("oracle") not in {"g20", "fixture"}:
            defects.append("stage-missing")
            continue
        if result["oracle"] in by_oracle:
            defects.append("duplicate-oracle")
        by_oracle.setdefault(result["oracle"], result)
    if not results:
        defects.append("stage-missing")

    if "g20" in by_oracle:
        defects.extend(_g20_defects(by_oracle["g20"]))
    else:
        defects.append("stage-missing")

    if "fixture" in by_oracle:
        defects.extend(_fixture_defects(by_oracle["fixture"]))
    else:
        defects.append("stage-missing")

    for stage in EXTERNAL_STAGES:
        if not stage_closed(stage, stages.get(stage), by_oracle.get("fixture", {}), run_id):
            defects.append(f"stage-{stage}-missing")
    return sorted(set(defects))


def _nonneg_int(value) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and value >= 0


def _nonneg_number(value) -> bool:
    return (isinstance(value, (int, float)) and not isinstance(value, bool)
            and value >= 0 and (isinstance(value, int) or math.isfinite(value)))


def _measured(value) -> bool:
    """Замер обязан быть положительным: ноль — отсутствие метрики, а не результат."""
    return _nonneg_number(value) and value > 0


def _measured_rss(value) -> bool:
    return _nonneg_int(value) and value > 0


def _exact_int(value, expected: int) -> bool:
    return type(value) is int and value == expected


def _g20_defects(oracle: dict) -> list:
    """Допуск G-20: положительная компактная форма прошла, контроль переполнения отвергнут."""
    defects: list = []
    cases = oracle.get("cases")
    if not isinstance(cases, list) or len(cases) != len(G20_CONTROLS) * 2:
        return ["g20-incomplete"]
    rows_max, bytes_max = oracle.get("rows_max"), oracle.get("bytes_max")
    if rows_max != 100_000 or bytes_max != 20_000_000:
        return ["g20-incomplete"]
    controls = {(control["name"], fmt) for control in G20_CONTROLS for fmt in ("compact", "plain")}
    if any(not isinstance(case, dict) for case in cases) or {
            (case.get("control"), case.get("format")) for case in cases} != controls:
        return ["g20-incomplete"]
    for case in cases:
        if not _measured(case.get("wall_s")) or not _measured_rss(case.get("rss_peak_bytes")):
            defects.append("g20-unmeasured")
        positive = case.get("control") == "g20_clean" and case.get("format") == "compact"
        if positive:
            if case.get("fits") is not True:
                defects.append("g20-positive-refused")
            if case.get("rows_admitted") != rows_max or case.get("rows_generated") != rows_max:
                defects.append("g20-rows-short")
            forms = (case.get("form_continuation_bytes"), case.get("form_next_bytes"))
            if not all(_measured(value) for value in forms):
                defects.append("g20-unmeasured")
            elif max(forms) > bytes_max or max(forms) > G20_UPPER_ESTIMATE:
                defects.append("g20-over-budget")
        elif case.get("control") == "g20_overflow" and case.get("fits") is not False:
            # Контроль переполнения обязан отвергаться: иначе порог не проверялся.
            defects.append("g20-overflow-accepted")
    return defects


def _fixture_defects(oracle: dict) -> list:
    """Генерация профиля: полнота чисел, контрольный хеш, фактическое занятие тома."""
    defects: list = []
    profile = oracle.get("profile")
    if profile not in PROFILES:
        return ["fixture-incomplete"]
    pages, assets_per_page = PROFILES[profile]
    if oracle.get("rows") != pages or oracle.get("assets") != pages * assets_per_page:
        defects.append("fixture-incomplete")
    if oracle.get("files_on_disk") != pages * (1 + assets_per_page):
        defects.append("fixture-files-short")
    if not re.fullmatch(r"[0-9a-f]{64}", str(oracle.get("control_sha256") or "")):
        defects.append("fixture-unhashed")
    if not _measured(oracle.get("wall_s")) or not _measured_rss(oracle.get("rss_peak_bytes")):
        defects.append("fixture-unmeasured")
    free_before = oracle.get("volume_free_before_bytes")
    free_after = oracle.get("volume_free_after_bytes")
    if not _nonneg_int(free_before) or not _nonneg_int(free_after):
        # Занятие тома обязано быть измерено до и после: без обоих снимков пик не подтверждён.
        # Равенство снимков допустимо: ФС может отложить выделение блоков или dedup-нуть
        # нули, поэтому отрицательная дельта — признак неполноты, а не нулевая.
        defects.append("fixture-volume-unmeasured")
    elif free_after > free_before:
        # Генерация не может освободить место: снимки перепутаны или том менялся.
        defects.append("fixture-volume-inconsistent")
    elif free_before < fixture_required_bytes(profile):
        defects.append("fixture-disk-low")
    return defects


def stage_closed(stage: str, attestation, fixture: dict, run_id: str) -> bool:
    """Ожидаемый запуск задаёт оператор отдельно, рецепт — текущая генерация, не отчёт."""
    profile = fixture.get("profile")
    if (not _supported_attestation(attestation) or stage not in STAGE_LIMITS or profile not in PROFILES
            or not re.fullmatch("[0-9a-f]{32}", run_id)):
        return False
    system = platform.system()
    fs = {"Darwin": "APFS", "Windows": "NTFS"}.get(system)
    if (not fs or fixture.get("filesystem") != fs or not candidate_sha()
            or not fixture.get("control_sha256")):
        return False
    expected = dict(candidate_sha=candidate_sha(), platform=system, filesystem=fs, run_id=run_id,
                    stage=stage, profile=profile, control_sha256=fixture["control_sha256"])
    if any(attestation.get(key) != value for key, value in expected.items()):
        return False
    pages, count = PROFILES[profile]
    for field, expected_count in (("rc", 0), ("pages", pages), ("assets", pages * count)):
        if not _exact_int(attestation.get(field), expected_count):
            return False
    if attestation.get("complete") is not True or attestation.get("stop") not in (None, ""):
        return False
    wall, rss = attestation.get("wall_s"), attestation.get("rss_peak_bytes")
    wall_limit, rss_limit = STAGE_LIMITS[stage]
    if not (_measured(wall) and wall <= wall_limit and _measured_rss(rss) and rss <= rss_limit):
        return False
    if stage in ("sync", "sync-repeat"):
        return (attestation.get("seed_cycle_complete") is True
                and "stop" in attestation and attestation["stop"] in (None, "")
                and attestation.get("report_run_id") == run_id
                and attestation.get("report_stage") == stage
                and _exact_int(attestation.get("report_pages"), pages)
                and _exact_int(attestation.get("report_assets"), pages * count)
                and (stage != "sync-repeat" or attestation.get("unchanged") is True))
    if stage == "paths":
        return (attestation.get("full_site_admitted") is True and attestation.get("walk_completed") is True
                and attestation.get("partial") is False and attestation.get("unreadable") is False
                and attestation.get("refused") == "")
    return (stage == "audit" and _exact_int(attestation.get("audit_heads"), pages)
            and _exact_int(attestation.get("tree_walks"), 1)
            and attestation.get("control_findings_verified") is True)


def _supported_attestation(data) -> bool:
    return (isinstance(data, dict) and _exact_int(data.get("schema_version"), ATTESTATION_VERSION)
            and data.get("synthetic", False) is False)


def load_attestations(path: str) -> dict:
    """Validate the private envelope before exposing unchanged stage records."""
    if not path:
        return {}
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    if not _supported_attestation(data):
        return {}
    stages = data.get("stages")
    if not isinstance(stages, dict) or not all(map(_supported_attestation, stages.values())):
        return {}
    return stages


def build_summary(results: list, *, stages: dict | None = None, run_id: str = "",
                  gate_wall_s: float = 0.0, gate_rss_peak_bytes: int | None = None) -> dict:
    """Сводка fail-closed: `complete` и `rc` выводятся из фактов, а не выставляются всегда.

    Отдельно проверяется допустимость самой сводки: если она не проходит `gate_artifact_safe`,
    `complete` тоже ложь — приватность и полнота не могут независиметь друг от друга.
    """
    defects = summary_defects(results, stages=stages, run_id=run_id)
    summary = {"oracle": "summary", "platform": platform.system(),
               "host_class": "local",
               "candidate_sha": candidate_sha(), "cases": results,
               "gate_wall_s": gate_wall_s,
               "stages": [stage for stage in EXTERNAL_STAGES
                          if f"stage-{stage}-missing" not in defects],
               "attested": bool(stages)}
    if _measured_rss(gate_rss_peak_bytes):
        summary["gate_rss_peak_bytes"] = gate_rss_peak_bytes
    if not _measured(gate_wall_s) or not _measured_rss(gate_rss_peak_bytes):
        defects = sorted(set(defects) | {"gate-unmeasured"})
    if not summary["candidate_sha"]:
        defects = sorted(set(defects) | {"candidate-unknown"})
    safe, _reason = gate_artifact_safe(summary)
    if not safe:
        defects = sorted(set(defects) | {"summary-unsafe"})
    summary["defects"] = defects
    summary["complete"] = not defects
    summary["rc"] = 0 if not defects else 2
    return summary


def self_test() -> int:
    """Отрицательные контроли приватности и полноты: гейт не обязан проходить на пустом.

    Без этого `gate_artifact_safe` был бы проверен только одним положительным случаем,
    а именно он решает, что можно вынести наружу. Отдельно проверяется, что пустая или
    синтетическая сводка не даёт `complete=True` и `rc=0`.
    """
    planted = ({"oracle": "g20", "reason": "/Users/example/project/update_log.md"},
               {"oracle": "g20", "reason": "https://real-host.example/x"},
               {"oracle": "g20", "reason": "?token=secret"},
               {"oracle": "g20", "raw_stdout": "что-то не из списка полей"},
               {"oracle": "g20", "reason": "models/current"},
               {"oracle": "g20", "name": "models/current"},
               {"oracle": "g20", "python": "runner-1.2.3"},
               {"oracle": "g20", "candidate_sha": "not-a-sha"})
    for bad in planted:
        refused, why = gate_artifact_safe(bad)
        assert not refused, f"пропущено небезопасное значение: {bad} ({why})"

    # Полнота: пустой и синтетический набор замеров не даёт PASS.
    empty = build_summary([])
    assert not empty["complete"] and empty["rc"] == 2, empty
    synthetic = build_summary([{"oracle": "g20", "cases": []}])
    assert not synthetic["complete"] and synthetic["rc"] == 2, synthetic
    run_id = os.urandom(16).hex()
    with tempfile.TemporaryDirectory(prefix="aurora-perf-") as scratch:
        # Замер RSS подменяется положительной константой: self-test обязан проходить и там,
        # где реальный источник недоступен (нет `resource`, WinAPI вернул ошибку) — там он
        # честно даёт `fixture-unmeasured`, а не ложный PASS.
        with _patch_rss(1024 * 1024):
            fixture = oracle_fixture("1k", Path(scratch))
    stages = _self_attestation(fixture, run_id)
    with _patch_rss(1024 * 1024):
        partial = build_summary([fixture], stages=stages, run_id=run_id, gate_wall_s=1.0,
                                gate_rss_peak_bytes=1024 * 1024)
    ok, reason = gate_artifact_safe(partial)
    assert ok, f"своя сводка не прошла проверку: {reason}"
    assert not partial["complete"] and "stage-missing" in partial["defects"], partial

    # Положительный путь полноты: оба оракула, закрытые этапы, измеренный wall гейта.
    with _patch_rss(1024 * 1024):
        full = build_summary([oracle_g20(), fixture], stages=stages, run_id=run_id,
                             gate_wall_s=1.0, gate_rss_peak_bytes=1024 * 1024)
    ok, reason = gate_artifact_safe(full)
    assert ok, f"полная сводка не прошла проверку: {reason}"
    assert full["complete"] and full["rc"] == 0, full["defects"]
    print(f"web_100k: self-test ok, {len(planted)} небезопасных сводок отклонено, "
          f"пустая, синтетическая и неполная сводки не полны, полная сводка полна")
    return 0


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="Гейт нагрузки web-зеркала (RFC 0020 §6)")
    parser.add_argument("--profile", choices=sorted(PROFILES), default="1k")
    parser.add_argument("--oracle", choices=("g20", "fixture", "all"), default="g20")
    parser.add_argument("--scratch", default="", help="приватный каталог вне checkout")
    parser.add_argument("--self-test", action="store_true",
                        help="проверить gate_artifact_safe на положительной и отрицательной сводке")
    parser.add_argument("--attest", default="",
                        help="приватный файл заверений sync, sync-repeat, audit, paths")
    parser.add_argument("--run-id", default="", help="заранее назначенный ID прогона (32 символа hex)")
    args = parser.parse_args(argv)

    if args.self_test:
        return self_test()

    scratch = Path(args.scratch) if args.scratch else Path(tempfile.gettempdir()) / f"aurora-perf-{uuid.uuid4().hex}"

    results = []
    with Meter("gate") as gate:
        if args.oracle in ("g20", "all"):
            results.append(oracle_g20())
        if args.oracle in ("fixture", "all"):
            try:
                results.append(oracle_fixture(args.profile, scratch))
            except FixtureDiskLow as exc:
                print(f"web_100k: fixture incomplete ({exc})", file=sys.stderr)
                return 2
            except (OSError, ValueError) as exc:
                print(f"web_100k: fixture incomplete ({type(exc).__name__})", file=sys.stderr)
                return 2
    summary = build_summary(results, stages=load_attestations(args.attest),
                            run_id=args.run_id, gate_wall_s=gate.wall, gate_rss_peak_bytes=gate.rss)

    scratch.mkdir(mode=0o700, parents=True, exist_ok=True)
    raw = scratch / "measurements.json"
    raw.write_text(json.dumps({"gate": summary, "scratch": str(scratch), "python": platform.python_version(),
                               "run_id": args.run_id},
                              ensure_ascii=False, indent=1), encoding="utf-8")
    safe, reason = gate_artifact_safe(summary)
    if not safe:
        print(f"web_100k: сводка не проходит gate_artifact_safe: {reason}", file=sys.stderr)
        return 2
    print(json.dumps(summary, ensure_ascii=False, indent=1))
    if not summary["complete"]:
        print(f"web_100k: сводка не полна: {', '.join(summary['defects'])}", file=sys.stderr)
        return summary["rc"]
    print(f"web_100k: gate_artifact_safe ok, сводка полна; сырые замеры: {raw.name} "
          f"в приватном scratch")
    return summary["rc"]


if __name__ == "__main__":
    raise SystemExit(main())

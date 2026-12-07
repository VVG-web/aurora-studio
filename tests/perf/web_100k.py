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
(`sync`, `audit`, `paths`) дают `complete=false` и `rc=2`. Этапы вне этого стенда
допускаются только заверением `--attest` с совпадающим SHA кандидата и положительными
фактическими замерами: молча считать PASS без них нельзя.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import platform
import re
import resource
import sys
import tempfile
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
TESTS = HERE.parent
KIT = TESTS.parent
SCRIPTS = KIT / "scripts"

# Профили: страницы и вложений на страницу (RFC 0020 §6: 1k/10k/100k, по пять вложений).
PROFILES = {"1k": (1_000, 5), "10k": (10_000, 5), "100k": (100_000, 5)}

# Геометрия G-20 (RFC 0020 §5): 1 000 корней `p000`…`p999`, по 99 двухсимвольных
# дочерних slug из base36, `https://a.test` без query.
G20_ROOTS = 1_000
G20_WIDTH = 99
G20_HOST = "https://a.test"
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
EXTERNAL_STAGES = ("sync", "audit", "paths")

# Страница до 4 КиБ полезного тела, вложение около 1 КиБ (§6).
PAGE_BODY_BYTES = 4 * 1024
ASSET_BYTES = 1024
CHUNK_PAGES = 500


# ----------------------------------------------------------------------- метрики
def rss_from_maxrss(peak: int) -> int:
    """`ru_maxrss` в байтах: Linux отдаёт кибибайты, macOS — байты, Windows — 0.

    Неизвестное значение возвращает 0, а не подставную оценку: отсутствие метрики должно
    быть видно в сводке.
    """
    if platform.system() == "Linux":
        return int(peak) * 1024
    if platform.system() == "Darwin":
        return int(peak)
    return 0


def rss_bytes() -> int:
    """Пик RSS текущего процесса в байтах."""
    return rss_from_maxrss(resource.getrusage(resource.RUSAGE_SELF).ru_maxrss)


def free_bytes(path: Path) -> int:
    """Свободные байты тома: до старта и после, чтобы увидеть фактическое занятие."""
    return os.statvfs(str(path)).f_bavail * os.statvfs(str(path)).f_frsize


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
        self.rss = max(self._rss, rss_bytes())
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


def profile_pages(profile: str):
    """Поток страниц профиля: `pages` корней по `assets` вложений, порциями без дерева.

    Имена синтетические и относительные: реальных путей, хостов и query в фикстуре нет.
    """
    pages, assets = PROFILES[profile]
    body = "Синтетическое тело страницы. " * (PAGE_BODY_BYTES // 28 + 1)
    for n in range(pages):
        slug = f"s{n:0{len(str(pages - 1))}d}"
        yield {"rel": f"{slug}/index.md", "url": f"{G20_HOST}/{slug}",
               "body": body[:PAGE_BODY_BYTES],
               "assets": [f"{slug}/_files/a{i}.bin" for i in range(assets)]}


def generate_fixture(profile: str, scratch: Path) -> dict:
    """Записать фикстуру профиля порциями и вернуть фактические числа с контрольным хешем.

    Генератор не держит в памяти ни список путей, ни содержимое вложений: каждая страница
    пишется сразу после генерации, хеш считается по мере записи.
    """
    root = scratch / "fixture"
    root.mkdir(parents=True, exist_ok=True)
    digest = hashlib.sha256()
    with Meter("generate_fixture") as meter:
        for page in profile_pages(profile):
            folder = root / page["rel"]
            folder.mkdir(parents=True, exist_ok=True)
            (folder / "index.md").write_text(page["body"], encoding="utf-8")
            digest.update(page["rel"].encode("utf-8"))
            for asset in page["assets"]:
                target = root / asset
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_bytes(b"\0" * ASSET_BYTES)
                digest.update(asset.encode("utf-8"))
            meter.rows += 1
            meter.bytes += len(page["body"]) + len(page["assets"]) * ASSET_BYTES
    return {**meter.as_dict(), "profile": profile, "assets": meter.rows * PROFILES[profile][1],
            "control_sha256": digest.hexdigest(),
            "files_on_disk": sum(1 for _ in root.rglob("*") if _.is_file())}


# --------------------------------------------------------------------- оракулы
def _g20_case(W, control: dict, compact: bool) -> dict:
    """Один замер допуска: геометрия G-20 в одном формате и одном контроле.

    `fits` считается по факту замера, а не по `budget.problem`: `add` возвращает признак
    перерасхода, а решение об отказе выносит `final_check`, поэтому `problem` пуст и
    в переполненном случае.
    """
    mirror = W.SiteMirror(str(Path(tempfile.gettempdir()) / "нет-такого-зеркала"))
    mirror.compact = compact
    budget = W.ReportBudget(mirror, compact=compact)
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
            and len(budget.rows) <= W.REPORT_ROWS_MAX
            and max(cont, nxt) <= W.REPORT_BYTES_MAX)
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

    return {"oracle": "g20", "rows_max": W.REPORT_ROWS_MAX, "bytes_max": W.REPORT_BYTES_MAX,
            "upper_estimate_bytes": G20_UPPER_ESTIMATE,
            "cases": [_g20_case(W, control, compact) for control in G20_CONTROLS
                      for compact in (False, True)]}


def oracle_fixture(profile: str, scratch: Path) -> dict:
    """Метрики генерации профиля: wall, RSS, байты, число файлов, свободное место тома."""
    before = free_bytes(scratch)
    result = generate_fixture(profile, scratch)
    result["volume_free_before_bytes"] = before
    result["volume_free_after_bytes"] = free_bytes(scratch)
    result["oracle"] = "fixture"
    result["profile"] = profile
    return result


# ------------------------------------------------------- приватность сводки
# Наружу выходят только эти поля. Всё остальное остаётся в приватном scratch.
SAFE_FIELDS = {"oracle", "profile", "name", "control", "format", "wall_s", "rss_peak_bytes",
               "rows", "bytes", "rows_max", "bytes_max", "upper_estimate_bytes",
               "rows_generated", "rows_admitted", "form_continuation_bytes", "form_next_bytes", "fits",
               "reason", "assets", "control_sha256", "files_on_disk", "cases",
               "volume_free_before_bytes", "volume_free_after_bytes", "host_class",
               "platform", "python", "candidate_sha", "rc", "complete", "gate_wall_s",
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
    "platform": {"Linux", "Darwin", "Windows"},
    "host_class": {"local"},
}
SHA_FIELDS = {"candidate_sha": 40, "control_sha256": 64}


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
            if key == "python" and not re.fullmatch(r"\d+\.\d+\.\d+(?:[ab]\d+)?", str(value or "")):
                # Только версия интерпретатора: имя раннера или путь к локальному venv
                # — не обезличенная версия, а метка рабочего окружения.
                return False
            if key in NUMERIC_FIELDS and not isinstance(value, (int, float, dict, list)):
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
                  "volume_free_before_bytes", "volume_free_after_bytes", "gate_wall_s"}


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


def _self_attestation() -> dict:
    """Заверения внешних этапов для самопроверки: тот же SHA и положительные замеры.

    Нужны, чтобы `self_test` проверял положительный путь полноты, а не только отказ.
    """
    closed = {"rc": 0, "candidate_sha": candidate_sha(), "wall_s": 1.0, "rss_peak_bytes": 1024}
    return {stage: dict(closed) for stage in EXTERNAL_STAGES}


def summary_defects(results: list, *, stages: dict | None = None) -> list:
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
        if not stage_closed(stages.get(stage)):
            defects.append(f"stage-{stage}-missing")
    return sorted(set(defects))


def _nonneg_int(value) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and value >= 0


def _nonneg_number(value) -> bool:
    return (isinstance(value, (int, float)) and not isinstance(value, bool)
            and value >= 0 and value == value)


def _measured(value) -> bool:
    """Замер обязан быть положительным: ноль — отсутствие метрики, а не результат."""
    return _nonneg_number(value) and value > 0


def _g20_defects(oracle: dict) -> list:
    """Допуск G-20: положительная компактная форма прошла, контроль переполнения отвергнут."""
    defects: list = []
    cases = oracle.get("cases")
    if not isinstance(cases, list) or len(cases) != len(G20_CONTROLS) * 2:
        return ["g20-incomplete"]
    rows_max, bytes_max = oracle.get("rows_max"), oracle.get("bytes_max")
    if not _measured(rows_max) or not _measured(bytes_max):
        defects.append("g20-incomplete")
    for case in cases:
        if not _measured(case.get("wall_s")) or not _measured(case.get("rss_peak_bytes")):
            defects.append("g20-unmeasured")
        positive = case.get("control") == "g20_clean" and case.get("format") == "compact"
        if positive:
            if not case.get("fits"):
                defects.append("g20-positive-refused")
            if case.get("rows_admitted") != case.get("rows_generated"):
                defects.append("g20-rows-short")
            forms = (case.get("form_continuation_bytes"), case.get("form_next_bytes"))
            if not all(_measured(value) for value in forms):
                defects.append("g20-unmeasured")
            elif max(forms) > bytes_max or max(forms) > G20_UPPER_ESTIMATE:
                defects.append("g20-over-budget")
        elif case.get("control") == "g20_overflow" and case.get("fits"):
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
    if not _measured(oracle.get("wall_s")) or not _measured(oracle.get("rss_peak_bytes")):
        defects.append("fixture-unmeasured")
    free_before = oracle.get("volume_free_before_bytes")
    free_after = oracle.get("volume_free_after_bytes")
    if not _measured(free_before) or not _nonneg_int(free_after):
        # Занятие тома обязано быть измерено до и после: без обоих снимков пик не подтверждён.
        # Равенство снимков допустимо: ФС может отложить выделение блоков или dedup-нуть
        # нули, поэтому отрицательная дельта — признак неполноты, а не нулевая.
        defects.append("fixture-volume-unmeasured")
    elif free_after > free_before:
        # Генерация не может освободить место: снимки перепутаны или том менялся.
        defects.append("fixture-volume-inconsistent")
    return defects


def stage_closed(attestation) -> bool:
    """Закрыт ли этап вне этого стенда: только заверением с тем же SHA и положительными числами."""
    if not isinstance(attestation, dict) or attestation.get("rc") != 0:
        return False
    if attestation.get("candidate_sha") != candidate_sha():
        return False
    return all(_measured(attestation.get(field)) for field in ("wall_s", "rss_peak_bytes"))


def load_attestations(path: str) -> dict:
    """Читает заверения внешних этапов из приватного файла; повреждённый файл — пустой словарь."""
    if not path:
        return {}
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    stages = data.get("stages") if isinstance(data, dict) else None
    return stages if isinstance(stages, dict) else {}


def build_summary(results: list, *, stages: dict | None = None, gate_wall_s: float = 0.0) -> dict:
    """Сводка fail-closed: `complete` и `rc` выводятся из фактов, а не выставляются всегда.

    Отдельно проверяется допустимость самой сводки: если она не проходит `gate_artifact_safe`,
    `complete` тоже ложь — приватность и полнота не могут независиметь друг от друга.
    """
    summary = {"oracle": "summary", "platform": platform.system(),
               "python": platform.python_version(), "host_class": "local",
               "candidate_sha": candidate_sha(), "cases": results,
               "gate_wall_s": gate_wall_s,
               "stages": [stage for stage in EXTERNAL_STAGES
                          if stage_closed((stages or {}).get(stage))],
               "attested": bool(stages)}
    defects = summary_defects(results, stages=stages)
    if not _measured(gate_wall_s):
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
    partial = build_summary([oracle_fixture("1k", Path(tempfile.mkdtemp(prefix="aurora-perf-")))],
                            stages=_self_attestation(), gate_wall_s=1.0)
    ok, reason = gate_artifact_safe(partial)
    assert ok, f"своя сводка не прошла проверку: {reason}"
    assert not partial["complete"] and "stage-missing" in partial["defects"], partial

    # Положительный путь полноты: оба оракула, закрытые этапы, измеренный wall гейта.
    full = build_summary([oracle_g20(),
                          oracle_fixture("1k", Path(tempfile.mkdtemp(prefix="aurora-perf-")))],
                         stages=_self_attestation(), gate_wall_s=1.0)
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
                        help="приватный файл заверений этапов sync/audit/paths с фактическими замерами")
    args = parser.parse_args(argv)

    if args.self_test:
        return self_test()

    scratch = Path(args.scratch) if args.scratch else Path(tempfile.mkdtemp(prefix="aurora-perf-"))
    scratch.mkdir(parents=True, exist_ok=True)

    results = []
    with Meter("gate") as gate:
        if args.oracle in ("g20", "all"):
            results.append(oracle_g20())
        if args.oracle in ("fixture", "all"):
            results.append(oracle_fixture(args.profile, scratch))
    summary = build_summary(results, stages=load_attestations(args.attest),
                            gate_wall_s=gate.wall)

    raw = scratch / "measurements.json"
    raw.write_text(json.dumps({"gate": summary, "scratch": str(scratch)},
                              ensure_ascii=False, indent=1), encoding="utf-8")
    safe, reason = gate_artifact_safe(summary)
    print(json.dumps(summary, ensure_ascii=False, indent=1))
    if not safe:
        print(f"web_100k: сводка не проходит gate_artifact_safe: {reason}", file=sys.stderr)
        return 2
    if not summary["complete"]:
        print(f"web_100k: сводка не полна: {', '.join(summary['defects'])}", file=sys.stderr)
        return summary["rc"]
    print(f"web_100k: gate_artifact_safe ok, сводка полна; сырые замеры: {raw.name} "
          f"в приватном scratch")
    return summary["rc"]


if __name__ == "__main__":
    raise SystemExit(main())

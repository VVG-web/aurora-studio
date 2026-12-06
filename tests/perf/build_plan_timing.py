#!/usr/bin/env python3
"""build_plan_timing.py — раздельные замеры холодного и прогретого `build_plan --status`
(решение владельца `2A`, RFC 0020 §6 и AC-2, пакет R).

Запускается отдельно от `tests/run_tests.py` и не входит в CI по умолчанию:

    python3 tests/perf/build_plan_timing.py --profile 1k
    python3 tests/perf/build_plan_timing.py --profile 100k --repeat 3
    python3 tests/perf/build_plan_timing.py --self-test

Решение `2A` требует измерять два бюджета раздельно: начальный прогон на свежем снимке
без прогрева и прогретый после маркированного полного прохода, при этом 60 с — целевой
порог прогретого, а сверка содержимого (`content_checked`) не ослабляется. Стенд и
считает эти два числа, ничего не подгоняя:

* `initial` — первый прогон на отдельном свежем экземпляре проекта, манифеста и учёта
  сбоев на диске ещё нет;
* `warm` — прогон после маркированного полного прохода, когда все web-страницы помечены
  разобранными и каждый файл обязан пройти сверку хеша содержимого.

Отдельно измеряется цена каждого шага прогретого прогона: `web_head_wall_s` — чтения
шапок web-страниц, `content_wall_s` — полные чтения файлов при сверке хеша, `other_wall_s` —
всё остальное. На 100k именно эти два чтения и определяют время, а проверка по mtime или
размеру их бы вообще не сделала. Проверка `content_checked` здесь не декларация, а факт:
содержимое меняется при том же размере и восстановленном mtime, и начальный, и прогретый
прогон обязаны вернуть изменённую страницу в план.

Сырые замеры пишутся в приватный scratch вне checkout и зеркала. Наружу выходит только
обезличенная сводка: правила приватности общие с `web_100k.gate_artifact_safe`, свой
список полей задаёт `SAFE_FIELDS`.
"""
from __future__ import annotations

import argparse
import builtins
import contextlib
import json
import os
import platform
import re
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
TESTS = HERE.parent
KIT = TESTS.parent
SCRIPTS = KIT / "scripts"

if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))   # скрипты движка: `build_plan` импортируется отсюда
import web_100k as G  # noqa: E402 — общие метрики и приватность сводки того же семейства

# Профили: сколько web-страниц в зеркале (RFC 0020 §6: 1k/10k/100k). Вложения в план не
# входят — `sources()` их не берёт, поэтому и стенд их не плодит: он мерит обход плана.
PROFILES = {"1k": 1_000, "10k": 10_000, "100k": 100_000}

# Хост фикстуры — зарезервированный `.test` (RFC 6761): не резолвится и не даёт сети
# появиться. Тот же, что в геометрии G-20 и в тестовых фикстурах web-зеркала.
FIXTURE_HOST = "https://a.test"

# Шапка страницы до 4 КБ: окно, которое читает `is_source_file` (`WEB_HEAD_BYTES`),
# поэтому тело длиннее окна не меняет число разобранных байт, но меняет цену хеша.
PAGE_BODY_BYTES = 4 * 1024
PAGE_ID_HEX = "0123456789abcdef" * 4

# Пороги AC-2: wall прогретого прогона и RSS. 60 с — целевой для прогретого (решение
# `2A`); начальный прогон измеряется и пишется, но порогом не связан.
STATUS_WALL_TARGET_S = 60.0
STATUS_RSS_TARGET_BYTES = 500_000_000

# Скрипт-обёртка вызывается так же, как его зовёт движок: отдельным процессом в корне
# проекта. Только так видно и запуск интерпретатора, и вывод целиком.
BUILD_PLAN = "build_plan.py"

# Учебная метка изменённой страницы: по ней сводка понимает, что проверка содержимого
# сработала. Это не путь и не адрес — метка случая.
CHANGED_MARK = "content-changed"


# ----------------------------------------------------------------------- фикстура
def page_rel(n: int) -> str:
    """Относительный путь страницы: `Sources/Web/s000000/index.md`."""
    return f"Sources/Web/s{n:0{len(str(PROFILES['100k'] - 1))}d}/index.md"


def page_text(n: int) -> str:
    """Шапка web-страницы в том виде, в каком её пишет выгрузка, плюс тело до 4 КиБ."""
    body = "Синтетическое тело страницы. " * (PAGE_BODY_BYTES // 28 + 1)
    return (f'---\ntitle: "Страница {n}"\nsource_kind: web\n'
            f"url: {FIXTURE_HOST}/s{n:06d}\nid: {PAGE_ID_HEX}\nstatus: complete\n---\n\n"
            + body[:PAGE_BODY_BYTES])


# Оценка занятия фикстуры: страница плюс карточка на неё плюс служебные файлы снимка.
# Верхняя, а не точная: стенд отказывает заранее, а не падает посреди записи.
PAGE_ESTIMATE_BYTES = 9_000
CARD_ESTIMATE_BYTES = 400

# Запас тома до старта: фикстура обязана поместиться дважды (второй экземпляр — сам
# снимок проекта со скриптами движка) и оставить место под сводку и временные файлы.
FREE_MARGIN_FACTOR = 2
FREE_MIN_BYTES = 2 * 1024 ** 3


def required_bytes(pages: int) -> int:
    """Верхняя оценка байт, которые стенд попросит у тома для профиля."""
    return pages * (PAGE_ESTIMATE_BYTES + CARD_ESTIMATE_BYTES) * FREE_MARGIN_FACTOR + FREE_MIN_BYTES


# Требования §6 к месту стенда: том занят меньше чем на 90 % и свободными не меньше
# 2×P_est + 20 ГиБ. Замер на томе вне этих границ — факт о этой машине, а не приёмка
# AC-2, поэтому он и помечается отдельно, а не выдаётся за вердикт.
VOLUME_MAX_USED_PCT = 90.0
VOLUME_EXTRA_FREE_BYTES = 20 * 1024 ** 3


def volume_state(scratch: Path, pages: int) -> dict:
    """Занятость и свободное место тома под scratch плюс вывод о соответствии §6.

    `volume_compliant` — не украшение: на томе с занятостью 97 % те же 60 с означают
    другое, чем на выделенном SSD со свободным местом. Разница обязана быть видна в
    сводке, иначе цифру нельзя ни повторить, ни с чем сравнить.
    """
    st = os.statvfs(str(scratch))
    total = st.f_blocks * st.f_frsize
    free = st.f_bavail * st.f_frsize
    used_pct = round(100.0 * (total - free) / total, 1) if total else -1.0
    # Свободных байт нужно 2×P_est + 20 ГиБ, а P_est уже включает двойную фикстуру и
    # минимум. Умножать её на два ещё раз — значит завысить границу вдвое и получить
    # отказ там, где RFC его не требует.
    need = required_bytes(pages) + VOLUME_EXTRA_FREE_BYTES
    return {"volume_free_before_bytes": free,
            "volume_total_bytes": total,
            "volume_used_pct": used_pct,
            "volume_required_free_bytes": need,
            "volume_compliant": free >= need and 0 <= used_pct < VOLUME_MAX_USED_PCT}


def project_scaffold(parent: Path) -> Path:
    """Минимальный проект под `build_plan`: структура, скрипты движка, манифест пуст.

    Собирается по тому же списку каталогов и тем же скриптам, что и каркас тестов, но без
    git и без карточек: стенду нужен обход источников, а не разбор. Каталог создаёт сам
    каркас — дублировать его здесь значило бы размывать, кто отвечает за снимок проекта.
    """
    sys.path.insert(0, str(TESTS))
    from harness import make_project  # noqa: PLC0415 — только для сборки снимка

    return make_project(parent)


@contextlib.contextmanager
def counters():
    """Счётчики web-шапок и полных чтений в процессе замера.

    Шапку web-страницы `build_plan` читает внутри `is_source_file` (окном `WEB_HEAD_BYTES`),
    а не через `head_text`: считать нужно там, где чтение действительно происходит.
    `file_hash` — полное чтение файла, та самая сверка содержимого. Наружу уходят только
    числа: именно удвоение любого из этих счётчиков на web-пути и ловят AC-2 и AC-3.
    """
    if str(SCRIPTS) not in sys.path:
        sys.path.insert(0, str(SCRIPTS))
    import importlib  # noqa: PLC0415
    build_plan = importlib.import_module("build_plan")

    state = {"web_head_reads": 0, "content_reads": 0,
             "web_head_wall_s": 0.0, "content_wall_s": 0.0,
             "open_total": 0, "open_web": 0}
    # `build_plan` импортирует `file_hash` к себе в пространство имён, поэтому подменять
    # нужно именно там, где его зовёт `state()`, а не только в `aurora_common`.
    real_check, real_hash = build_plan.is_source_file, build_plan.file_hash
    real_open = builtins.open

    def counting_open(file, *args, **kw):
        # §6 требует писать, «во сколько проходов» идёт обход. Профилирование показало,
        # что web-страница открывается пять раз: шапка в `is_source_file`, `converted_from:`
        # в `is_machine_copy` (один раз напрямую и ещё раз из `human_twin`, который зовёт
        # то же правило), вся страница в `is_template` и четвёртый раз целиком под хеш.
        # Счётчик называет это числом вместо догадки: именно эти лишние разы стоят большую
        # часть времени вне шапок и хешей.
        state["open_total"] += 1
        name = str(file)
        if name.endswith("index.md") and "Sources/Web" in name:
            state["open_web"] += 1
        return real_open(file, *args, **kw)

    def check(path):
        if str(path).replace("\\", "/").startswith("Sources/Web/"):
            started = time.perf_counter()
            result = real_check(path)
            state["web_head_reads"] += 1
            state["web_head_wall_s"] += time.perf_counter() - started
            return result
        return real_check(path)

    def digest(*args, **kw):
        started = time.perf_counter()
        result = real_hash(*args, **kw)
        state["content_reads"] += 1
        state["content_wall_s"] += time.perf_counter() - started
        return result

    build_plan.is_source_file = check
    build_plan.file_hash = digest
    builtins.open = counting_open
    try:
        yield state
    finally:
        build_plan.is_source_file = real_check
        build_plan.file_hash = real_hash
        builtins.open = real_open


def run_status_in_process(project: Path) -> dict:
    """Один прогон `build_plan --status` в этом процессе: wall, RSS, счётчики, байты вывода.

    В этом режиме доступны счётчики разборов и хешей; RSS считается пиком процесса, а
    процесс общий с генератором, поэтому в сводке режим помечен отдельно.
    """
    import importlib  # noqa: PLC0415
    build_plan = importlib.import_module("build_plan")
    old_cwd, old_argv = os.getcwd(), sys.argv
    out: list = []
    started = time.monotonic()
    rss_before = G.rss_bytes()
    build_plan.print = lambda *a, **kw: out.append(" ".join(str(x) for x in a))
    try:
        sys.argv = [BUILD_PLAN, "--status"]
        os.chdir(project)
        with counters() as state:
            rc = build_plan.main()
    finally:
        del build_plan.print
        sys.argv = old_argv
        os.chdir(old_cwd)
    text = "\n".join(out)
    return {"mode": "in-process", "rss_scope": "process", "rc": rc,
            "wall_s": round(time.monotonic() - started, 3),
            "rss_peak_bytes": max(rss_before, G.rss_bytes()),
            "stdout_bytes": len(text.encode("utf-8")),
            "web_head_reads": state["web_head_reads"], "content_reads": state["content_reads"],
            "web_head_wall_s": round(state["web_head_wall_s"], 3),
            "content_wall_s": round(state["content_wall_s"], 3),
            "open_total": state["open_total"], "open_web": state["open_web"],
            "left": left_count(text), "sources": source_count(text)}


def run_status_subprocess(project: Path) -> dict:
    """Один прогон `build_plan --status` отдельным процессом: wall, пик RSS, байты вывода.

    Так измеряется то, что видит человек: запуск интерпретатора, обход и выгруженный
    вывод. RSS — пик рабочего набора дочернего процесса, а не сумма разновременных пиков.
    """
    started = time.monotonic()
    before = child_peak()
    cp = subprocess.run([sys.executable, str(SCRIPTS / BUILD_PLAN), "--status"],
                        cwd=str(project), capture_output=True, text=True,
                        encoding="utf-8", errors="replace")
    wall = round(time.monotonic() - started, 3)
    peak = max(before, child_peak())
    return {"mode": "subprocess", "rss_scope": "children-cumulative",
            "rc": cp.returncode, "wall_s": wall, "rss_peak_bytes": peak,
            "stdout_bytes": len(cp.stdout.encode("utf-8")),
            "left": left_count(cp.stdout), "sources": source_count(cp.stdout)}


def child_peak() -> int:
    """Пик RSS дочерних процессов по `getrusage(RUSAGE_CHILDREN)`.

    Это накопленный максимум по всем уже дожданным детям: он не уменьшается и потому
    верхняя оценка, а не вклад одного запуска. В сводке область замера помечена отдельно
    (`rss_scope`), поэтому цифра не выдаётся за точную.
    """
    import resource  # noqa: PLC0415
    return G.rss_from_maxrss(resource.getrusage(resource.RUSAGE_CHILDREN).ru_maxrss)


def left_count(status_stdout: str) -> int:
    """Счётчик «осталось» из строки `Источников:`."""
    for line in status_stdout.splitlines():
        if line.startswith("Источников:"):
            return int(line.split("осталось:")[1].split()[0])
    return -1


def source_count(status_stdout: str) -> int:
    """Счётчик «источников» из той же строки."""
    m = re.search(r"Источников: (\d+)", status_stdout)
    return int(m.group(1)) if m else -1


def generate_pages(project: Path, pages: int) -> dict:
    """Записать web-зеркало профиля порциями: дерево путей и тела целиком не держим."""
    site = project / "Sources" / "Web"
    started = time.monotonic()
    rss_before = G.rss_bytes()
    body_bytes = 0
    for n in range(pages):
        folder = (project / page_rel(n)).parent
        folder.mkdir(parents=True, exist_ok=True)
        text = page_text(n)
        (folder / "index.md").write_text(text, encoding="utf-8")
        body_bytes += len(text.encode("utf-8"))
    return {"wall_s": round(time.monotonic() - started, 3),
            "rss_peak_bytes": max(rss_before, G.rss_bytes()),
            "pages": pages, "web_bytes": body_bytes,
            "files_on_disk": sum(1 for _ in site.rglob("*.md"))}


def mark_all_processed(project: Path, pages: int) -> dict:
    """Маркированный полный проход: все web-страницы помечены разобранными.

    Отметка ставится тем же `--done`, что и в работе, и по тому же правилу: отметка
    бывает только там, где в базе видна карточка. Поэтому сначала одна карточка на
    страницу, затем `--done`. Манифест пишется целиком один раз — прогон размечать по
    одной странице значило бы мерить запись манифеста, а не обход.
    """
    sys.path.insert(0, str(SCRIPTS))
    import importlib  # noqa: PLC0415
    build_plan = importlib.import_module("build_plan")
    common = importlib.import_module("aurora_common")
    old_cwd = os.getcwd()
    started = time.monotonic()
    rss_before = G.rss_bytes()
    os.chdir(project)
    try:
        manifest = build_plan.load_manifest()
        manifest.setdefault("sources", {})
        for n in range(pages):
            rel = page_rel(n)
            card = project / "AuroraKnowledgeDB" / "Concepts" / f"page-{n:06d}.md"
            card.parent.mkdir(parents=True, exist_ok=True)
            card.write_text(f'---\ntitle: "Page {n}"\ntype: concept\nsource: "{rel}"\n---\n\n'
                            "# Знание\n\nСинтетическая карточка стенда.\n", encoding="utf-8")
            manifest["sources"][rel] = {"hash": common.file_hash(rel),
                                        "processed": common.TODAY, "cards": 1}
        build_plan.save_manifest(manifest)
    finally:
        os.chdir(old_cwd)
    return {"wall_s": round(time.monotonic() - started, 3),
            "rss_peak_bytes": max(rss_before, G.rss_bytes()), "marked": pages}


def change_one_page(project: Path, pages: int) -> dict:
    """Изменить содержимое одной страницы при том же размере и восстановленном mtime.

    Иначе проверка свелась бы к «файл стал другого размера»: сверка по размеру или mtime
    прошла бы молча, и стенд не отличил бы `content_checked` от подстановки.
    """
    src = project / page_rel(pages - 1)
    stamp = src.stat()
    raw = src.read_bytes()
    changed = raw[:-1] + (b"x" if raw[-1:] != b"x" else b"y")
    assert len(changed) == len(raw), "фикстура обязана менять содержимое без смены размера"
    src.write_bytes(changed)
    os.utime(src, ns=(stamp.st_atime_ns, stamp.st_mtime_ns))
    after = src.stat()
    assert after.st_size == stamp.st_size, "размер обязан остаться прежним"
    assert after.st_mtime_ns == stamp.st_mtime_ns, "mtime обязан быть восстановлен"
    return {"case": CHANGED_MARK, "page_index": pages - 1, "bytes": after.st_size}


def fresh_project(scratch: Path, name: str) -> Path:
    """Отдельный свежий экземпляр проекта: своё зеркало, свой манифест, свой учёт сбоев.

    Каркас создаёт каталог `project` внутри переданной папки, поэтому родителя готовим
    заранее: каждый профиль живёт в своём изолированном снимке.
    """
    parent = scratch / name
    parent.mkdir(parents=True, exist_ok=True)
    return project_scaffold(parent)


def measure_case(scratch: Path, profile: str, repeat: int) -> dict:
    """Один случай: начальный прогон, маркированный проход, прогретый прогон, проверка содержимого."""
    pages = PROFILES[profile]
    # Границу объявления проверяем до записи: прерванная на полпути фикстура — не замер,
    # а испорченный том. Отказ обязан назвать нехватку числом.
    need, have = required_bytes(pages), G.free_bytes(scratch)
    if have < need:
        raise SystemExit(f"build_plan_timing: том не готов к профилю {profile}: нужно не меньше "
                         f"{need} Б свободно, есть {have} Б")
    volume = volume_state(scratch, pages)
    project = fresh_project(scratch, f"plan-{profile}")
    fixture = generate_pages(project, pages)

    initial = run_status_in_process(project)
    # Начальный прогон — на свежем экземпляре проекта и манифеста, но кэш ОС на нём
    # НЕ объявлен холодным: фикстура только что записывалась этим же процессом, а
    # холодность не измерена. §6 прямо запрещает называть её холодной без подтверждения.
    initial["cache_claim"] = "fresh-instance, os-cache-not-verified-cold"
    marking = mark_all_processed(project, pages)
    warm = run_status_in_process(project)

    # Повторы — по неизменной фикстуре и уже отдельными процессами: протокол §6 требует
    # два новых процесса на одной неизменной фикстуре, а не замеры после правки.
    repeats = [run_status_subprocess(project) for _ in range(max(0, repeat))]

    change = change_one_page(project, pages)
    after_change = run_status_in_process(project)
    content_checked = after_change["left"] == 1 and initial["left"] == pages \
        and warm["left"] == 0

    head_reads = warm["web_head_reads"]
    return {"profile": profile, "pages": pages, "fixture": fixture,
            "marking_wall_s": marking["wall_s"],
            "initial": initial, "warm": warm, "after_change": after_change,
            "repeats": repeats,
            "web_head_wall_s": warm["web_head_wall_s"],
            "content_wall_s": warm["content_wall_s"],
            "other_wall_s": round(warm["wall_s"] - warm["web_head_wall_s"]
                                  - warm["content_wall_s"], 3),
            "web_head_reads": head_reads,
            "web_head_reads_per_page": round(head_reads / pages, 3) if pages else 0,
            "content_reads_per_page": round(warm["content_reads"] / pages, 3) if pages else 0,
            "open_web_per_page": round(warm["open_web"] / pages, 3) if pages else 0,
            "open_total_per_page": round(warm["open_total"] / pages, 3) if pages else 0,
            "content_checked": content_checked,
            "changed": change,
            "wall_target_s": STATUS_WALL_TARGET_S,
            "rss_target_bytes": STATUS_RSS_TARGET_BYTES,
            "wall_ok": warm["wall_s"] <= STATUS_WALL_TARGET_S,
            "rss_ok": warm["rss_peak_bytes"] <= STATUS_RSS_TARGET_BYTES,
            "repeat_wall_max_s": max([r["wall_s"] for r in repeats], default=0.0),
            "repeat_rc_ok": all(r["rc"] == 0 and r["left"] == 0 for r in repeats),
            "volume_free_before_bytes": G.free_bytes(scratch),
            "volume_free_after_bytes": G.free_bytes(scratch),
            "volume_required_bytes": need,
            **volume}


# ------------------------------------------------------- приватность сводки
SAFE_FIELDS = {"profile", "pages", "fixture", "wall_s", "rss_peak_bytes",
               "web_bytes", "files_on_disk", "marking_wall_s", "initial", "warm",
               "after_change", "repeats", "web_head_wall_s", "content_wall_s", "other_wall_s",
               "web_head_reads", "content_reads", "web_head_reads_per_page",
               "content_reads_per_page", "open_total", "open_web",
               "open_web_per_page", "open_total_per_page",
               "marked", "cases", "platform", "python", "candidate_sha", "host_class",
               "content_checked", "changed", "case", "page_index", "bytes", "rc",
               "stdout_bytes", "left", "sources", "wall_target_s", "rss_target_bytes",
               "rss_scope", "volume_free_before_bytes", "volume_free_after_bytes",
               "stand", "gate_wall_s", "complete", "repeat_count", "mode", "wall_ok", "rss_ok",
               "repeat_wall_max_s", "repeat_rc_ok", "volume_required_bytes", "cache_claim",
               "volume_total_bytes", "volume_used_pct", "volume_required_free_bytes",
               "volume_compliant", "cleanup", "cleaned", "freed_bytes", "reason"}


def build_summary(cases: list, repeat: int) -> dict:
    return {"stand": "build_plan_timing", "platform": platform.system(),
            "python": platform.python_version(), "host_class": "local",
            "candidate_sha": G.candidate_sha(), "cases": cases,
            "repeat_count": repeat, "complete": True}


def self_test() -> int:
    """Отрицательный контроль приватности и разбор строки счётчика.

    `gate_artifact_safe` решает, что можно вынести наружу, поэтому он обязан быть
    проверен и на отклонении, а не только на своём выводе.
    """
    case = {"profile": "1k", "pages": 1, "wall_s": 0.1, "rss_peak_bytes": 1,
            "initial": {"mode": "in-process", "rss_scope": "process", "rc": 0,
                        "wall_s": 0.1, "rss_peak_bytes": 1,
                        "stdout_bytes": 10, "web_head_reads": 1, "content_reads": 0,
                        "left": 1, "sources": 1},
            "content_checked": True}
    summary = build_summary([case], 0)
    ok, reason = G.gate_artifact_safe(summary, SAFE_FIELDS)
    assert ok, f"своя сводка не прошла проверку: {reason}"
    planted = ({"stand": "build_plan_timing", "reason": "/Users/example/project/index.md"},
               {"stand": "build_plan_timing", "reason": "https://real-host.example/x"},
               {"stand": "build_plan_timing", "reason": "?token=secret"},
               {"stand": "build_plan_timing", "raw_stdout": "что-то не из списка полей"})
    for bad in planted:
        refused, why = G.gate_artifact_safe(bad, SAFE_FIELDS)
        assert not refused, f"пропущено небезопасное значение: {bad} ({why})"
    sample = "# План извлечения — 2026-12-06\n\nИсточников: 1000 · обработано: 0 (0 карточек) · осталось: 1000\n"
    assert source_count(sample) == 1000 and left_count(sample) == 1000, \
        "строка счётчика читается неверно"
    print(f"build_plan_timing: self-test ok, {len(planted)} небезопасные сводки отклонены")
    return 0


def cleanup_fixtures(scratch: Path, profiles: list, keep: bool) -> dict:
    """Убрать тяжёлую фикстуру после замера, оставив сводку.

    Стенд на `100k` пишет около `1,2 ГиБ`; без уборки его же прогон исчерпывает том и
    следующий полный прогон тестов падает с `ENOSPC` (так и случилось 2026-12-06).
    Сырые замеры — маленький JSON, он остаётся: без него цифру не перепроверить.
    """
    if keep:
        return {"cleaned": False, "reason": "--keep"}
    freed = 0
    for profile in profiles:
        target = scratch / f"plan-{profile}"
        if not target.exists():
            continue
        freed += dir_bytes(target)
        shutil.rmtree(target, ignore_errors=True)
    return {"cleaned": True, "freed_bytes": freed}


def dir_bytes(path: Path) -> int:
    """Сколько байт занимает дерево (по файлам, симлинки не считаем дважды)."""
    total = 0
    for dirpath, _dirs, files in os.walk(path):
        for f in files:
            try:
                total += os.lstat(os.path.join(dirpath, f)).st_size
            except OSError:
                pass
    return total


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(
        description="Раздельные замеры холодного и прогретого build_plan --status (RFC 0020, решение 2A)")
    parser.add_argument("--profile", choices=sorted(PROFILES), default="1k")
    parser.add_argument("--all-profiles", action="store_true",
                        help="1k, 10k и 100k одним прогоном")
    parser.add_argument("--repeat", type=int, default=3, metavar="N",
                        help="повторов отдельным процессом после прогревания (по умолчанию 3)")
    parser.add_argument("--scratch", default="", help="приватный каталог вне checkout")
    parser.add_argument("--keep", action="store_true",
                        help="не удалять фикстуру после замера (по умолчанию она убирается)")
    parser.add_argument("--self-test", action="store_true",
                        help="проверить gate_artifact_safe и разбор строки счётчика")
    args = parser.parse_args(argv)

    if args.self_test:
        return self_test()

    scratch = Path(args.scratch) if args.scratch else Path(tempfile.mkdtemp(prefix="aurora-perf-plan-"))
    scratch.mkdir(parents=True, exist_ok=True)

    profiles = sorted(PROFILES) if args.all_profiles else [args.profile]
    cases = []
    with G.Meter("gate") as gate:
        for profile in profiles:
            cases.append(measure_case(scratch, profile, args.repeat))
    summary = build_summary(cases, args.repeat)
    summary["gate_wall_s"] = gate.wall

    raw = scratch / "plan-measurements.json"
    cleanup = cleanup_fixtures(scratch, profiles, args.keep)
    summary["cleanup"] = cleanup
    raw.write_text(json.dumps({"gate": summary, "scratch": str(scratch)},
                              ensure_ascii=False, indent=1), encoding="utf-8")
    safe, reason = G.gate_artifact_safe(summary, SAFE_FIELDS)
    print(json.dumps(summary, ensure_ascii=False, indent=1))
    if not safe:
        print(f"build_plan_timing: сводка не проходит gate_artifact_safe: {reason}",
              file=sys.stderr)
        return 2
    for case in cases:
        if not case["volume_compliant"]:
            print(f"build_plan_timing: профиль {case['profile']} измерен на томе вне границ §6 "
                  f"(занято {case['volume_used_pct']} %, свободно {case['volume_free_before_bytes']} Б "
                  f"при needed {case['volume_required_free_bytes']} Б): это факт об этой машине, "
                  "а не приёмка AC-2", file=sys.stderr)
    failed = [c["profile"] for c in cases
              if not (c["content_checked"] and c["wall_ok"] and c["rss_ok"]
                      and (not c["repeats"] or c["repeat_rc_ok"]))]
    if failed:
        print(f"build_plan_timing: порог AC-2 не выполнен по профилям {failed}", file=sys.stderr)
        return 1
    print(f"build_plan_timing: gate_artifact_safe ok; сырые замеры: {raw.name} в приватном scratch"
          + (f", фикстура убрана ({cleanup.get('freed_bytes', 0)} Б)" if cleanup["cleaned"]
             else ", фикстура оставлена"))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

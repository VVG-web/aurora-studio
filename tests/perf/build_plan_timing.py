#!/usr/bin/env python3
"""Раздельные замеры начального и прогретого `build_plan --status` (RFC 0020 v4, AC-2).

Запускается отдельно от `tests/run_tests.py` и не входит в CI по умолчанию:

    python3 tests/perf/build_plan_timing.py --profile 1k
    python3 tests/perf/build_plan_timing.py --profile 100k --repeat 3
    python3 tests/perf/build_plan_timing.py --self-test

На полном профиле начальный процесс должен уложиться в 360 с, каждый последующий —
в 300 с. Замеры на малых профилях — предварительные, а не замена 100k.

* `initial` — первый отдельный процесс на только что подготовленном зеркале с актуальным
  манифестом, без предварительного `--status`;
* `warm` — новый процесс после полного прохода; разбивка `instrumented` не идёт в зачёт.

Отдельно измеряется цена каждого шага прогретого прогона: `web_head_wall_s` — чтения
шапок web-страниц, `content_wall_s` — полные чтения файлов при сверке хеша, `other_wall_s` —
всё остальное. Заголовок и остаток файла читаются одним потоком. Проверка `content_checked`:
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
import hashlib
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

# Вложения не входят в план, но влияют на время обхода файловой системы.
ASSETS_PER_PAGE = 5
PROFILES = {"1k": 1_000, "10k": 10_000, "100k": 100_000}

# Хост фикстуры — зарезервированный `.test` (RFC 6761): не резолвится и не даёт сети
# появиться. Тот же, что в геометрии G-20 и в тестовых фикстурах web-зеркала.
FIXTURE_HOST = "https://a.test"

# Шапка страницы до 4 КБ: окно, которое читает `_source_head` (`WEB_HEAD_BYTES`),
# поэтому тело длиннее окна не меняет число разобранных байт, но меняет цену хеша.
PAGE_BODY_BYTES = 4 * 1024
PAGE_BODY = "Я" * (PAGE_BODY_BYTES // 2)  # два байта UTF-8 на символ

INITIAL_LIMIT_S = 360
WARM_LIMIT_S = 300
STATUS_RSS_TARGET_BYTES = 500_000_000

# Скрипт-обёртка вызывается так же, как его зовёт движок: отдельным процессом в корне
# проекта. Только так видно и запуск интерпретатора, и вывод целиком.
BUILD_PLAN = "build_plan.py"

# Учебная метка изменённой страницы: по ней сводка понимает, что проверка содержимого
# сработала. Это не путь и не адрес — метка случая.
CHANGED_MARK = "content-changed"


# ----------------------------------------------------------------------- фикстура
def page_rel(n: int) -> str:
    """На каждый корень приходятся 99 дочерних страниц, как в G-20."""
    root, child = divmod(n, 100)
    suffix = f"/{child:02d}" if child else ""
    return f"Sources/Web/p{root:03d}{suffix}/index.md"


def page_text(n: int) -> str:
    """Шапка web-страницы в том виде, в каком её пишет выгрузка, плюс тело до 4 КиБ."""
    slug = page_rel(n).removeprefix("Sources/Web/").removesuffix("/index.md")
    url = f"{FIXTURE_HOST}/{slug}"
    return (f'---\ntitle: "Страница {n}"\nsource_kind: web\n'
            f"url: {url}\nid: {hashlib.sha256(url.encode()).hexdigest()}\nstatus: complete\n---\n\n"
            + PAGE_BODY)


# Оценка занятия фикстуры: страница плюс карточка на неё плюс служебные файлы снимка.
# Верхняя, а не точная: стенд отказывает заранее, а не падает посреди записи.
PAGE_ESTIMATE_BYTES = (2 + ASSETS_PER_PAGE + 2) * 4096  # страница, вложения и две папки
CARD_ESTIMATE_BYTES = 4096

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
    total, _, free = shutil.disk_usage(scratch)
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

    Шапку web-страницы `build_plan` читает внутри `_source_head` (окном `WEB_HEAD_BYTES`),
    а не через `head_text`: считать нужно там, где чтение действительно происходит.
    `_web_digest` дочитывает файл в том же потоке; `file_hash` открывает его отдельно.
    Хеш считается после фильтров, вне времени чтения шапки.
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
    real_check, real_hash = build_plan._source_head, build_plan.file_hash
    real_web_digest = build_plan._web_digest
    real_open = builtins.open

    def counting_open(file, *args, **kw):
        # В число открытий входят прочитанные окна фильтров и полная проверка хеша;
        # повторное открытие после слишком короткого окна тоже считается.
        state["open_total"] += 1
        name = str(file)
        if name.endswith("index.md") and "Sources/Web" in name.replace("\\", "/"):
            state["open_web"] += 1
        return real_open(file, *args, **kw)

    def check(path, **kw):
        if str(path).replace("\\", "/").startswith("Sources/Web/"):
            started = time.perf_counter()
            result = real_check(path, **kw)
            state["web_head_reads"] += 1
            state["web_head_wall_s"] += time.perf_counter() - started
            return result
        return real_check(path, **kw)

    def timed_digest(function):
        def digest(*args, **kw):
            started = time.perf_counter()
            result = function(*args, **kw)
            state["content_reads"] += 1
            state["content_wall_s"] += time.perf_counter() - started
            return result
        return digest

    build_plan._source_head = check
    build_plan.file_hash = timed_digest(real_hash)
    build_plan._web_digest = timed_digest(real_web_digest)
    builtins.open = counting_open
    try:
        yield state
    finally:
        build_plan._source_head = real_check
        build_plan.file_hash = real_hash
        build_plan._web_digest = real_web_digest
        builtins.open = real_open


def _matches_fixture(rows, pages: int, changed: bool) -> bool:
    """Проверяем личности и состояния, а не только число оставшихся страниц."""
    if len(rows) != pages:
        return False
    expected = {page_rel(i) for i in range(pages)}
    edited = page_rel(pages - 1) if changed else None
    for _, path, _, status, cards in rows:
        if path not in expected or cards != 1 or status != ("изменён" if path == edited else "обработан"):
            return False
        expected.remove(path)
    return not expected


def run_status_in_process(project: Path, pages: int, *, changed: bool) -> dict:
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
    source_rows = build_plan._source_rows
    verified = []

    def observe(*args, **kwargs):
        rows = source_rows(*args, **kwargs)
        verified.append(_matches_fixture(rows, pages, changed))
        return rows

    build_plan._source_rows = observe
    build_plan.print = lambda *a, **kw: out.append(" ".join(str(x) for x in a))
    try:
        sys.argv = [BUILD_PLAN, "--status"]
        os.chdir(project)
        with counters() as state:
            rc = build_plan.main()
    finally:
        build_plan._source_rows = source_rows
        del build_plan.print
        sys.argv = old_argv
        os.chdir(old_cwd)
    text = "\n".join(out)
    return {"mode": "in-process", "rss_scope": "process", "rc": rc,
            "rows_checked": verified == [True],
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
    with tempfile.TemporaryFile() as output, tempfile.TemporaryFile() as errors:
        started = time.monotonic()
        with subprocess.Popen([sys.executable, "-X", "utf8", str(SCRIPTS / BUILD_PLAN), "--status"],
                              cwd=project, stdout=output, stderr=errors) as child:
            if os.name == "nt":
                child.wait()
                peak = G.windows_peak(int(child._handle))
            else:
                _, status, usage = os.wait4(child.pid, 0)
                child.returncode = os.waitstatus_to_exitcode(status)
                peak = G.rss_from_maxrss(usage.ru_maxrss)
        wall = time.monotonic() - started
        output.seek(0)
        raw = output.read()
    text = raw.decode("utf-8", "replace")
    return {"mode": "subprocess", "rss_scope": "process",
            "rc": child.returncode, "wall_s": wall, "rss_peak_bytes": peak,
            "processed": _processed_count(text),
            "stdout_bytes": len(raw), "left": left_count(text), "sources": source_count(text)}


def _processed_count(text: str) -> int:
    counts = re.findall(r"^Источников: \d+ · обработано: (\d+) \(\d+ карточек\) · осталось: \d+\r?$", text, re.M)
    return int(counts[0]) if len(counts) == 1 else -1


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
    digest = hashlib.sha256()
    asset = b"\0" * G.ASSET_BYTES
    assets = 0
    for n in range(pages):
        folder = (project / page_rel(n)).parent
        folder.mkdir(parents=True, exist_ok=True)
        data = page_text(n).encode("utf-8")
        (folder / "index.md").write_bytes(data)
        digest.update(page_rel(n).encode())
        digest.update(data)
        body_bytes += len(data)
        attachments = folder / "_files"
        attachments.mkdir()
        for index in range(ASSETS_PER_PAGE):
            name = f"a{index}.bin"
            (attachments / name).write_bytes(asset)
            digest.update(name.encode())
            digest.update(asset)
            assets += 1
    files = sum(len(names) for _, _, names in os.walk(site))
    if files != pages + assets:
        raise ValueError("Неполная или загрязнённая фикстура web-зеркала")
    return {"wall_s": round(time.monotonic() - started, 3),
            "rss_peak_bytes": max(rss_before, G.rss_bytes()),
            "pages": pages, "assets": assets, "web_bytes": body_bytes + assets * len(asset),
            "files_on_disk": files, "control_sha256": digest.hexdigest(),
            "page_body_bytes": len(PAGE_BODY.encode()), "asset_bytes": len(asset)}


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
    changed = raw[:-2] + b"xx"  # заменить целый символ, не портить UTF-8
    if len(changed) != len(raw) or changed == raw:
        raise ValueError("не удалось изменить страницу без изменения размера")
    src.write_bytes(changed)
    os.utime(src, ns=(stamp.st_atime_ns, stamp.st_mtime_ns))
    after = src.stat()
    if after.st_size != stamp.st_size or after.st_mtime_ns != stamp.st_mtime_ns or src.read_bytes() != changed:
        raise ValueError("не подтверждена подмена байтов при прежних размере и mtime")
    return {"case": CHANGED_MARK, "page_index": pages - 1, "bytes": after.st_size}


def fresh_project(scratch: Path, name: str) -> Path:
    """Отдельный свежий экземпляр проекта: своё зеркало, свой манифест, свой учёт сбоев.

    Каркас создаёт каталог `project` внутри переданной папки, поэтому родителя готовим
    заранее: каждый профиль живёт в своём изолированном снимке.
    """
    parent = scratch / name
    parent.mkdir(parents=True, exist_ok=True)
    return project_scaffold(parent)


def _phase_checks(case: dict, repeat: int) -> dict:
    """Считаем по исходным величинам каждой фазы, не доверяем флагам готовности."""
    pages = PROFILES[case["profile"]]
    runs = case["repeats"]
    phases = [(case["initial"], 0), (case["warm"], 0)]
    phases.extend((run, 0) for run in runs)
    phases.extend([(case["after_change"], 1), (case["changed_repeat"], 1)])
    content = (repeat >= 3 and len(runs) == repeat and case["pages"] == pages
               and case["fixture"]["pages"] == pages
               and case["fixture"]["assets"] == ASSETS_PER_PAGE * pages
               and case["fixture"]["files_on_disk"] == (ASSETS_PER_PAGE + 1) * pages
               and case["changed"]["case"] == CHANGED_MARK and case["changed"]["page_index"] == pages - 1
               and all(run["mode"] == "subprocess" and run["rc"] == 0 and run["sources"] == pages
                       and run["left"] == left and run["processed"] == pages - left for run, left in phases)
               and all(run["mode"] == "in-process" and run["rc"] == 0 and run["rows_checked"]
                       and run["sources"] == pages and run["left"] == left
                       and run["open_web"] == run["content_reads"] == run["web_head_reads"] == pages
                       for run, left in ((case["instrumented"], 0), (case["changed_oracle"], 1))))
    wall = all(run.get("mode") == "subprocess" and type(run.get("wall_s")) in (float, int)
               and 0 < run["wall_s"] < float("inf") and
               (case["profile"] != "100k" or run["wall_s"] <= (INITIAL_LIMIT_S if i == 0 else WARM_LIMIT_S))
               for i, (run, _) in enumerate(phases))
    rss = all(run.get("mode") == "subprocess" and type(run.get("rss_peak_bytes")) is int
              and 0 < run["rss_peak_bytes"] <= STATUS_RSS_TARGET_BYTES for run, _ in phases)
    return {"content_checked": content, "wall_ok": wall, "rss_ok": rss}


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

    marking = mark_all_processed(project, pages)
    initial = run_status_subprocess(project)
    # Начальный прогон — на свежем экземпляре проекта и манифеста, но кэш ОС на нём
    # НЕ объявлен холодным: фикстура только что записывалась этим же процессом, а
    # холодность не измерена. §6 прямо запрещает называть её холодной без подтверждения.
    initial["cache_claim"] = "fresh-instance, os-cache-not-verified-cold"
    warm = run_status_subprocess(project)

    # Повторы — по неизменной фикстуре и уже отдельными процессами: протокол §6 требует
    # два новых процесса на одной неизменной фикстуре, а не замеры после правки.
    repeats = [run_status_subprocess(project) for _ in range(repeat)]
    measured = run_status_in_process(project, pages, changed=False)

    change = change_one_page(project, pages)
    after_change = run_status_subprocess(project)
    changed_repeat = run_status_subprocess(project)
    changed_oracle = run_status_in_process(project, pages, changed=True)
    head_reads = measured["web_head_reads"]
    case = {"profile": profile, "pages": pages, "fixture": fixture,
            "marking_wall_s": marking["wall_s"],
            "initial": initial, "warm": warm, "after_change": after_change, "changed_repeat": changed_repeat,
            "instrumented": measured, "changed_oracle": changed_oracle, "repeats": repeats,
            "web_head_wall_s": measured["web_head_wall_s"],
            "content_wall_s": measured["content_wall_s"],
            "other_wall_s": round(measured["wall_s"] - measured["web_head_wall_s"]
                                  - measured["content_wall_s"], 3),
            "web_head_reads": head_reads,
            "web_head_reads_per_page": round(head_reads / pages, 3) if pages else 0,
            "content_reads_per_page": round(measured["content_reads"] / pages, 3) if pages else 0,
            "open_web_per_page": round(measured["open_web"] / pages, 3) if pages else 0,
            "open_total_per_page": round(measured["open_total"] / pages, 3) if pages else 0,
            "changed": change,
            **({"initial_limit_s": INITIAL_LIMIT_S, "wall_target_s": WARM_LIMIT_S} if profile == "100k" else {}),
            "rss_target_bytes": STATUS_RSS_TARGET_BYTES,
            "repeat_wall_max_s": max([r["wall_s"] for r in repeats], default=0.0),
            "volume_free_after_bytes": G.free_bytes(scratch),
            "volume_required_bytes": need,
            **volume}
    case.update(_phase_checks(case, repeat))
    return case


# ------------------------------------------------------- приватность сводки
SAFE_FIELDS = {"profile", "pages", "fixture", "wall_s", "rss_peak_bytes",
               "assets", "page_body_bytes", "asset_bytes", "control_sha256", "changed_repeat",
               "web_bytes", "files_on_disk", "marking_wall_s", "initial", "warm",
               "after_change", "repeats", "web_head_wall_s", "content_wall_s", "other_wall_s",
               "web_head_reads", "content_reads", "web_head_reads_per_page",
               "content_reads_per_page", "open_total", "open_web",
               "open_web_per_page", "open_total_per_page",
               "marked", "cases", "platform", "candidate_sha", "host_class",
               "content_checked", "changed", "case", "page_index", "bytes", "rc",
               "stdout_bytes", "left", "sources", "wall_target_s", "rss_target_bytes",
               "rss_scope", "volume_free_before_bytes", "volume_free_after_bytes",
               "stand", "gate_wall_s", "complete", "repeat_count", "mode", "wall_ok", "rss_ok",
               "repeat_wall_max_s", "initial_limit_s", "volume_required_bytes", "cache_claim",
               "instrumented", "changed_oracle", "rows_checked", "processed",
               "volume_total_bytes", "volume_used_pct", "volume_required_free_bytes",
               "volume_compliant", "cleanup", "cleaned", "freed_bytes", "reason"}


def build_summary(cases: list, repeat: int) -> dict:
    sha = G.candidate_sha()
    complete = bool(sha and cases) and all(
        case.get("volume_compliant") and all(_phase_checks(case, repeat).values())
        for case in cases)
    return {"stand": "build_plan_timing", "platform": platform.system(),
            "host_class": "local", "candidate_sha": sha, "cases": cases,
            "repeat_count": repeat, "complete": complete}


def self_test() -> int:
    """Отрицательный контроль приватности и разбор строки счётчика.

    `gate_artifact_safe` решает, что можно вынести наружу, поэтому он обязан быть
    проверен и на отклонении, а не только на своём выводе.
    """
    pages = PROFILES["100k"]
    process = dict(mode="subprocess", wall_s=300, rss_peak_bytes=500_000_000,
                   rc=0, sources=pages, processed=pages, left=0)
    changed = dict(process, processed=pages - 1, left=1)
    oracle = dict(mode="in-process", rows_checked=True, rc=0, sources=pages, left=0,
                  open_web=pages, content_reads=pages, web_head_reads=pages)
    case = dict(profile="100k", pages=pages, fixture=dict(pages=pages, assets=500_000, files_on_disk=600_000),
                initial=dict(process, wall_s=360), warm=process, repeats=[process] * 3,
                changed=dict(case=CHANGED_MARK, page_index=pages - 1), after_change=changed,
                changed_repeat=changed, instrumented=oracle, changed_oracle=dict(oracle, left=1))
    assert all(_phase_checks(case, 3).values())
    for phase in ("initial", "warm", "after_change", "changed_repeat"):
        late = dict(case[phase], wall_s=case[phase]["wall_s"] + 0.000001)
        assert not _phase_checks({**case, phase: late}, 3)["wall_ok"]
        heavy = dict(case[phase], rss_peak_bytes=500_000_001)
        assert not _phase_checks({**case, phase: heavy}, 3)["rss_ok"]
    late = dict(process, wall_s=300.000001)
    assert not _phase_checks(dict(case, repeats=[process, late, process]), 3)["wall_ok"]
    assert not _phase_checks(dict(case, repeats=[process] * 2), 3)["content_checked"]
    assert not any(_phase_checks(dict(case, warm=oracle), 3).values())
    assert not _phase_checks(dict(case, warm=dict(process, wall_s=None)), 3)["wall_ok"]
    assert not _phase_checks(dict(case, initial=dict(process, rss_peak_bytes=None)), 3)["rss_ok"]
    assert not _phase_checks(dict(case, changed_repeat=process), 3)["content_checked"]
    rows = [("", page_rel(0), 1, "обработан", 1), ("", page_rel(1), 1, "изменён", 1)]
    assert _matches_fixture(rows, 2, True)
    assert not _matches_fixture([rows[0], rows[0]], 2, False)
    assert not _matches_fixture([("", page_rel(0), 1, "изменён", 1),
                                 ("", page_rel(1), 1, "обработан", 1)], 2, True)
    summary = build_summary([case], 3)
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
    assert _processed_count(sample) == _processed_count(sample.replace("\n", "\r\n")) == 0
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
        description="Раздельные замеры начального и прогретого build_plan --status (RFC 0020 v4)")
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
    if args.repeat < 3:
        parser.error("для стенда нужны минимум три повтора")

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
    raw.write_text(json.dumps({"gate": summary, "scratch": str(scratch), "python": platform.python_version()},
                              ensure_ascii=False, indent=1), encoding="utf-8")
    safe, reason = G.gate_artifact_safe(summary, SAFE_FIELDS)
    if not safe:
        print(f"build_plan_timing: сводка не проходит gate_artifact_safe: {reason}",
              file=sys.stderr)
        return 2
    print(json.dumps(summary, ensure_ascii=False, indent=1))
    for case in cases:
        if not case["volume_compliant"]:
            print(f"build_plan_timing: профиль {case['profile']} измерен на томе вне границ §6 "
                  f"(занято {case['volume_used_pct']} %, свободно {case['volume_free_before_bytes']} Б "
                  f"при needed {case['volume_required_free_bytes']} Б): это факт об этой машине, "
                  "а не приёмка AC-2", file=sys.stderr)
    if not summary["complete"]:
        print("build_plan_timing: нет полного подтверждения для выбранных профилей", file=sys.stderr)
        return 1
    print(f"build_plan_timing: gate_artifact_safe ok; сырые замеры: {raw.name} в приватном scratch"
          + (f", фикстура убрана ({cleanup.get('freed_bytes', 0)} Б)" if cleanup["cleaned"]
             else ", фикстура оставлена"))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

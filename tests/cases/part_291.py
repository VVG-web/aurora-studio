"""Проверки движка Aurora, часть 291: чтение web-плана на 100k (RFC 0020 §4.1/§4.3, AC-2).

Здесь два обязательства пакета R. Первое: `build_plan --status` обязан заметить изменённое
содержимое, даже когда размер тот же, а mtime восстановлен, — и начальный, и прогретый
запуск не возвращают старый `processed`. Второе: связанный аудит web-дерева делает один
полный обход и не разбирает шапку `index.md` повторно.
"""
from __future__ import annotations

import os
import time
from pathlib import Path

from harness import card, make_project, run, test


def _source(root: Path, body: str) -> Path:
    src = root / "Sources/Confluence/Документ.md"
    src.parent.mkdir(parents=True, exist_ok=True)
    src.write_text('---\ntitle: "Документ"\npage_id: 1\n---\n\n' + body, encoding="utf-8")
    return src


def _left(status_stdout: str) -> int:
    """Счётчик «осталось» из `build_plan --status`."""
    for line in status_stdout.splitlines():
        if line.startswith("Источников:"):
            return int(line.split("осталось:")[1].split()[0])
    raise AssertionError(f"в выводе нет строки счётчика:\n{status_stdout[:400]}")


@test
def test_build_plan_notices_same_size_content_change(tmp: Path):
    """AC-2: изменённое содержимое при том же размере и восстановленном mtime — не `processed`.

    Проверка по mtime или размеру дала бы ложный «обработан»: файл менялся, а план
    назвал бы его прежним, и база молча осталась бы со старыми карточками.
    """
    root = make_project(tmp)
    body = "x" * 400                       # ASCII: длина строк равна числу байт
    src = _source(root, body)
    card(root, "Concepts/Из-документа.md", "знание",
         source='"Sources/Confluence/Документ.md"')
    assert run("build_plan.py", "--done", "Sources/Confluence/Документ.md",
               "--cards", "1", cwd=root).returncode == 0
    assert _left(run("build_plan.py", "--status", cwd=root).stdout) == 0, \
        "разобранный источник обязан считаться обработанным"

    stamp = src.stat()
    changed = "x" * 399 + "y"             # ровно то же число байт
    assert len(changed) == len(body)
    src.write_text('---\ntitle: "Документ"\npage_id: 1\n---\n\n' + changed, encoding="utf-8")
    os.utime(src, ns=(stamp.st_atime_ns, stamp.st_mtime_ns))
    after = src.stat()
    assert after.st_size == stamp.st_size, "фикстура обязана менять содержимое без смены размера"
    assert after.st_mtime_ns == stamp.st_mtime_ns, "фикстура обязана восстановить mtime"

    assert _left(run("build_plan.py", "--status", cwd=root).stdout) == 1, \
        "изменённое содержимое при том же размере и mtime не вернулось в план"


@test
def test_build_plan_cache_warm_and_cold_agree(tmp: Path):
    """AC-2: прогретый запуск после полного прохода не возвращает старый `processed`.

    Кэш ОС здесь не измеряется и не называется холодным: проверяется, что повтор на
    неизменной фикстуре и запуск после изменения дают одинаковый смысл.
    """
    root = make_project(tmp)
    src = _source(root, "x" * 400)
    card(root, "Concepts/Из-документа.md", "знание",
         source='"Sources/Confluence/Документ.md"')
    run("build_plan.py", "--done", "Sources/Confluence/Документ.md", "--cards", "1", cwd=root)

    cold = _left(run("build_plan.py", "--status", cwd=root).stdout)
    warm = _left(run("build_plan.py", "--status", cwd=root).stdout)
    assert cold == warm == 0, (cold, warm)

    stamp = src.stat()
    src.write_text('---\ntitle: "Документ"\npage_id: 1\n---\n\n' + "y" * 400, encoding="utf-8")
    os.utime(src, ns=(stamp.st_atime_ns, stamp.st_mtime_ns))
    assert _left(run("build_plan.py", "--status", cwd=root).stdout) == 1, \
        "прогретый запуск вернул старый `processed` для изменённого файла"


@test
def test_build_plan_status_counts_web_pages_once(tmp: Path):
    """AC-2/AC-3: обход web-дерева делает один разбор шапки на файл и укладывается в порог.

    Считается in-process: `sources()` и есть тот обход, который на 100k файлов удваивается
    от второго разбора шапки. Порог wall берётся из AC-2 (≤60 с на прогон) на малом
    профиле: он ловит нелинейный обход, а не подменяет полный замер на 100k.
    """
    import importlib
    import sys
    from harness import SCRIPTS

    if str(SCRIPTS) not in sys.path:
        sys.path.insert(0, str(SCRIPTS))
    build_plan = importlib.import_module("build_plan")

    root = make_project(tmp)
    pages = 300
    site = root / "Sources/Web"
    for n in range(pages):
        folder = site / f"s{n:04d}"
        folder.mkdir(parents=True, exist_ok=True)
        (folder / "index.md").write_text(
            f'---\ntitle: "Страница {n}"\nsource_kind: web\n'
            f'url: https://a.test/s{n:04d}\n'
            "id: 0123456789abcdef0123456789abcdef0123456789abcdef0123456789abcdef\n"
            "status: complete\n---\n\n" + "Тело страницы. " * 20 + "\n", encoding="utf-8")

    old_cwd = os.getcwd()
    os.chdir(root)
    head_parses: list = []
    real_check = build_plan.is_source_file

    def counting(path):
        if str(path).replace("\\", "/").startswith("Sources/Web/"):
            head_parses.append(str(path))     # ровно здесь читается шапка web-файла
        return real_check(path)

    build_plan.is_source_file = counting
    try:
        started = time.monotonic()
        rows = build_plan.sources()
        wall = time.monotonic() - started
    finally:
        build_plan.is_source_file = real_check
        os.chdir(old_cwd)

    web_rows = [r for r in rows if r[1].replace("\\", "/").startswith("Sources/Web/")]
    assert len(web_rows) == pages, f"web-страниц в плане {len(web_rows)}, а не {pages}"
    # AC-3: не больше одного разбора шапки на web-файл за обход. Ровно `pages` значит
    # линейный обход; удвоение здесь и есть второй разбор, который на 100k удваивает время.
    assert len(head_parses) == pages, \
        f"шапок web-файлов разобрано {len(head_parses)} на {pages} — обход не один"
    assert wall < 60, f"обход {pages} web-файлов занял {wall:.1f} с"


@test
def test_sync_audit_reads_each_web_file_once(tmp: Path):
    """AC-3: связанный аудит web-дерева делает один обход и читает шапку файла один раз.

    Аудит обязан собрать страницы, проверить шапки на подлог и сверить журнал. Если
    шапка читается второй раз или дерево обходится дважды, на 100k страниц время
    удваивается. Считаем `head_text` (он и читает файл) и `os.walk`.
    """
    import importlib
    import sys
    from harness import SCRIPTS

    for path in (str(SCRIPTS),):
        if path not in sys.path:
            sys.path.insert(0, path)
    audit = importlib.import_module("sync_audit")
    common = importlib.import_module("aurora_common")

    root = make_project(tmp)
    site = root / "Sources/Web"
    pages = 80
    for n in range(pages):
        folder = site / f"s{n:04d}"
        folder.mkdir(parents=True, exist_ok=True)
        (folder / "index.md").write_text(
            f'---\ntitle: "Страница {n}"\nsource_kind: web\nurl: https://a.test/s{n:04d}\n'
            "id: " + f"{n:064x}" + "\nstatus: complete\n---\n\n" + "Тело страницы. " * 20 + "\n",
            encoding="utf-8")
    # Подделка в одном файле: поле записано дважды — аудит обязан её заметить и из одного чтения.
    forged = site / "s0001" / "index.md"
    forged.write_text(
        '---\ntitle: "Страница 1"\nsource_kind: web\nurl: https://a.test/s0001\n'
        'title: "Заголовок прежней страницы\nза пределами строки"\n'
        "id: " + f"{1:064x}" + "\nstatus: complete\n---\n\nТело.\n",
        encoding="utf-8")
    (site / "update_log.md").write_text(
        "<!-- баннер -->\n**Sync Date:** 2026-01-01\n**Pages:** 1\n\n"
        "| # | ID | URL | Query | Trusted | Depth | Parent | Local Path | Status |\n"
        "|---|---|---|---|---|---|---|---|---|\n"
        f"| 1 | {'0' * 64} | https://a.test/s0000 | - | no | 1 | - | s0000/index.md | new |\n",
        encoding="utf-8")

    reads: list = []
    walks: list = []
    real_head_text = common.head_text
    real_walk = audit.os.walk

    def counting(path, *args, **kwargs):
        reads.append(os.path.realpath(str(path)))
        return real_head_text(path, *args, **kwargs)

    def walking(*args, **kwargs):
        walks.append(args[0])
        return real_walk(*args, **kwargs)

    audit.head_text = counting
    common.head_text = counting
    audit.os.walk = walking
    try:
        out, stats = [], {}
        src = {"id": "site", "kind": "site", "path": str(site), "state": "update_log.md",
               "command": "sync:web"}
        problems = audit.audit_site(src, 14, out, stats)
    finally:
        audit.head_text = real_head_text
        common.head_text = real_head_text
        audit.os.walk = real_walk

    index_reads = [p for p in reads if p.endswith("/index.md")]
    assert len(index_reads) <= pages, \
        f"web-файлов прочитано {len(index_reads)} на {pages} — чтение не одно"
    assert len(walks) == 1, f"web-дерево обойдено {len(walks)} раз — обход не один"
    # Единственное чтение не должно спрятать подлог: `trusted` в веб-зеркале замечен.
    assert stats["site"].get("dup_head") == 1, \
        f"подделка в шапке не найдена из одного чтения: {stats.get('site')}"
    assert problems >= 1, "аудит не посчитал подозрительную шапку проблемой"


@test
def test_web_304_is_not_offered_when_the_file_is_gone(tmp: Path):
    """AC-3: `304` с отсутствующим файлом не означает успех — сервера не о чём спрашивать.

    Страница считается неизменной только если её есть чем спросить (`etag`/`modified`)
    И файл зеркала лежит на месте. Если файл пропал, а валидатор в кэше остался,
    допуск условного запроса дал бы «не менялась (304)» по несуществующему зеркалу:
    страница числилась бы обработанной, а текста в зеркале не было бы.
    """
    import datetime
    import web_export as W

    today = datetime.date.today().isoformat()
    fresh = (datetime.date.today() - datetime.timedelta(days=1)).isoformat()
    stale = (datetime.date.today() - datetime.timedelta(days=30)).isoformat()
    out = tmp / "web"
    (out / "s").mkdir(parents=True)
    (out / "s" / "index.md").write_text("---\ntitle: S\n---\n\nтело\n", encoding="utf-8")
    entry = {"conv": W.CONVERTER, "etag": "v1", "at": fresh,
             "rel": "s/index.md", "seed": "https://a.test/"}
    ok = lambda **over: W.cache_usable({**entry, **over}, str(out), False,
                                        "https://a.test/", False, today)
    # зеркало на месте и есть валидатор — спросить можно
    assert ok() is True
    # файл пропал: условный запрос запрещён, страница пойдёт полной загрузкой
    assert ok(rel="s/gone.md") is False, "отсутствующий файл не должен пускать в 304"
    # нечем спросить сервер
    assert ok(etag="", modified="") is False
    # запись старше недели: доверять ей нельзя, даже если файл на месте
    assert ok(at=stale) is False
    # сменился конвертер, настройка страницы или seed — прежний разбор недействителен
    assert ok(conv=W.CONVERTER + 1) is False
    assert W.cache_usable(entry, str(out), False, "https://a.test/other",
                           False, today) is False, "смена seed не отменила допуск"
    assert W.cache_usable(entry, str(out), True, "https://a.test/", False, today) is False, \
        "смена доверия не отменила допуск"

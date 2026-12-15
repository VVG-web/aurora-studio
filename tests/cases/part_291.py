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
    real_check = build_plan._source_head

    def counting(path, **kwargs):
        if str(path).replace("\\", "/").startswith("Sources/Web/"):
            head_parses.append(str(path))     # ровно здесь читается шапка web-файла
        return real_check(path, **kwargs)

    build_plan._source_head = counting
    try:
        started = time.monotonic()
        rows = build_plan.sources()
        wall = time.monotonic() - started
    finally:
        build_plan._source_head = real_check
        os.chdir(old_cwd)

    web_rows = [r for r in rows if r[1].replace("\\", "/").startswith("Sources/Web/")]
    assert len(web_rows) == pages, f"web-страниц в плане {len(web_rows)}, а не {pages}"
    # AC-3: не больше одного разбора шапки на web-файл за обход. Ровно `pages` значит
    # линейный обход; удвоение здесь и есть второй разбор, который на 100k удваивает время.
    assert len(head_parses) == pages, \
        f"шапок web-файлов разобрано {len(head_parses)} на {pages} — обход не один"
    assert wall < 60, f"обход {pages} web-файлов занял {wall:.1f} с"

@test
def test_plan_reuses_web_head_without_losing_template_and_transcript_filters(tmp: Path):
    """Изменять число чтений можно, набор источников и пределы фильтров — нет."""
    import builtins
    import sys
    from unittest.mock import patch
    from harness import SCRIPTS

    if str(SCRIPTS) not in sys.path:
        sys.path.insert(0, str(SCRIPTS))
    import build_plan

    root = make_project(tmp)
    names = ("plain", "form", "invalid", "transcript")
    pages = {name: root / "Sources/Web" / name / "index.md" for name in names}
    for path in pages.values():
        path.parent.mkdir(parents=True)
    head = b"---\r\nsource_kind: web\r\nstatus: complete\r\n"
    pages["plain"].write_bytes(head + b"---\r\n" + b"x" * 400)
    pages["form"].write_bytes(head + b"template: true\r\n---\r\n" + b"x" * 400)
    # Первые 4096 байт дают меньше 600 допустимых символов. Поле всё ещё
    # лежит в прежнем окне текстового фильтра и должно быть учтено.
    pages["invalid"].write_bytes(head + b"\xff" * 4096 + b"template: true\r\n---\r\n" + b"x" * 400)
    pages["transcript"].write_bytes(head + b"converted_from: source.pdf\r\n---\r\n" + b"x" * 400)
    twin = pages["transcript"].with_name("in_dex.md")
    twin.write_text("human copy\n" * 40, encoding="utf-8")
    opened = []
    original = builtins.open

    def count(path, *args, **kwargs):
        if str(path).replace("\\", "/").endswith("plain/index.md"):
            opened.append(path)
        return original(path, *args, **kwargs)

    cwd = Path.cwd()
    try:
        os.chdir(root)
        with patch("builtins.open", count):
            paths = {path for _, path, _ in build_plan.sources()}
    finally:
        os.chdir(cwd)
    assert paths == {"Sources/Web/plain/index.md", "Sources/Web/transcript/in_dex.md"}, paths
    assert len(opened) == 1, opened


@test
def test_build_plan_only_needs_tail_of_eligible_web_pages(tmp: Path):
    import builtins
    import sys
    from unittest.mock import patch
    from harness import SCRIPTS

    if str(SCRIPTS) not in sys.path:
        sys.path.insert(0, str(SCRIPTS))
    import build_plan as bp

    root = make_project(tmp)
    template = "Sources/Web/form/index.md"
    transcript = "Sources/Web/copy/index.md"
    plain = "Sources/Web/ordinary/index.md"
    for rel, field in ((template, "template: true"), (transcript, "converted_from: report.pdf"), (plain, "")):
        page = root / rel
        page.parent.mkdir(parents=True)
        page.write_bytes(f"---\nsource_kind: web\nstatus: complete\n{field}\n---\n".encode()
                         + b"x" * bp.WEB_HEAD_BYTES)
    twin = Path(transcript).with_name("in_dex.md")
    (root / twin).write_bytes(b"human\n" * 100)
    original = builtins.open
    streams = []

    def faulty(path, *args, **kw):
        stream = original(path, *args, **kw)
        if path in (template, transcript, plain) and stream.mode == "rb":
            streams.append(stream)
            read = stream.read

            def header_only(n=-1):
                if stream.tell() >= bp.WEB_HEAD_BYTES:
                    raise OSError("tail unavailable")
                return read(n)

            stream.read = header_only
        return stream

    cwd = Path.cwd()
    try:
        os.chdir(root)
        with patch("builtins.open", faulty):
            manifest = {"sources": {template: {"hash": "old"}}}
            failures = {transcript: {"count": bp.DEFER_AFTER, "hash": "old"}}
            rows = bp._source_rows(manifest, failures)
            assert {row[1] for row in rows} == {plain, twin.as_posix()}, rows
            assert streams and all(s.closed for s in streams)
            manifest["sources"][plain] = {"hash": "old"}
            try:
                bp._source_rows(manifest, failures)
            except OSError as exc:
                assert str(exc) == "tail unavailable"
            else:
                raise AssertionError("не замечен непрочитанный хвост принятого источника")
            assert all(s.closed for s in streams)
    finally:
        os.chdir(cwd)


@test
def test_build_plan_web_hash_covers_tail_and_deferred_state(tmp: Path):
    """Повторное чтение шапки не заменяет сверку последнего байта, даже у отложенного."""
    import builtins
    import sys
    from unittest.mock import patch
    from harness import SCRIPTS

    if str(SCRIPTS) not in sys.path:
        sys.path.insert(0, str(SCRIPTS))
    import build_plan as bp

    root = make_project(tmp)
    rel = "Sources/Web/site/page/index.md"
    page = root / rel
    page.parent.mkdir(parents=True)
    header = b"---\nsource_kind: web\nstatus: complete\n---\n"
    cwd = Path.cwd()
    try:
        os.chdir(root)
        for size in (400, bp.WEB_HEAD_BYTES, bp.WEB_HEAD_BYTES + 65537):
            original = header.ljust(size, b"x")
            page.write_bytes(original)
            stamp = page.stat()
            record = {"hash": bp.file_hash(rel), "cards": 2}
            manifest = {"sources": {rel: record}}
            assert bp._source_rows(manifest) == [("Web", rel, size, "обработан", 2)]
            page.write_bytes(original[:-1] + b"y")
            os.utime(page, ns=(stamp.st_atime_ns, stamp.st_mtime_ns))
            failures = {rel: {"hash": bp.file_hash(rel), "count": bp.DEFER_AFTER}}
            with patch("builtins.open", wraps=builtins.open) as opened:
                assert bp._source_rows(manifest, failures) == [("Web", rel, size, "отложен", 2)]
            assert sum(call.args[0] == rel for call in opened.call_args_list) == 1
            assert bp._source_rows(manifest) == [("Web", rel, size, "изменён", 2)]
            assert bp._source_rows({}, failures) == [("Web", rel, size, "отложен", 0)]
    finally:
        os.chdir(cwd)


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

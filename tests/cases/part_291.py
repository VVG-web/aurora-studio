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

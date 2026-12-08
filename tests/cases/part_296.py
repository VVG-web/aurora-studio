"""Проверки движка Aurora, часть 296: полный обход web-дерева только прямым локальным CLI.

Каркас и помощники — tests/harness.py. ADR-073 п. 9 и п. 12 (RFC 0020 §4.1, карточка 0020
AC-3/AC-5): единственный вход полного прохода — `python3 scripts/path_budget.py --full-site`
из каталога проверяемого проекта. Панельные `GET`/`POST`, командный диспетчер и запуск команды,
доступный с `remote:write`, полного обхода не получают: у них `full_site_admitted` ложен и
действуют интерактивные потолки. Допущенный полный режим снимает интерактивные границы только
для web-дерева; для прочих папок счётчик файлов и срок остаются общими. Отказ (busy, recovery,
нечитаемый конфиг) и незавершённый обход не проходят как успешное полное сканирование и не
означают «находок нет».
"""
from __future__ import annotations

from pathlib import Path
import importlib
import json
import os
import subprocess
import sys

from harness import KIT, SCRIPTS, make_project, test  # noqa: F401

PANEL_MARKS = ("AURORA_PANEL_PID", "AURORA_RUN_DIR")   # отметки входа панели и её прогонов


def _pb():
    if str(SCRIPTS) not in sys.path:
        sys.path.insert(0, str(SCRIPTS))
    return importlib.import_module("path_budget")


def _web_project(tmp: Path, pages: int = 4, extra_files: int = 0, depth: int = 0) -> Path:
    """Проект с web-источником и деревом зеркала: `pages` папок страницы, `extra_files` файлов
    вложенно, цепочка папок на `depth` уровней с файлом внизу."""
    root = make_project(tmp)
    cfg = root / "aurora.config.yaml"
    cfg.write_text(cfg.read_text(encoding="utf-8")
                   + "\nsources:\n  - id: Web\n    module: web\n    path: Sources/Web\n"
                     "web:\n  pages:\n    - url: https://a.test/\n      depth: 1\n", encoding="utf-8")
    web = root / "Sources" / "Web"
    for n in range(pages):
        page = web / f"p{n:03d}"
        (page / "_files").mkdir(parents=True)
        (page / "index.md").write_text("x", encoding="utf-8")
        for k in range(extra_files):
            (page / "_files" / f"a{n}-{k}.docx").write_text("y", encoding="utf-8")
    here = web
    for d in range(depth):
        here = here / f"d{d}"
        here.mkdir(parents=True)
    if depth:
        (here / "deep.md").write_text("z", encoding="utf-8")
    return root


def _count_web(root: Path) -> int:
    """Независимый оракул: сколько файлов в web-дереве; скрытые папки не содержимое проекта."""
    n = 0
    for dirpath, dirnames, filenames in os.walk(str(root / "Sources" / "Web")):
        dirnames[:] = [d for d in dirnames if not d.startswith(".")]
        n += len([f for f in filenames if not f.startswith(".")])
    return n


def _cli(root: Path, *args, panel: bool = False) -> subprocess.CompletedProcess:
    """Прямой локальный запуск скрипта из каталога проекта — тот же вход, что у человека."""
    env = {k: v for k, v in os.environ.items() if k not in PANEL_MARKS}
    if panel:
        env["AURORA_PANEL_PID"] = "4242"
    return subprocess.run([sys.executable, str(SCRIPTS / "path_budget.py"), *args],
                          cwd=str(root), capture_output=True, text=True,
                          encoding="utf-8", errors="replace", env=env)


@test
def test_the_direct_local_cli_is_admitted_and_walks_the_whole_web_tree(tmp: Path):
    """Прямой запуск с флагом: допуск истинен, обход завершён, число файлов совпало с оракулом."""
    root = _web_project(tmp, pages=6, extra_files=3)
    want = _count_web(root)
    assert want == 6 * (1 + 3)
    cp = _cli(root, "--full-site", "--json")
    data = json.loads(cp.stdout)
    assert cp.returncode in (0, 1), cp.stdout + cp.stderr      # 1 — если есть находки; не 2
    assert data["full_site_admitted"] is True and data["walk_completed"] is True, data
    assert data["refused"] == "" and data["partial"] is False and data["unreadable"] is False, data
    assert data["files"] == want, (data["files"], want)

    plain = json.loads(_cli(root, "--json").stdout)
    assert plain["full_site_admitted"] is False and plain["walk_completed"] is False, plain
    assert plain["files"] == want, "на маленьком дереве ограниченный режим видит то же самое"


@test
def test_full_site_lifts_the_interactive_ceilings_only_for_the_web_tree(tmp: Path):
    """Потолок файлов и предел глубины: ограниченный режим обрывается и молчит о хвосте, полный — нет."""
    pb = _pb()
    root = _web_project(tmp, pages=8, extra_files=2, depth=pb.SCAN_MAX_DEPTH + 4)
    want = _count_web(root)
    saved = pb.SCAN_FILES_MAX
    pb.SCAN_FILES_MAX = 5
    try:
        limited = pb.assess(str(root), current="macos")
        assert limited.partial and not limited.walk_completed and not limited.full_site_admitted, limited
        assert limited.files <= 5, limited.files

        full = pb.assess(str(root), current="macos", full_site=True)
        assert full.full_site_admitted and full.walk_completed and not full.partial, full
        assert full.files == want, (full.files, want)
        assert full.api()["full_site_complete"] is True
    finally:
        pb.SCAN_FILES_MAX = saved


@test
def test_full_site_refuses_busy_and_recovery_instead_of_a_clean_result(tmp: Path):
    """Идущий прогон web-зеркала и незавершённая публикация: отказ, а не успешный полный обход."""
    root = _web_project(tmp)
    want = _count_web(root)
    assert json.loads(_cli(root, "--full-site", "--json").stdout)["walk_completed"] is True

    (root / ".aurora" / "state").mkdir(exist_ok=True)
    lock = root / ".aurora" / "state" / "web-sync.lock"
    lock.write_text("pid 4242\n", encoding="utf-8")
    busy = _cli(root, "--full-site", "--json")
    assert busy.returncode == 2, busy.stdout + busy.stderr
    data = json.loads(busy.stdout)
    assert data["full_site_admitted"] is True and data["walk_completed"] is False, data
    assert data["refused"].startswith("busy") and data["partial"] is True, data
    assert data["files"] == 0 and data["findings"] == [], "обход не выполнялся: ничего не проверено"
    assert "не выполнен" in _cli(root, "--full-site").stdout
    lock.unlink()

    pending = root / "Sources" / "Web" / "p000" / ".web-publication-pending"
    pending.write_text("", encoding="utf-8")
    rec = json.loads(_cli(root, "--full-site", "--json").stdout)
    assert rec["refused"].startswith("recovery") and rec["walk_completed"] is False, rec
    pending.unlink()
    assert _count_web(root) == want and _cli(root, "--full-site", "--json").returncode != 2


@test
def test_full_site_refuses_an_unreadable_config_and_an_incomplete_walk(tmp: Path):
    """Нечитаемый конфиг и обрыв обхода: ни «всё помещается», ни «находок нет», код не 0."""
    root = _web_project(tmp)
    cfg = root / "aurora.config.yaml"
    cfg.chmod(0)
    try:
        cp = _cli(root, "--full-site", "--json")
        data = json.loads(cp.stdout)
        assert cp.returncode == 2, cp.stdout + cp.stderr
        assert data["unreadable"] is True and data["walk_completed"] is False, data
        assert data["refused"] and data["findings"] == [], data
    finally:
        cfg.chmod(0o644)

    pb = _pb()
    (tmp / "deep").mkdir(parents=True, exist_ok=True)
    deep = _web_project(tmp / "deep", depth=pb.SCAN_MAX_DEPTH + 3)
    full = pb.assess(str(deep), current="macos", full_site=True)
    assert full.walk_completed and not full.partial, "без потолка глубины полный обход доходит до дна"
    limited = pb.assess(str(deep), current="macos")
    assert limited.partial and not limited.walk_completed, "интерактивный предел глубины обрывает обход"


@test
def test_the_panel_and_the_command_dispatcher_never_get_the_full_walk(tmp: Path):
    """Панель, её форма, диспетчер и `remote:write`: прежний ограниченный режим, допуск ложен."""
    for p in (str(SCRIPTS), str(KIT / "cockpit")):
        if p not in sys.path:
            sys.path.insert(0, p)
    ck = importlib.import_module("aurora_cockpit")
    root = _web_project(tmp)

    found = ck.path_findings(str(root))
    assert found["full_site_admitted"] is False and found["full_site_complete"] is False, found
    assert found["interactive_paths_complete"] is True, found

    row = ck.command_by_name("kit:paths")
    assert row and "--full-site" not in row["flags"], row
    try:
        ck.start_job(str(root), "kit:paths", ["--full-site"])
    except ValueError as e:
        assert "--full-site" in str(e), e
    else:
        raise AssertionError("диспетчер принял флаг полного обхода")
    assert "--full-site" not in (KIT / "cockpit" / "aurora_cockpit.py").read_text(encoding="utf-8")

    help_cp = _cli(root, "--help")
    assert "--full-site" not in help_cp.stdout, "флаг не модификатор команды панели"
    forced = _cli(root, "--full-site", "--json", panel=True)
    assert forced.returncode == 2, forced.stdout + forced.stderr
    data = json.loads(forced.stdout)
    assert data["full_site_admitted"] is False and data["walk_completed"] is False, data
    assert data["refused"] and data["partial"] is True, data


@test
def test_the_docs_name_the_local_entry_and_its_refusals(_t):
    """Справка (русская и английская) называет локальный вход, отказ и то, что панель его не получает."""
    ru = (KIT / "docs" / "connectors.md").read_text(encoding="utf-8")
    en = (KIT / "docs" / "en" / "connectors.md").read_text(encoding="utf-8")
    for doc in (ru, en):
        assert "path_budget.py --full-site" in doc, "полный вход не описан"
        assert "remote:write" in doc, "отказ панельным входам не описан"
        assert "ADR-073" in doc, "ссылка на ADR не приведена"
    assert "кодом 2" in ru and "exit code 2" in en, "код отказа не назван"


@test
def test_full_site_stays_read_only_and_keeps_the_old_cli_and_json(tmp: Path):
    """Полный проход ничего не пишет: состояние и блокировки не трогает, прежний вывод сохранён."""
    root = _web_project(tmp)
    before = {str(p.relative_to(root)) for p in root.rglob("*") if p.is_file()}
    cp = _cli(root)
    after = {str(p.relative_to(root)) for p in root.rglob("*") if p.is_file()}
    assert before == after, "проверка только читает"
    assert "Длинные пути: проверено строк конфига" in cp.stdout, cp.stdout
    assert cp.returncode in (0, 1), cp.stdout + cp.stderr
    data = json.loads(_cli(root, "--json").stdout)
    for key in ("findings", "lines", "models", "resources", "files", "partial", "unreadable", "current"):
        assert key in data, key

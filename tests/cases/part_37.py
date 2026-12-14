"""Проверки движка Aurora, часть 37: прогон не трогает настоящий `~/.aurora` владельца.

Каркас и помощники — tests/harness.py. Движок пишет и стирает под `~/.aurora` (venv надстройки,
кэш, расписание Cron); проверка, дошедшая до `install()` или `rmtree`, стёрла бы настоящее
(10.10.2026: `~/.aurora/venv` с Pydantic AI). Зонды venv идут изолированно (`-I`).
"""
from __future__ import annotations

from pathlib import Path
import importlib
import os
import re
import sys


from harness import KIT, SCRIPTS, live_adapter_python, test  # noqa: F401

COCKPIT = KIT / "cockpit"


def _path():
    for p in (str(SCRIPTS), str(COCKPIT)):
        if p not in sys.path:
            sys.path.insert(0, p)


@test
def test_the_venv_interpreter_probes_run_isolated(tmp: Path):
    """`python -c` берёт первым в sys.path текущую папку, а панель зовёт venv из папки проекта:
    `zipfile.py` или `email/` в корне клона исполнились бы без согласия владельца (ADR-026).
    Три зонда venv — версия пакета, версия Python, проверка Pydantic AI — идут с `-I`.
    Всё, что умеет стирать venv (`install` при старом Python), смотрит на каталог во `tmp`:
    настоящий `~/.aurora/venv` владельца проверка не трогает."""
    _path()
    import subprocess
    AG = importlib.import_module("agent_core")
    EX = importlib.import_module("aurora_extras")
    extra = "pydantic-ai"
    fake = tmp / "venv" / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
    fake.parent.mkdir(parents=True)
    fake.write_text("", encoding="utf-8")
    elsewhere = tmp / "never-created"          # сюда смотрит rmtree в install(); файла fake он не заденет
    seen = []

    def spy(cmd, *a, **kw):
        seen.append([str(c) for c in cmd])
        return subprocess.CompletedProcess(cmd, 1, stdout="", stderr="")

    real_venv = EX.EXTRAS[extra]["venv"]
    assert not str(elsewhere).startswith(str(real_venv)), "подмена каталога venv указывает на настоящий"
    saved = (AG.VENV, AG.subprocess.run, EX.venv_python, EX.EXTRAS[extra]["venv"])
    AG.VENV = fake.parent.parent
    AG.subprocess.run = spy
    EX.venv_python = lambda extra_id: fake
    EX.EXTRAS[extra]["venv"] = elsewhere
    try:
        AG.venv_status()
        EX.installed_version(extra)
        EX.install(extra)
    finally:
        AG.VENV, AG.subprocess.run, EX.venv_python, EX.EXTRAS[extra]["venv"] = saved
    assert EX.EXTRAS[extra]["venv"] == real_venv
    probes = [c for c in seen if "-c" in c]
    assert len(probes) >= 3, f"не все зонды venv замечены: {probes}"
    for c in probes:
        assert "-I" in c and c.index("-I") < c.index("-c"), f"зонд venv без изоляции: {c}"


@test
def test_the_test_run_never_sees_the_real_home(tmp: Path):
    """Прогон живёт в своей домашней папке (tests/harness.py): `~/.aurora` владельца — venv
    надстройки, согласия, расписание Cron — ему не виден. Без этого проверка, дошедшая до
    `install()` или `rmtree`, стирала настоящее (10.10.2026: `~/.aurora/venv`)."""
    _path()
    real = os.environ.get("AURORA_TESTS_REAL_HOME")
    own = os.environ.get("AURORA_TESTS_HOME")
    assert real and own and real != own, "прогон не запомнил настоящий HOME и не подменил его"
    # Пути надстроек считаются при импорте движка: проверка смотрит на них, а не на текущую
    # `HOME` (соседняя проверка вправе подменить её на время своей работы).
    EX = importlib.import_module("aurora_extras")
    AG = importlib.import_module("agent_core")
    for what, path in (("venv надстройки", EX.EXTRAS["pydantic-ai"]["venv"]), ("venv адаптера", AG.VENV),
                       ("кэш самопроверки", AG.SELFCHECK)):
        # Tempdir прогона лежит ВНУТРИ настоящего home, поэтому «не startswith real» здесь
        # недостижимо. Инвариант, который защитили 10.10.2026: записи движка ведут не в
        # настоящий `~/.aurora` владельца, а во временную папку прогона.
        assert os.path.join(str(own), ".aurora") in str(path) or str(path).startswith(str(own)), \
            f"{what} указывает не во временный HOME: {path}"
        real_aurora = os.path.join(str(real), ".aurora")
        assert not str(path).startswith(real_aurora + os.sep), \
            f"{what} указывает в настоящий ~/.aurora владельца: {path}"


def _workflow_jobs(text: str) -> dict:
    """Задания workflow по тексту: имя → тело. Без PyYAML (в CI его нет)."""
    body = text[text.index("\njobs:\n") + len("\njobs:\n"):]
    parts = re.split(r"(?m)^  ([A-Za-z0-9_-]+):[ \t]*$", body)
    return {parts[i]: parts[i + 1] for i in range(1, len(parts) - 1, 2)}


@test
def test_live_adapter_checks_cannot_be_skipped_silently_in_ci(tmp: Path):
    """Живые проверки адаптера берут venv из `AURORA_ADAPTER_VENV` (CI) или из настоящего
    `~/.aurora/venv`, путь зависит от ОС, а при `AURORA_REQUIRE_VENV=1` отсутствие venv — падение.

    Раньше путь был зашит как `Path.home()/.aurora/venv/bin/python`: на Windows
    (`Scripts/python.exe`) пропуск был гарантирован, а после подмены HOME на время прогона —
    и на любой машине; «пропускаем» считалось зелёным, и дрейф Pydantic AI виден не был."""
    for win, rel in ((False, "bin/python"), (True, "Scripts/python.exe")):
        venv = tmp / f"v{int(win)}"
        (venv / rel).parent.mkdir(parents=True)
        (venv / rel).write_text("", encoding="utf-8")
        assert live_adapter_python({"AURORA_ADAPTER_VENV": str(venv)}, windows=win) == venv / rel
    # venv нет: обычный прогон пропускает, CI с AURORA_REQUIRE_VENV=1 падает
    env = {"AURORA_ADAPTER_VENV": str(tmp / "no-venv")}
    assert live_adapter_python(env, windows=False) is None
    try:
        live_adapter_python({**env, "AURORA_REQUIRE_VENV": "1"}, windows=False)
    except AssertionError as e:
        assert "AURORA_REQUIRE_VENV" in str(e), e
    else:
        raise AssertionError("AURORA_REQUIRE_VENV=1 не превратил пропуск в падение")
    # без переменной смотрим на настоящий HOME владельца (read-only), а не на временный прогона
    own, real = os.environ.get("AURORA_TESTS_HOME"), os.environ.get("AURORA_TESTS_REAL_HOME")
    assert own and real and own != real
    fake_home = tmp / "home"
    (fake_home / ".aurora" / "venv" / "bin").mkdir(parents=True)
    (fake_home / ".aurora" / "venv" / "bin" / "python").write_text("", encoding="utf-8")
    assert live_adapter_python({"AURORA_TESTS_REAL_HOME": str(fake_home)}, windows=False) \
        == fake_home / ".aurora" / "venv" / "bin" / "python"
    # три живые проверки идут через помощника, а не через зашитый путь
    for rel in ("tests/cases/part_05.py", "tests/cases/part_13.py"):
        src = (KIT / rel).read_text(encoding="utf-8")
        assert '"venv" / "bin" / "python"' not in src and "live_adapter_python()" in src, rel


@test
def test_ci_matrix_pins_versions_and_runs_the_live_venv(tmp: Path):
    """Установщики, версии Python и живой адаптер не теряются при разнесении workflow."""
    wf_dir = KIT / ".github" / "workflows"
    text = (wf_dir / "test.yml").read_text(encoding="utf-8")
    jobs = _workflow_jobs(text)
    diag = (wf_dir / "diagnostics.yml").read_text(encoding="utf-8")
    jobs.update(_workflow_jobs(diag))
    native = (wf_dir.parent / "actions" / "native-tests" / "action.yml").read_text(encoding="utf-8")
    assert "node-version:" in native and 'AURORA_REQUIRE_TAGS: "1"' in text, \
        "native checks require pinned Node and historical tags"
    # у каждого задания есть timeout, у каждого действия — версия или sha, но не ветка
    for name, body in jobs.items():
        assert "timeout-minutes:" in body, f"у задания {name} нет timeout-minutes"
    for f in sorted(wf_dir.glob("*.yml")):
        for ref in re.findall(r"(?m)^\s*-?\s*uses:\s*(\S+)", f.read_text(encoding="utf-8")):
            if ref.startswith("./"):
                assert (KIT / ref / "action.yml").is_file(), ref
            else:
                assert re.fullmatch(r"v\d+(\.\d+){0,2}|[0-9a-f]{40}", ref.partition("@")[2]), ref
    # тестовые зависимости закреплены, CI ставит их только через ограничения
    pins = (KIT / ".github" / "requirements-ci.txt").read_text(encoding="utf-8")
    for pkg in ("beautifulsoup4", "markdownify", "ruff"):
        assert re.search(rf"(?m)^{pkg}==\d+(\.\d+)+$", pins), f"{pkg} не закреплён в requirements-ci.txt"
    assert "-c .github/requirements-ci.txt" in native
    dep = (KIT / ".github" / "dependabot.yml").read_text(encoding="utf-8")
    assert "package-ecosystem: github-actions" in dep and "package-ecosystem: pip" in dep
    # каждая PR Dependabot — ручная работа (красная `authors`): раз в месяц, одна на экосистему, новые релизы ждут 7 суток
    code = "\n".join(ln for ln in dep.splitlines() if not ln.lstrip().startswith("#"))
    assert "weekly" not in code and code.count("interval: monthly") == 2, "Dependabot чаще раза в месяц"
    assert code.count("groups:") == 2 and code.count('patterns: ["*"]') == 2, "PR Dependabot не сгруппированы по экосистеме"
    assert code.count("default-days: 7") == 2, "у Dependabot нет карантина новых релизов (ADR-060)"
    # Структура без парсера (в CI PyYAML нет): у каждого задания каждого workflow есть runs-on, steps и timeout
    for f in sorted(wf_dir.glob("*.yml")):
        wf_text = f.read_text(encoding="utf-8")
        assert re.search(r"(?m)^jobs:\s*$", wf_text), f"{f.name}: нет jobs"
        wf_jobs = _workflow_jobs(wf_text)
        assert wf_jobs, f"{f.name}: заданий нет"
        for name, body in wf_jobs.items():
            assert re.search(r"(?m)^    runs-on:", body), f"{f.name}/{name}: нет runs-on"
            assert re.search(r"(?m)^    steps:\s*$", body), f"{f.name}/{name}: нет steps"
    try:
        import yaml
    except ImportError:
        yaml = None
    if yaml:   # локально парсер обычно есть: тот же разбор настоящим YAML (в CI эту ветку пропускаем)
        for f in sorted(wf_dir.glob("*.yml")):
            data = yaml.safe_load(f.read_text(encoding="utf-8"))
            assert isinstance(data.get("jobs"), dict) and data["jobs"], f.name
            for name, job in data["jobs"].items():
                assert "runs-on" in job and isinstance(job.get("steps"), list) and job["steps"], f"{f.name}/{name}"
        upd = yaml.safe_load((KIT / ".github" / "dependabot.yml").read_text(encoding="utf-8"))["updates"]
        assert len(upd) == 2, upd
        for u in upd:
            assert u["schedule"]["interval"] == "monthly" and u["cooldown"]["default-days"] == 7 and u["groups"], u
    # Dependabot подписывает коммиты `dependabot[bot]`, а проверка authors такое отвергает по замыслу: оговорка в обеих документациях
    for rel in ("docs/CONTRIBUTING.md", "docs/en/CONTRIBUTING.md"):
        doc = (KIT / rel).read_text(encoding="utf-8")
        assert "reset-author" in doc and "dependabot[bot]" in doc, f"{rel}: нет оговорки о PR Dependabot и проверке authors"
    ad = jobs["adapter-live"]
    assert "macos-latest" in ad and "windows-latest" in ad and 'AURORA_REQUIRE_VENV: "1"' in ad
    assert "scripts/agent_core.py --venv-install" in ad and "aurora_extras" in ad
    commands = "\n".join(line for line in ad.splitlines() if not line.lstrip().startswith("#"))
    assert commands.index('>> "$GITHUB_ENV"') < commands.index("agent_core.py --venv-install"), \
        "adapter-live must set the paths before attempting the installation"
    assert all(term not in commands for term in ("-m venv", "/Scripts", "bin/python")), \
        "adapter-live must provision the venv through Aurora itself"
    # проверка живого MCP не зависит от кодовой страницы раннера; для читаемого вывода шагов Windows-ветка в UTF-8
    assert 'PYTHONUTF8: "1"' in ad
    # контекст `runner` в `env:` уровня задания недоступен: GitHub отвергает весь workflow, и engine-tests
    # (а за ним release.yml) не запускается; путь venv задаётся шагом через GITHUB_ENV (PyYAML этого не ловит)
    canary_text = (wf_dir / "canary.yml").read_text(encoding="utf-8")
    for fname, wf in (("test.yml", text), ("diagnostics.yml", diag), ("canary.yml", canary_text)):
        for name, body in _workflow_jobs(wf).items():
            if name == "notify":
                assert "actions/checkout" not in body
            for blk in re.findall(r"(?m)^    env:\n((?:      .*\n?)+)", body + "\n"):
                assert "runner." not in blk, f"{fname}/{name}: `runner` в env уровня задания недоступен"
    assert 'echo "AURORA_ADAPTER_VENV=' in ad and "GITHUB_ENV" in ad
    assert not re.search(r"(?m)^      AURORA_ADAPTER_VENV:", ad)
    # --selfcheck возвращает 0 при любом итоге: шаг обязан разобрать ok, иначе он всегда зелёный
    assert re.search(r"--selfcheck\s*\|.*d\.get\('ok'\)", ad), "adapter-live: итог --selfcheck не проверяется"
    known = set()
    for rel in ("tests/cases/part_05.py", "tests/cases/part_13.py"):
        known |= set(re.findall(r"(?m)^def (test_\w+)", (KIT / rel).read_text(encoding="utf-8")))
    called = re.findall(r'"([a-z][a-z ]+)"', ad)
    assert len(called) == 3, called
    for name in called:
        assert "test_" + name.replace(" ", "_") in known, f"adapter-live зовёт несуществующую проверку «{name}»"
    # canary: расписание и ручной запуск, свежие версии без ограничений, issue при красном; отдельный workflow
    canary = (wf_dir / "canary.yml").read_text(encoding="utf-8")
    assert re.search(r"(?m)^\s*-\s*cron:", canary) and "workflow_dispatch" in canary and "issues: write" in canary
    assert "-c .github" not in canary, "canary закреплён, а он для свежих"
    assert "persist-credentials: false" in canary and "canary_deadline.py" in canary
    assert "tests/run_tests.py" in canary and "scripts/agent_core.py --venv-install" in canary
    assert re.search(r"--selfcheck\s*\|.*d\.get\('ok'\)", canary), "canary: итог --selfcheck не проверяется"
    assert re.search(r"(?m)^name:\s*canary\s*$", canary) and "workflow_run" not in canary
    assert re.search(r"(?m)^name:\s*engine-tests\s*$", text) and "schedule:" not in text

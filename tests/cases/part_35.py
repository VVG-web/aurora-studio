"""Проверки движка Aurora, часть 35: правила кита — авторы коммитов и обезличивание (1.169.1).

Каркас и помощники — tests/harness.py. Правило кита: автор и committer коммита — человек, без
имени модели, бота и трейлера Co-Authored-By с ними. Ассистент облачной сессии подписывает
коммиты своим именем, workflow подписывали свои коммиты ботом — так в master в октябре 2026
попали три коммита ассистента и коммиты бота. Проверка `authors` в engine-tests ловит такое
до слияния и не даёт собраться выпуску; workflow подписывают коммиты тем, кто их запустил.
"""
from __future__ import annotations

from pathlib import Path
import os
import re
import shutil
import subprocess
import sys

from harness import KIT, test  # noqa: F401

CHECK = KIT / ".github" / "scripts" / "check_authors.py"
WORKFLOWS = KIT / ".github" / "workflows"


def _repo(tmp: Path) -> tuple:
    """Репозиторий с коммитами человека, ассистента, бота, трейлера и слияния кнопкой GitHub."""
    repo = tmp / "repo"
    repo.mkdir()

    def git(*a, env=None):
        return subprocess.run(["git", "-C", str(repo), *a], capture_output=True, text=True,
                              encoding="utf-8", env={**os.environ, **(env or {})}, check=True).stdout

    def commit(name, email, msg, cname=None, cemail=None):
        (repo / "f.txt").write_text(msg, encoding="utf-8")
        git("add", "-A")
        git("commit", "-qm", msg, env={
            "GIT_AUTHOR_NAME": name, "GIT_AUTHOR_EMAIL": email,
            "GIT_COMMITTER_NAME": cname or name, "GIT_COMMITTER_EMAIL": cemail or email})
        return git("rev-parse", "HEAD").strip()

    git("init", "-q")
    base = commit("Аналитик", "analyst@example.com", "начало")
    sha = {
        "human": commit("Аналитик", "analyst@example.com", "правка человека"),
        "model": commit("Claude", "assistant@example.com", "правка ассистента"),
        "bot": commit("github-actions[bot]",
                      "41898282+github-actions[bot]@users.noreply.github.com", "правка бота"),
        "trailer": commit("Аналитик", "analyst@example.com",
                          "правка вдвоём\n\nCo-Authored-By: GPT-5 <assistant@example.com>"),
        "session": commit("Аналитик", "analyst@example.com",
                          "правка в облаке\n\nClaude-Session: https://example.com/s/1"),
        "people": commit("Аналитик", "analyst@example.com",
                         "правка вдвоём с коллегой\n\nCo-Authored-By: Коллега <colleague@example.com>"),
        "web": commit("Аналитик", "analyst@example.com", "слияние кнопкой на сайте",
                      cname="GitHub", cemail="noreply@github.com"),
    }
    return repo, base, sha


def _run(repo: Path, *args, **env):
    clean = {k: v for k, v in os.environ.items()
             if k not in ("SUGGEST_LOGIN", "SUGGEST_ID", "OWNER", "OWNER_ID")}
    return subprocess.run([sys.executable, str(CHECK), *args], cwd=repo, capture_output=True,
                          text=True, encoding="utf-8", env={**clean, **env})


@test
def test_commits_by_a_model_or_a_bot_are_refused(tmp: Path):
    """Проверка называет коммит ассистента, бота и трейлер с моделью; человека, соавтора-
    человека и слияние кнопкой GitHub (committer — сам GitHub) пропускает."""
    repo, base, sha = _repo(tmp)
    cp = _run(repo, base, sha["web"], SUGGEST_LOGIN="analyst", SUGGEST_ID="42")
    assert cp.returncode == 1, cp.stdout + cp.stderr
    flagged = {m.group(1) for m in re.finditer(r"::error::([0-9a-f]{7})", cp.stdout)}
    want = {sha[k][:7] for k in ("model", "bot", "trailer", "session")}
    assert flagged == want, f"названы {flagged}, ждали {want}:\n{cp.stdout}"
    assert "Co-Authored-By: GPT-5" in cp.stdout, "не сказано, какая строка мешает"
    assert 'user.email="42+analyst@users.noreply.github.com"' in cp.stdout, \
        "нет готовой команды, которая подставит человека в автора"
    assert _run(repo, base, sha["human"]).returncode == 0
    assert _run(repo, sha["session"], sha["web"]).returncode == 0, \
        "соавтор-человек или слияние кнопкой GitHub сочтены нарушением"


@test
def test_without_a_known_base_only_the_head_is_checked(tmp: Path):
    """Новая ветка (base из нулей) или push с --force (base нет в клоне): проверяется вершина,
    а не вся история; вместо бота в подсказке — владелец репозитория."""
    repo, _base, sha = _repo(tmp)
    assert _run(repo, "0" * 40, sha["web"]).returncode == 0, "проверена вся история ветки"
    cp = _run(repo, "f" * 40, sha["model"], SUGGEST_LOGIN="dependabot[bot]", SUGGEST_ID="1",
              OWNER="owner", OWNER_ID="7")
    assert cp.returncode == 1 and sha["model"][:7] in cp.stdout, cp.stdout
    assert 'user.name="owner"' in cp.stdout and "7+owner@users.noreply.github.com" in cp.stdout, \
        "в автора предложен бот, а не владелец репозитория"


@test
def test_workflows_sign_commits_with_the_person_who_ran_them(tmp: Path):
    """Workflow, которые коммитят, подписывают коммит тем, кто запустил прогон (вместо бота —
    владелец), на весь шаг — и rebase повторной попытки тоже; engine-tests проверяет авторов
    с полной историей."""
    for wf in sorted(WORKFLOWS.glob("*.yml")):
        text = wf.read_text(encoding="utf-8")
        assert "github-actions[bot]" not in text, f"{wf.name}: коммит подписан ботом"
        if re.search(r"^\s+git (?:-c \S+ )*commit\b", text, re.M):
            assert "ACTOR: ${{ github.actor }}" in text and 'GIT_COMMITTER_NAME="$ACTOR"' in text, \
                f"{wf.name}: коммитит, но автор — не запустивший человек"
            assert '*"[bot]") ACTOR="$OWNER"' in text, f"{wf.name}: бот остаётся автором"
    test_yml = (WORKFLOWS / "test.yml").read_text(encoding="utf-8")
    job = test_yml[test_yml.index("  authors:"):test_yml.index("  floor:")]
    assert "fetch-depth: 0" in job and ".github/scripts/check_authors.py" in job, job
    assert "github.event.pull_request.base.sha || github.event.before" in job, job
    contributing = (KIT / "docs" / "CONTRIBUTING.md").read_text(encoding="utf-8")
    assert "check_authors.py" in contributing, "правило об авторах не описано для участников"
    import json
    settings = json.loads((KIT / ".claude" / "settings.json").read_text(encoding="utf-8"))
    assert settings.get("attribution") == {"commit": "", "pr": "", "sessionUrl": False}, \
        "ассистент в репозитории кита снова допишет в коммит и PR свою подпись"


@test
def test_ci_matrix_covers_oses_and_python_floor_without_breaking_release(tmp: Path):
    """ADR-074: только нативный продуктовый допуск; диагностика не входит в него."""
    text = (WORKFLOWS / "test.yml").read_text(encoding="utf-8")
    release = (WORKFLOWS / "release.yml").read_text(encoding="utf-8")
    assert text.startswith("name: engine-tests\n") and "workflows: [engine-tests]" in release
    assert "workflow_dispatch:" not in release and "needs: admission" in release
    jobs = dict(re.findall(r"(?ms)^  ([\w-]+):\n(.*?)(?=^  [\w-]+:|\Z)", text.split("jobs:\n", 1)[1]))
    assert set(jobs) == {"preflight", "authors", "secrets", "floor", "windows", "macos"}
    for name, version in (("floor", "3.11"), ("windows", "3.12"), ("macos", "3.14")):
        body = jobs[name]
        assert "continue-on-error" not in body and "shard: [1, 2, 3]" in body, name
        assert f'python: "{version}"' in body and "native-tests" in body, name
    assert "os: [windows-latest, macos-latest]" in jobs["floor"]
    assert "runs-on: windows-latest" in jobs["windows"]
    assert "runs-on: macos-latest" in jobs["macos"]
    for name in ("windows", "macos"):
        assert "name: Golden quality gate" in jobs[name] and "quality_eval.py --gate" in jobs[name]
    for name in ("preflight", "authors", "secrets"):
        assert "runs-on: ubuntu-" in jobs[name] and "native-tests" not in jobs[name]
        assert "quality_eval.py" not in jobs[name]
    assert all(x in jobs["preflight"] for x in ("tests/check_release.py", "ruff check", "check_portability.py"))
    diag = (WORKFLOWS / "diagnostics.yml").read_text(encoding="utf-8")
    assert "ubuntu-" not in diag and all(f"  {n}:" in diag for n in
                                        ("newer-python", "legacy-310", "adapter-live", "windows-314"))
    assert "engine-diagnostics" not in release


@test
def test_release_admission_rejects_incomplete_or_foreign_evidence(tmp: Path):
    """Статус success всего прогона не заменяет исходное событие и доказательство долей."""
    from copy import deepcopy
    from unittest.mock import patch
    import json
    import runpy

    repo = {"full_name": "VVG-web/aurora-studio"}
    sha = "4" * 40
    run = dict(id=47, run_attempt=2, head_sha=sha, head_branch="release/1.2.3",
               event="push", status="completed", conclusion="success", path=".github/workflows/test.yml",
               repository=repo, head_repository=repo)
    names = ["preflight", "authors", "secrets"]
    for i in (1, 2, 3):
        names += [f"windows ({i})", f"macos ({i})", f"floor (windows-latest, {i})", f"floor (macos-latest, {i})"]
    audit = {
        "preflight": ("Version, CHANGELOG and panel agree", "Engine compiles", "Lint (ruff)",
                      "Portability rules for changed lines"),
        "authors": ("Commit authors are people",),
        "secrets": ("Scan pushed range", "Scan tree and commit messages"),
    }
    rows = [
        dict(name=name, status="completed", conclusion="success", run_id=47, run_attempt=2, head_sha=sha,
             steps=[dict(name=step, status="completed", conclusion="success") for step in audit.get(
                 name, ("Required native shard", "Native suite", "Golden quality gate")
                 if name in ("windows (1)", "macos (1)") else ("Required native shard", "Native suite"))])
        for name in names
    ]
    candidate = tmp / "github-event.json"
    output = tmp / "output"
    main = runpy.run_path(str(WORKFLOWS.parent / "scripts" / "release_evidence.py"))["main"]

    def verify(*, push=run, api_run=run, jobs=rows, event_name="workflow_run", offline=False):
        candidate.write_text(json.dumps(dict(action="completed", repository=repo, workflow_run=push)), encoding="utf-8")
        output.write_text("", encoding="utf-8")
        def api(path, *, paginated=False):
            assert "/actions/runs/47/attempts/2" in path, path
            if offline:
                raise TimeoutError("API unavailable")
            return [{"jobs": jobs[:4]}, {"jobs": jobs[4:]}] if paginated else api_run
        with patch.dict(main.__globals__, {"api": api}), patch.dict(os.environ, {
            "GITHUB_EVENT_PATH": str(candidate), "GITHUB_OUTPUT": str(output),
            "GITHUB_EVENT_NAME": event_name, "GITHUB_REPOSITORY": repo["full_name"],
        }):
            status = main()
        return status, output.read_text(encoding="utf-8")

    assert verify() == (0, f"sha={sha}\nbranch=release/1.2.3\n"), "trusted release attempt refused"
    for changed in (
        dict(event_name="workflow_dispatch"), dict(offline=True), dict(jobs=rows[:-1]),
        dict(jobs=rows + [rows[0]]), dict(api_run={**run, "head_sha": "0" * 40}),
        dict(push={**run, "head_branch": "probe/0030"}), dict(push={**run, "event": "pull_request"}),
        dict(push={**run, "head_repository": {"full_name": "fork/aurora-studio"}}),
        dict(push={**run, "path": ".github/workflows/other.yml"}),
        dict(jobs=[{**rows[0], "run_attempt": 1}, *rows[1:]]),
    ):
        assert verify(**changed) == (1, ""), changed
    for result in ("failure", "skipped", "cancelled", "timed_out"):
        failed = [{**rows[0], "conclusion": result}, *rows[1:]]
        assert verify(jobs=failed) == (1, ""), result
    for os_name in ("windows (1)", "macos (1)"):
        for result in (None, "skipped", "failure"):
            broken = deepcopy(rows)
            job = next(j for j in broken if j["name"] == os_name)
            golden = next(s for s in job["steps"] if s["name"] == "Golden quality gate")
            if result is None:
                job["steps"].remove(golden)
            else:
                golden["conclusion"] = result
            assert verify(jobs=broken) == (1, ""), (os_name, result)
    broken = deepcopy(rows)
    job = next(j for j in broken if j["name"] == "floor (windows-latest, 1)")
    next(step for step in job["steps"] if step["name"] == "Native suite")["conclusion"] = "skipped"
    assert verify(jobs=broken) == (1, ""), "a green provisioning wrapper cannot replace a skipped suite"


@test
def test_release_rejects_evidence_from_prior_publication_attempt(tmp: Path):
    """Re-running failed jobs does not reuse an admission from a different release attempt."""
    if not (bash := shutil.which("bash")) or os.name == "nt":
        return
    wf = (WORKFLOWS / "release.yml").read_text(encoding="utf-8")
    gate = wf.split("      - name: Require fresh admission", 1)[1].split("      - ", 1)[0]
    script = "\n".join(line[10:] for line in gate.split("        run: |\n", 1)[1].splitlines())
    for admitted, expected in (("1", 1), ("2", 0), ("", 1)):
        p = subprocess.run([bash, "-c", script], capture_output=True, text=True,
                           env={**os.environ, "GITHUB_RUN_ATTEMPT": "2", "ADMITTED_ATTEMPT": admitted})
        assert p.returncode == expected, (admitted, p.stdout, p.stderr)


@test
def test_native_ci_rejects_missing_assigned_scenario(tmp: Path):
    """A nonempty shard returning green for another test cannot hide an omitted required case."""
    from harness import INVARIANTS, REGISTRY

    name = "the console tree nests cron route and command"
    i = [n for n, _ in REGISTRY if n not in INVARIANTS].index(name) % 3 + 1
    runner = KIT / "tests" / "run_tests.py"
    code = (
        f"import sys, runpy; sys.path.insert(0, {str(runner.parent)!r}); "
        f"sys.argv = [{str(runner)!r}, '--shard={i}/3']; import harness; "
        "harness.select_tests = lambda **kw: [('unrelated passing case', lambda _: None, False)]; "
        f"runpy.run_path({str(runner)!r}, run_name='__main__')"
    )
    result = subprocess.run([sys.executable, "-c", code], capture_output=True, encoding="utf-8",
                            env={**os.environ, "AURORA_CI_NATIVE": "1", "AURORA_TESTS_ISOLATED": "1"})
    output = result.stdout + result.stderr
    assert result.returncode != 0 and "unrelated passing case" in output and name in output, \
        f"exit={result.returncode}\n{output}"


@test
def test_native_ci_rejects_missing_tools_and_history(tmp: Path):
    """A missing prerequisite cannot produce a green native shard."""
    import runpy
    from unittest.mock import patch

    module = runpy.run_path(str(WORKFLOWS.parent / "scripts" / "check_native.py"))
    main = module["main"]
    for missing in (None, "node", "pandoc", "refs/tags/v1.169.0", module["HISTORY"][0]):
        def command(args, **_):
            if args[0] == missing:
                raise FileNotFoundError(missing)
            return subprocess.CompletedProcess(args, int(missing is not None and args[-1] == missing + "^{commit}"))
        with patch.object(subprocess, "run", side_effect=command):
            assert main() == int(missing is not None), f"incorrect native prerequisite result: {missing}"


@test
def test_contributing_states_roles_and_anonymised_bug_notes_in_both_languages(tmp: Path):
    """Правила кита (ru и en): ядро не узнаёт источник по названию продукта, словарь ролей сервиса
    (`service_role`) отделён от `role` манифеста, а что не переведено на роли, названо, экспортёры коннекторов названы исключением;
    причины багов в коде, тестах, CHANGELOG и коммитах обезличены (PRJ-A/B/C)."""
    for rel in ("docs/CONTRIBUTING.md", "docs/en/CONTRIBUTING.md"):
        text = (KIT / rel).read_text(encoding="utf-8")
        for role in ("tasktracker", "projectwiki", "documents", "coderepo", "testmgmt", "webpages"):
            assert f"`{role}`" in text, f"{rel}: роль {role} не названа в правиле"
        for name in ("jira_export.py", "confluence_export.py", "atlassian_ops.py", "jira_status.py"):
            assert f"`{name}`" in text, f"{rel}: экспортёр {name} не назван исключением"
        assert "sources_registry.py" in text and "`role`" in text and "`tasks`" in text, \
            f"{rel}: не сказано, что источник берут по полю role манифеста"
        assert "`service_role`" in text and "service_dirs" in text and "`aliases`" in text, \
            f"{rel}: не сказано, что роль сервиса берётся из манифеста через service_dirs"
        assert "PRJ-A" in text and "PRJ-C" in text and "CHANGELOG.md" in text, \
            f"{rel}: нет правила об обезличивании заметок о багах"
    ru = (KIT / "docs/CONTRIBUTING.md").read_text(encoding="utf-8")
    en = (KIT / "docs/en/CONTRIBUTING.md").read_text(encoding="utf-8")
    assert "Ещё не переведено на роли" in ru and "Not moved to roles yet" in en, \
        "не названо, что ещё не переведено на роли"
    assert "ещё не внедрён" not in ru and "is not implemented yet" not in en, \
        "словарь ролей снова подан как не внедрённый"


def _release_step() -> str:
    """Shell-шаг выпуска из release.yml без отступа YAML."""
    text = (WORKFLOWS / "release.yml").read_text(encoding="utf-8")
    start = text.index("      - name: Выпустить версию из VERSION\n")
    run = text.index("        run: |\n", start) + len("        run: |\n")
    end = text.find("\n      - ", run)
    block = text[run:] if end < 0 else text[run:end]
    return "\n".join(line[10:] if line.startswith("          ") else line
                     for line in block.splitlines()) + "\n"


def _release_fixture(tmp: Path, ahead: str) -> tuple:
    """Репозиторий, где origin/master на один коммит впереди проверенного TARGET."""
    root = tmp / f"release-ahead-{ahead}"
    origin, work = root / "origin.git", root / "work"
    root.mkdir()
    work.mkdir()

    def git(*args, cwd=work):
        cp = subprocess.run(["git", *args], cwd=str(cwd), capture_output=True, text=True,
                            encoding="utf-8", errors="replace")
        assert cp.returncode == 0, f"git {' '.join(args)}: {cp.stderr}{cp.stdout}"
        return cp.stdout.strip()

    git("init", "-q", "--bare", str(origin), cwd=root)
    git("init", "-q")
    git("config", "user.name", "Аналитик")
    git("config", "user.email", "analyst@example.com")
    git("config", "commit.gpgsign", "false")
    (work / "VERSION").write_text("1.231.13\n", encoding="utf-8")
    (work / "CHANGELOG.md").write_text("## 1.231.13 — проверка\n\nТело выпуска.\n",
                                       encoding="utf-8")
    form = work / ".github" / "ISSUE_TEMPLATE" / "bug_report.yml"
    form.parent.mkdir(parents=True)
    form.write_text("name: Баг\n", encoding="utf-8")
    (work / "product.py").write_text("VALUE = 1\n", encoding="utf-8")
    git("add", "-A")
    git("commit", "-qm", "проверенный коммит")
    target = git("rev-parse", "HEAD")
    git("branch", "-M", "master")
    if ahead == "none":
        pass
    elif ahead == "forms":
        form.write_text("name: Баг\nlabels: [bug]\n", encoding="utf-8")
    else:
        (work / "product.py").write_text("VALUE = 2\n", encoding="utf-8")
    if ahead != "none":
        git("add", "-A")
        git("commit", "-qm", f"впереди: {ahead}")
    git("remote", "add", "origin", str(origin))
    git("push", "-q", "origin", "master")
    git("checkout", "-q", "--detach", target)
    return root, work, target


def _release_ff_fixture(tmp: Path, release_ahead: bool = False) -> tuple:
    """origin/master на базовом коммите, проверенный TARGET на один коммит впереди."""
    root = tmp / "release-ff"
    origin, work = root / "origin.git", root / "work"
    root.mkdir()
    work.mkdir()

    def git(*args, cwd=work):
        cp = subprocess.run(["git", *args], cwd=str(cwd), capture_output=True, text=True,
                            encoding="utf-8", errors="replace")
        assert cp.returncode == 0, f"git {' '.join(args)}: {cp.stderr}{cp.stdout}"
        return cp.stdout.strip()

    git("init", "-q", "--bare", str(origin), cwd=root)
    git("init", "-q")
    git("config", "user.name", "Аналитик")
    git("config", "user.email", "analyst@example.com")
    git("config", "commit.gpgsign", "false")
    (work / "VERSION").write_text("1.231.13\n", encoding="utf-8")
    (work / "CHANGELOG.md").write_text("## 1.231.13 — проверка\n\nТело выпуска.\n",
                                       encoding="utf-8")
    (work / "product.py").write_text("VALUE = 1\n", encoding="utf-8")
    git("add", "-A")
    git("commit", "-qm", "база")
    git("branch", "-M", "master")
    git("remote", "add", "origin", str(origin))
    git("push", "-q", "origin", "master")
    (work / "product.py").write_text("VALUE = 2\n", encoding="utf-8")
    git("add", "-A")
    git("commit", "-qm", "release candidate")
    target = git("rev-parse", "HEAD")
    git("push", "-q", "origin", f"{target}:refs/heads/release/1.231.13")
    if release_ahead:
        (work / "product.py").write_text("VALUE = 3\n", encoding="utf-8")
        git("add", "-A")
        git("commit", "-qm", "после проверенного")
        git("push", "-q", "origin", "HEAD:refs/heads/release/1.231.13")
    git("checkout", "-q", "--detach", target)
    return root, work, target


def _run_release_step(root: Path, work: Path, target: str, bash: str,
                      branch: str = "master") -> tuple:
    """Запустить настоящий шаг release.yml с заглушкой gh; вернуть вывод, summary и вызовы gh."""
    bin_dir = root / "bin"
    bin_dir.mkdir()
    calls = root / "gh-calls.txt"
    gh = bin_dir / "gh"
    gh.write_text("""#!/usr/bin/env bash
set -u
printf '%s\\n' "$*" >> "$GH_CALLS"
if [ "${1:-}" = release ] && [ "${2:-}" = view ]; then
  case " $* " in
    *" --json "*) echo "https://example.com/release"; exit 0 ;;
    *) exit 1 ;;
  esac
fi
if [ "${1:-}" = release ] && [ "${2:-}" = create ]; then
  exit 0
fi
echo "unexpected gh: $*" >&2
exit 99
""", encoding="utf-8")
    gh.chmod(0o755)
    runner = root / "runner"
    runner.mkdir()
    summary = root / "summary.md"
    script = root / "release-step.sh"
    script.write_text(_release_step(), encoding="utf-8")
    env = {**os.environ,
           "PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}",
           "GH_CALLS": str(calls),
           "GITHUB_STEP_SUMMARY": str(summary),
           "RUNNER_TEMP": str(runner),
           "TARGET": target,
           "WORKFLOW_RUN_HEAD_BRANCH": branch}
    cp = subprocess.run([bash, str(script)], cwd=work, env=env, capture_output=True,
                        text=True, encoding="utf-8", errors="replace", timeout=60)
    return cp, summary, calls


@test
def test_release_tags_the_commit_that_passed_ci_and_skips_when_product_moved(_t):
    """Метка выпуска ставится на коммит, который прошёл зелёный CI, а не на коммит VERSION.

    Случай 1.231.12: метка встала на коммит, поднявший VERSION, а три исправления после него
    (включая зелёный прогон Windows и macOS) оказались вне метки и попали в раздел «После
    метки». Теперь выпускается ровно проверенный `workflow_run.head_sha`; если `master` уже
    ушёл вперёд, выпуск идёт, только когда все изменения после TARGET — формы issue
    (.github/ISSUE_TEMPLATE/*.yml); продуктовый файл впереди — пропуск с сообщением.
    Существующий тег и Release не перезаписываются, force-push нет.
    """
    text = (WORKFLOWS / "release.yml").read_text(encoding="utf-8")
    assert "TARGET: ${{ needs.admission.outputs.sha }}" in text and "workflow_dispatch:" not in text
    assert '--target "$TARGET"' in text, "тег ставится не на проверенный коммит"
    assert 'refs/remotes/origin/master' in text and \
           'git merge-base --is-ancestor "$TARGET" "$MASTER_SHA"' in text, \
        "нет проверки, входит ли проверенный коммит в master"
    assert '"$TAG_COMMIT" != "$TARGET"' in text, \
        "существующий тег на другом коммите перезаписывается"
    assert "POST_TAG" not in text and "После метки" not in text, \
        "раздел «После метки» вернулся"
    assert "--force-tag" not in text and "push --tags" not in text and "--force" not in text, \
        "выпуск не должен переписывать метку или пушить теги вручную"
    assert text.count("push origin") == 1 and \
           'git push origin "$TARGET:refs/heads/master"' in text, \
        "release-ветка должна делать только fast-forward master, без ручных тегов"
    assert 'git fetch --no-tags origin "+refs/heads/master:refs/remotes/origin/master"' in text, \
        "перед проверкой вершины master не обновляется свежий origin/master"
    assert re.search(r'if gh release view "\$TAG" >/dev/null 2>&1; then(?:(?!\n\s*fi).)*?\n\s+exit 0',
                     text, re.S), \
        "существующий Release не останавливает выпуск до перезаписи"


@test
def test_release_runs_when_only_issue_forms_moved_master(tmp: Path):
    """issue-form-versions успевает закоммитить формы после release-коммита: master впереди,
    но продукт не менялся. Выпуск идёт, тег ставится на проверенный TARGET."""
    bash = shutil.which("bash")
    if not bash or os.name == "nt":
        return              # release.yml исполняется на ubuntu; на Windows bash в PATH нет
    root, work, target = _release_fixture(tmp, "forms")
    cp, summary, calls = _run_release_step(root, work, target, bash)
    assert cp.returncode == 0, f"выпуск остановлен:\n{cp.stdout}\n{cp.stderr}"
    assert "только формами issue" in cp.stdout, cp.stdout
    assert "Выпуск создан" in cp.stdout, cp.stdout
    made = calls.read_text(encoding="utf-8")
    create = next((line for line in made.splitlines() if line.startswith("release create")), "")
    assert create, f"gh release create не вызван:\n{made}"
    assert f"--target {target}" in create, f"тег поставлен не на проверенный коммит: {create}"
    assert "Выпуск пропущен" not in summary.read_text(encoding="utf-8")


@test
def test_release_skips_when_a_product_file_moved_master(tmp: Path):
    """Если впереди TARGET есть хоть один продуктовый файл, выпуска нет и тег не ставится."""
    bash = shutil.which("bash")
    if not bash or os.name == "nt":
        return
    root, work, target = _release_fixture(tmp, "product")
    cp, summary, calls = _run_release_step(root, work, target, bash)
    assert cp.returncode == 0, f"отказ должен быть штатным пропуском:\n{cp.stdout}\n{cp.stderr}"
    assert "не только формами issue" in cp.stdout, cp.stdout
    text = summary.read_text(encoding="utf-8")
    assert "Выпуск пропущен: master ушёл вперёд" in text, text
    assert "Тег v1.231.13 не ставился, Release не создавался." in text, text
    assert "release create" not in calls.read_text(encoding="utf-8"), \
        "при продуктовом файле впереди Release всё-таки создан"


@test
def test_release_fast_forwards_master_from_a_release_branch(tmp: Path):
    """Зелёный release/* сам делает fast-forward master, без второго прогона матрицы."""
    bash = shutil.which("bash")
    if not bash or os.name == "nt":
        return
    root, work, target = _release_ff_fixture(tmp)
    cp, _summary, calls = _run_release_step(root, work, target, bash,
                                            branch="release/1.231.13")
    assert cp.returncode == 0, f"выпуск остановлен:\n{cp.stdout}\n{cp.stderr}"
    assert "Fast-forward master" in cp.stdout, cp.stdout
    origin_master = subprocess.run(
        ["git", "--git-dir", str(root / "origin.git"), "rev-parse", "refs/heads/master"],
        capture_output=True, text=True, encoding="utf-8", errors="replace").stdout.strip()
    assert origin_master == target, (origin_master, target)
    assert "release create" in calls.read_text(encoding="utf-8")


@test
def test_release_skips_a_stale_green_run_when_release_branch_moved(tmp: Path):
    """Повторный зелёный прогон прошлого коммита не ставит тег, если ветка ушла вперёд."""
    bash = shutil.which("bash")
    if not bash or os.name == "nt":
        return
    root, work, target = _release_ff_fixture(tmp, release_ahead=True)
    cp, _summary, calls = _run_release_step(root, work, target, bash,
                                            branch="release/1.231.13")
    assert cp.returncode == 0, f"устаревший прогон должен быть штатным пропуском:\n{cp.stdout}\n{cp.stderr}"
    assert "Прогон устарел" in cp.stdout, cp.stdout
    assert "release create" not in calls.read_text(encoding="utf-8"), \
        "устаревший прогон всё-таки создал Release"

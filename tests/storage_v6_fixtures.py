"""Disposable, offline kit and Git fixtures for the RFC 0003 v6 acceptance tests."""
from __future__ import annotations

import hashlib
import io
import json
import os
import re
import shutil
import stat
import subprocess
import sys
import tarfile
from functools import lru_cache
from pathlib import Path
from unittest import SkipTest

from harness import KIT, temp_dir

# Public 1.231.20 snapshot; identical source tree to the pre-rewrite local commit.
LEGACY_COMMIT = "6b8e8669f66cf910000aa41ed5f3de7501b112db"
LEGACY_VERSION = "1.231.20"
META = "AuroraKnowledgeDB/meta"
STATE = ".aurora/state"
CACHE = ".aurora/cache"
OLD_STAMP = f"{META}/aurora_version.txt"
STAMP = f"{STATE}/aurora_version.txt"
LOCK = f"{STATE}/update.lock"
RUNLOG = f"{META}/run_log.md"
NEW_RUNLOG = f"{STATE}/run_log.md"
LEGACY_LOG = b"| kit:list | 2026-10-01 | 0 | 1.231.20 | Analyst | before update | 2 |\r\n"
CARD = "AuroraKnowledgeDB/Concepts/Запасной-насос.md"
CARD_BYTES = "---\ntitle: Запасной насос\ntype: concept\n---\n\nЗапасной насос подаёт воду.\n".encode()
SHARD = f"{META}/kb_updated.d/acceptance.json"
SKILL = ".claude/skills/acceptance/SKILL.md"
REPORT_SUFFIX = "_report_aurora-install.md"
JUNCTION = getattr(stat, "IO_REPARSE_TAG_MOUNT_POINT", -1)

_KIT_CONTENT = (
    "aurora.py", "VERSION", "ENGINE_API", "engine_manifest.txt", "structure_dirs.txt",
    "commands.txt", "command_deps.json", "moc_groups.txt", "start-aurora.bat", "start-aurora.command",
    "README.md", "README.ru.md", "LICENSE", "CHANGELOG.md", "requirements.txt", "aurora.env.local.example",
    "cockpit", "scripts", "connectors", "gitproviders", "docs", "reports", "scaffold", "skills", "templates", "wiki",
)


def put(root: Path, rel: str, data: bytes) -> Path:
    path = root / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    return path


def no_file(root: Path, rel: str) -> bool:
    return not os.path.lexists(root / rel)


def tree(root: Path) -> dict:
    """Paths, types, mode, contents. Includes .git, does not traverse links/junctions."""
    entries = {}
    for path in sorted(root.iterdir()):
        st = path.lstat()
        if stat.S_ISLNK(st.st_mode) or getattr(st, "st_reparse_tag", 0) == JUNCTION:
            entries[path.name] = ("link", os.readlink(path))
        elif stat.S_ISDIR(st.st_mode):
            entries[path.name] = (st.st_mode, tree(path))
        elif stat.S_ISREG(st.st_mode):
            entries[path.name] = (st.st_mode, hashlib.sha256(path.read_bytes()).hexdigest())
        else:
            entries[path.name] = (st.st_mode,)
    return entries


def assert_bytes(root: Path, expected: dict[str, bytes | None]) -> None:
    changed = [rel for rel, want in expected.items()
               if (not no_file(root, rel) if want is None else
                   not (root / rel).is_file() or (root / rel).read_bytes() != want)]
    assert not changed, f"unexpected bytes or path presence: {', '.join(changed)}"


def assert_stamp(root: Path, version: str) -> bytes:
    path = root / STAMP
    assert path.is_file(), f"missing activation stamp: {STAMP}"
    raw = path.read_bytes()
    assert raw.decode("utf-8").strip() == version, f"activation stamp is not {version}"
    return raw


def assert_tree(root: Path, before: dict) -> None:
    now = tree(root)
    changed = [k for k in sorted(before.keys() | now.keys()) if before.get(k) != now.get(k)]
    assert not changed, f"{root.name}: mutated entries: {', '.join(changed)}"


def assert_rc(cp, expected=0) -> None:
    output = cp.stdout + cp.stderr
    assert cp.returncode == expected, f"{Path(cp.args[0]).name} rc={cp.returncode}, expected {expected}\n{output[-2600:]}"


def refusal(cp, paths: tuple[str, ...] = (), *, secret: str = "", reason: str = "") -> None:
    output = cp.stdout + cp.stderr
    assert cp.returncode != 0, f"accepted {paths} (rc=0)\n{output[-850:]}"
    assert "Traceback (most recent call last)" not in output, output[-1200:]
    # The contract specifies the path and a reason, not one exact localization or quoting routine.
    normalized = output.replace("\\", "/")
    if paths:
        assert any(path in normalized for path in paths), f"no diagnostic naming {paths}\n{output[-1200:]}"
    if secret:
        assert secret not in output, "private fixture contents appeared in the diagnostic"
    if reason:
        assert re.search(reason, output, re.IGNORECASE), f"no diagnostic explaining refusal: {reason}"


class Sandbox:
    def __init__(self, tmp: Path):
        self.tmp = tmp.resolve()
        self.home = self.tmp / "home"
        self.home.mkdir()
        self.new_kit = self.tmp / "candidate-kit"
        self.old_kit = self.tmp / "1.231.20-kit"
        self.events = []
        self.log = self.tmp / "observations.jsonl"
        probe = self.tmp / "probe"
        probe.mkdir()
        shutil.copyfile(Path(__file__).with_name("storage_v6_observer.py"), probe / "sitecustomize.py")
        # Do not inherit tokens, Git worktree/index overrides, global Git settings, or Python user packages.
        inherited = {"PATH", "SYSTEMROOT", "WINDIR", "COMSPEC", "PATHEXT", "LANG", "LC_ALL", "LC_CTYPE"}
        self.env = {k: v for k, v in os.environ.items() if k.upper() in inherited}
        for key, subdir in {"HOME": "", "USERPROFILE": "", "APPDATA": "AppData/Roaming",
                            "LOCALAPPDATA": "AppData/Local", "XDG_CONFIG_HOME": ".config",
                            "XDG_CACHE_HOME": ".cache", "XDG_DATA_HOME": ".local/share"}.items():
            self.env[key] = str(self.home / subdir)
        self.env.update(
            PYTHONPATH=str(probe), PYTHONDONTWRITEBYTECODE="1", PYTHONNOUSERSITE="1", PYTHONUTF8="1",
            TMPDIR=str(self.tmp), TEMP=str(self.tmp), TMP=str(self.tmp), AURORA_TESTS_ISOLATED="1",
            # The archived 1.231.20 panel calls getpass.getuser(); on Windows its
            # pwd fallback fails when none of these names is present. Keep the
            # fixture identity explicit instead of depending on the runner.
            USER="acceptance", LOGNAME="acceptance", USERNAME="acceptance",
            AURORA_SHARED_DIR=str(self.home / "machine-shared"), AURORA_MACHINE="acceptance",
            GIT_ALLOW_PROTOCOL="file", GIT_NO_LAZY_FETCH="1", GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull,
            GIT_TERMINAL_PROMPT="0", GIT_OPTIONAL_LOCKS="0", GIT_AUTHOR_NAME="Acceptance fixture",
            GIT_COMMITTER_NAME="Acceptance fixture", GIT_AUTHOR_EMAIL="fixture@localhost",
            GIT_COMMITTER_EMAIL="fixture@localhost",
        )
        config = {"gc.auto": "0", "maintenance.auto": "false", "core.autocrlf": "false",
                  "core.hooksPath": str(self.home / "no-hooks"), "init.templateDir": ""}
        self.env["GIT_CONFIG_COUNT"] = str(len(config))
        for i, (key, val) in enumerate(config.items()):
            self.env[f"GIT_CONFIG_KEY_{i}"] = key
            self.env[f"GIT_CONFIG_VALUE_{i}"] = val

    def _run(self, cmd, cwd: Path, *, env=None, binary=False):
        return subprocess.run([os.fspath(x) for x in cmd], cwd=cwd, env=env or self.env,
                              capture_output=True, stdin=subprocess.DEVNULL, timeout=120, check=False,
                              **({} if binary else {"encoding": "utf-8", "errors": "replace"}))

    def git(self, root: Path, *args, rc=0):
        cp = self._run(["git", *args], root)
        if rc is not None:
            assert_rc(cp, rc)
        return cp

    def py(self, script, *args, cwd: Path, rc=0, watch=None):
        self.log.unlink(missing_ok=True)
        env = self.env
        if watch is not None:
            env = {**env, "AURORA_AC_WATCH": json.dumps(watch), "AURORA_AC_LOG": str(self.log)}
        entry = ["-c", script] if isinstance(script, str) else [script]
        cp = self._run([sys.executable, *entry, *args], cwd, env=env)
        self.events = [json.loads(line) for line in self.log.read_text(encoding="utf-8").splitlines()] \
            if self.log.is_file() else []
        if rc is not None:
            assert_rc(cp, rc)
        return cp

    def candidate(self) -> Path:
        """Read the candidate worktree, including new source modules; never copy private kit settings."""
        if not self.new_kit.exists():
            names = self.git(KIT, "ls-files", "-z", "--cached", "--others", "--exclude-standard", "--", *_KIT_CONTENT)
            self.new_kit.mkdir()
            for name in set(names.stdout.split("\0")) - {""}:
                src = KIT / name
                if src.name.startswith(".env") or src.suffix.lower() in {".pem", ".key"}:
                    continue
                if src.is_file() and not src.is_symlink():
                    dst = self.new_kit / name
                    dst.parent.mkdir(parents=True, exist_ok=True)
                    shutil.copy2(src, dst)
        return self.new_kit

    def legacy(self) -> Path:
        if not self.old_kit.exists():
            selected = os.environ.get("AURORA_STORAGE_V6_SOURCE_GIT")
            source = Path(selected).resolve() if selected else KIT
            present = self.git(source, "cat-file", "-t", LEGACY_COMMIT, rc=None)
            if present.returncode != 0:
                msg = f"1.231.20 ({LEGACY_COMMIT[:8]}) unavailable; set AURORA_STORAGE_V6_SOURCE_GIT to a local checkout"
                if selected is not None or os.environ.get("AURORA_REQUIRE_TAGS") == "1":
                    raise AssertionError(msg)
                raise SkipTest(msg)
            assert present.stdout.strip() == "commit", present.stdout
            cp = self._run(["git", "archive", "--format=tar", LEGACY_COMMIT], source, binary=True)
            assert cp.returncode == 0, cp.stderr.decode("utf-8", "replace")
            self.old_kit.mkdir()
            with tarfile.open(fileobj=io.BytesIO(cp.stdout), mode="r:") as archive:
                if hasattr(tarfile, "data_filter"):
                    archive.extractall(self.old_kit, filter="data")
                else:
                    archive.extractall(self.old_kit)  # exact, pinned release, not an external tarball
            assert (self.old_kit / "VERSION").read_text(encoding="utf-8").strip() == LEGACY_VERSION
        return self.old_kit

    def repo(self, name="Project") -> Path:
        project = self.tmp / name
        project.mkdir()
        self.git(project, "init", "-q", "-b", "main")
        return project

    def commit(self, project: Path) -> None:
        self.git(project, "commit", "-qm", "Fixture snapshot")

    def index(self, project: Path) -> str:
        return self.git(project, "ls-files", "-z", "--stage").stdout

    def ignored(self, project: Path, rel: str) -> bool:
        cp = self.git(project, "check-ignore", "--no-index", "-q", "--", rel, rc=None)
        assert cp.returncode in (0, 1), cp.stderr
        return cp.returncode == 0

    def install(self, project: Path, *args, rc=0):
        return self.py(self.candidate() / "scripts/install_aurora.py", "--target", project,
                       "--name", "Acceptance", "--slug", "Acceptance", *args, cwd=self.tmp, rc=rc)

    def new(self, project: Path, *, kit=None, rc=0, watch=None):
        return self.py((kit or self.candidate()) / "aurora.py", "new", project, "--name", "Acceptance", "--slug",
                       "Acceptance", "--non-interactive", cwd=self.tmp, rc=rc, watch=watch)

    def old_project(self, *, install=False) -> Path:
        if not install:
            source, self.old_kit = _legacy_seed()
            return Path(shutil.copytree(source, self.tmp / "Project"))
        kit = self.legacy()
        project = self.repo()
        self.new(project, kit=kit)
        assert (project / OLD_STAMP).read_text(encoding="utf-8").strip() == LEGACY_VERSION
        assert no_file(project, STAMP), "release fixture is already activated"
        self.git(project, "add", "-A")
        self.commit(project)
        return project

    def update(self, project: Path, *args, rc=0, watch=None):
        return self.py(self.candidate() / "aurora.py", "update", project, "--apply", *args, cwd=self.tmp,
                       rc=rc, watch={"root": str(project), "kit": str(self.new_kit), **(watch or {})})

    def assert_candidate_updater(self) -> None:
        scripts = {Path(e[1]).resolve() for e in self.events if e[0] == "main" and e[1].endswith("aurora_update.py")}
        expected = self.new_kit / "scripts/aurora_update.py"
        assert scripts == {expected}, f"unexpected updater entry point: {scripts}, expected {expected}"


@lru_cache(maxsize=1)
def _legacy_seed() -> tuple[Path, Path]:
    # A real installation, copied (not linked) for each refusal case. Never run an update on the seed.
    sv = Sandbox(temp_dir(prefix="aurora-v6-legacy-"))
    return sv.old_project(install=True), sv.old_kit


def make_link(sv: Sandbox, alias: Path, dest: Path, *, junction=False) -> None:
    if junction:
        if os.name != "nt":
            raise SkipTest("requires a Windows junction")
        cp = sv._run(["cmd.exe", "/d", "/c", "mklink", "/J", alias, dest], sv.tmp)
        assert_rc(cp)
        return
    try:
        alias.symlink_to(dest, target_is_directory=dest.is_dir())
    except OSError as exc:
        if os.name == "nt" and exc.winerror == 1314:
            raise SkipTest("Windows account cannot create symlinks") from exc
        raise

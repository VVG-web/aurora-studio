"""Read-only Git proofs and no-replace copies. Legacy writers stay live."""
from __future__ import annotations

import hashlib
import os
import time
import unicodedata
from contextlib import contextmanager
from dataclasses import dataclass
from functools import cached_property
from string import digits

import project_storage as storage
from project_tree import BoundaryError, ProjectTree, identity, parts_of

STAMP = storage.local_rel(storage.STAMP)
NET = f"{storage.META}/net-runs.d"
STATIC = {f"{storage.META}/{name}": storage.local_rel(name)
          for name in (*storage.STATE_FILES, *storage.CACHE_FILES, storage.STAMP,
                       *(f"graphify/{name}" for name in storage.GRAPHIFY_FILES))}
STATIC[storage.LEGACY_RUNLOG] = storage.local_rel("run_log.md")


class AdmissionError(BoundaryError):
    """The migration did not get permission to advance."""


class BudgetError(AdmissionError):
    """The migration or explicit comparison could not finish within its limits."""


class Budget:
    def __init__(self, *, seconds: int, byte_limit: int):
        self.until = time.monotonic() + seconds
        self.left = byte_limit

    def check(self, rel: str, size: int = 0) -> None:
        if size > self.left or time.monotonic() >= self.until:
            raise BudgetError(rel, "исчерпан лимит времени или объёма сверки")


def _key(path: str) -> str:
    return unicodedata.normalize("NFC", path).casefold()


def _git_output(tree: ProjectTree, path: str, *args: str) -> bytes:
    result = tree.git(*args)
    if result.returncode != 0:
        raise BoundaryError(path, "Git не подтвердил состояние HEAD или индекса")
    return result.stdout


def _head(tree: ProjectTree, path: str) -> bytes:
    result = tree.git("rev-parse", "--verify", "-q", "HEAD^{commit}")
    if result.returncode == 0 and result.stdout.strip():
        return result.stdout.strip()
    # An unborn branch has no HEAD tree. A broken or unreadable HEAD is not proof.
    if result.returncode == 1:
        ref = tree.git("symbolic-ref", "-q", "HEAD")
        if (ref.returncode == 0 and ref.stdout.strip().startswith(b"refs/heads/")
                and tree.git("show-ref", "--verify", "--quiet", os.fsdecode(ref.stdout.strip())).returncode == 1):
            return b""
    raise BoundaryError(path, "Git не подтвердил HEAD")


def _entries(data: bytes) -> dict[str, list[tuple[bytes, ...]]]:
    out: dict[str, list[tuple[bytes, ...]]] = {}
    for row in data.split(b"\0"):
        if row:
            fields, rel = row.split(b"\t", 1)
            out.setdefault(os.fsdecode(rel), []).append(tuple(fields.split()))
    return out


@dataclass
class GitFiles:
    head: dict[str, list[tuple[bytes, ...]]]
    stage: dict[str, list[tuple[bytes, ...]]]

    @classmethod
    def read(cls, tree: ProjectTree, path: str) -> GitFiles:
        head = _head(tree, path)
        commit = _git_output(tree, path, "ls-tree", "-rz", "--full-tree", os.fsdecode(head)) if head else b""
        stage = _git_output(tree, path, "ls-files", "--stage", "-z")
        try:
            return cls(_entries(commit), _entries(stage))
        except ValueError:
            raise BoundaryError(path, "не удалось прочитать списки путей HEAD и индекса") from None

    @cached_property
    def _ownership(self) -> tuple:
        def keys(ref):
            names = {_key(path) for path in ref}
            return names, {parent for path in names for parent in _parents(path)}
        return keys(self.head), keys(self.stage)

    def destination(self, rel: str) -> None:
        key = _key(rel)
        for (files, folders), ref in zip(self._ownership, ("HEAD", "индексе")):
            if key in files or key in folders or any(parent in files for parent in _parents(key)):
                raise AdmissionError(rel, f"назначение уже есть в {ref}")

    @cached_property
    def _stage_paths(self) -> dict[str, set[str]]:
        paths: dict[str, set[str]] = {}
        for path in self.stage:
            paths.setdefault(_key(path), set()).add(path)
        return paths

    def changed_stage(self, rel: str) -> bool:
        staged = self.stage.get(rel)
        if not staged:
            return False
        head = self.head.get(rel)
        return head is None or staged != [(row[0], row[2], b"0") for row in head if len(row) == 3]

    def staged_oid(self, rel: str) -> bytes | None:
        if self._stage_paths.get(_key(rel), set()) - {rel}:
            raise AdmissionError(rel, "неоднозначное написание пути в индексе")
        if not self.changed_stage(rel):
            return None
        staged = self.stage[rel]
        if len(staged) != 1 or len(staged[0]) != 3 or staged[0][2] != b"0" or staged[0][0] not in (b"100644", b"100755"):
            raise AdmissionError(rel, "несовместимая версия в индексе")
        return staged[0][1]

    def source(self, tree: ProjectTree, rel: str, budget: Budget | None = None) -> None:
        oid = self.staged_oid(rel)
        if oid is None:
            return
        try:
            _digest(tree, rel, expected_oid=oid, budget=budget)
        except FileNotFoundError as e:
            raise AdmissionError(rel, "отдельная staged-версия отсутствует в рабочих файлах") from e


def _parents(path: str):
    while "/" in path:
        path = path.rsplit("/", 1)[0]
        yield path


def assert_ignored(tree: ProjectTree, paths: list[str]) -> None:
    if not paths:
        return
    data = b"".join(os.fsencode(rel) + b"\0" for rel in paths)
    cp = tree.git("check-ignore", "--no-index", "-z", "--stdin", data=data)
    if cp.returncode not in (0, 1):
        raise AdmissionError(paths[0], "Git не подтвердил действие ignore")
    ignored = set(cp.stdout.split(b"\0"))
    for rel in paths:
        if os.fsencode(rel) not in ignored:
            raise AdmissionError(rel, "назначение не закрыто действующим ignore")


def check_destinations(tree: ProjectTree, destinations: list[str], git: GitFiles | None = None) -> None:
    if not destinations:
        return
    assert_ignored(tree, destinations)
    files = git if git is not None else GitFiles.read(tree, destinations[0])
    for rel in destinations:
        files.destination(rel)


@contextmanager
def _descriptor(tree: ProjectTree, rel: str):
    fd = tree.open_file(rel, os.O_RDONLY)
    try:
        yield fd
    finally:
        os.close(fd)


def _fingerprint(info) -> tuple[int, int, int]:
    return info.st_size, info.st_mtime_ns, info.st_ctime_ns


def _digest(tree: ProjectTree, rel: str, *, expected_oid: bytes | None = None, copy_to=None,
            budget: Budget | None = None, fd: int | None = None) -> bytes:
    if fd is None:
        with _descriptor(tree, rel) as source:
            return _digest(tree, rel, expected_oid=expected_oid, copy_to=copy_to, budget=budget, fd=source)
    before = tree.verify_fd(rel, fd)
    if budget is not None:
        budget.check(rel, before.st_size)
    digest = hashlib.sha256()
    git_blob = None
    if expected_oid is not None:
        if len(expected_oid) not in (40, 64):
            raise BoundaryError(rel, "неизвестный формат объекта Git")
        git_blob = hashlib.sha1(usedforsecurity=False) if len(expected_oid) == 40 else hashlib.sha256()
        git_blob.update(f"blob {before.st_size}\0".encode("ascii"))
    length = 0
    while True:
        if budget is not None:
            budget.check(rel)
        size = min(1024 * 1024, budget.left + 1) if budget is not None else 1024 * 1024
        chunk = os.read(fd, size)
        if not chunk:
            break
        length += len(chunk)
        if budget is not None:
            budget.check(rel, len(chunk))
            budget.left -= len(chunk)
        digest.update(chunk)
        if git_blob is not None:
            git_blob.update(chunk)
        if copy_to is not None:
            copy_to.write(chunk)
    if length != before.st_size or _fingerprint(before) != _fingerprint(tree.verify_fd(rel, fd)):
        raise BoundaryError(rel, "файл менялся при чтении")
    if budget is not None:
        budget.check(rel)
    if git_blob is not None and git_blob.hexdigest().encode("ascii") != expected_oid:
        raise AdmissionError(rel, "отдельная staged-версия отличается от HEAD и рабочих байтов")
    return digest.hexdigest().encode("ascii")


@dataclass(frozen=True)
class Copy:
    source: str
    destination: str


def legacy_destination(path: str) -> str | None:
    if path in STATIC:
        return STATIC[path]
    parent, _, name = path.rpartition("/")
    net, _, shard = parent.rpartition("/")
    if net == NET and "-" in shard and name.endswith(".json"):
        parts_of(path)
        return storage.local_rel(f"net-runs.d/{shard}/{name}")
    if parent == storage.LEGACY_REPORTS and storage.INSTALL_REPORT.fullmatch(name):
        return storage.local_rel(f"install-reports/{name}")
    return None


def _snapshots(tree: ProjectTree, net: str):
    for shard in tree.listing(net):
        if "-" in shard:
            yield from (f"{net}/{shard}/{name}" for name in tree.listing(f"{net}/{shard}") if name.endswith(".json"))


def _reports(tree: ProjectTree, directory: str):
    yield from (f"{directory}/{name}" for name in tree.listing(directory) if storage.INSTALL_REPORT.fullmatch(name))


def tracked_sources(git: GitFiles) -> list[str]:
    return [rel for rel in sorted(set(git.head) | set(git.stage))
            if legacy_destination(rel) or legacy_destination(_known_case(rel))]


def _known_case(rel: str) -> str:
    for prefix in (storage.META + "/", storage.LEGACY_REPORTS + "/"):
        if rel[:len(prefix)].casefold() == prefix.casefold():
            return prefix + rel[len(prefix):].casefold()
    return rel.casefold()


def legacy_inventory(tree: ProjectTree, git: GitFiles | None = None) -> list[Copy]:
    """Only named Aurora outputs; nothing recursive or from shared shards."""
    names = [*STATIC, *_snapshots(tree, NET), *_reports(tree, storage.LEGACY_REPORTS)]
    if git is not None:
        names.extend(_known_case(rel) if legacy_destination(rel) is None else rel
                     for rel in tracked_sources(git) if rel in git.stage and git.changed_stage(rel))
    entries = []
    for old in dict.fromkeys(names):
        if tree.check_file(old) is not None or git is not None and git.changed_stage(old):
            dest = legacy_destination(old)
            if dest is not None:
                entries.append(Copy(old, dest))
        elif git is not None:
            git.staged_oid(old)  # a differently spelled staged file does not prove absence
    return entries


def _case_alias(tree: ProjectTree, rel: str, admitted: set[str], siblings: dict[str, list[str]]) -> str | None:
    """A distinct file whose name differs from `rel` only by spelling.

    A case-insensitive disk returns one stored spelling for both names; equal
    identities mean the same file and are fine. A distinct file means two
    claims on one destination: the migration cannot tell its copy from a
    foreign snapshot, so it stops instead of guessing.
    """
    parent, _, _name = rel.rpartition("/")
    info = tree.check_file(rel)
    for name in siblings.get(_key(rel), []):
        alias = f"{parent}/{name}" if parent else name
        if alias == rel or alias in admitted:
            continue
        other = tree.check_file(alias)
        same = (info is not None and other is not None and info.st_ino and other.st_ino
                and (info.st_dev, info.st_ino) == (other.st_dev, other.st_ino))
        if other is not None and not same:
            return alias
    return None


def check_paths(tree: ProjectTree, entries: list[Copy], *, verify_ownership: bool = False) -> list[str]:
    admitted = {entry.destination for entry in entries}
    graphify = storage.local_rel("graphify")
    net = storage.local_rel("net-runs.d")
    reports = storage.local_rel("install-reports")
    tree.check_dir(graphify)
    targets = dict.fromkeys((*STATIC.values(), *[e.destination for e in entries],
                             *_snapshots(tree, net), *_reports(tree, reports)))
    for rel in targets:
        existing = tree.check_file(rel)
        if verify_ownership and existing is not None and rel != STAMP and rel not in admitted:
            raise AdmissionError(rel, "локальная копия без подтверждённого прежнего источника")
    if verify_ownership:
        families: dict[str, set[str]] = {}
        for rel in targets:
            parent, _, name = rel.rpartition("/")
            families.setdefault(parent, set()).add(name)
        for parent, names in families.items():
            siblings: dict[str, list[str]] = {}
            for name in tree.listing(parent):
                siblings.setdefault(_key(f"{parent}/{name}" if parent else name), []).append(name)
            for name in names:
                rel = f"{parent}/{name}" if parent else name
                alias = _case_alias(tree, rel, admitted, siblings)
                if alias is not None:
                    raise AdmissionError(alias, "неоднозначное написание локального пути")
    return list(targets)


def _report_pattern_intersects(pattern: str, prefix: str) -> bool:
    """A sufficient proof of disjointness, not a second implementation of Git precedence.

    Follow possible offsets in the fixed path with digit slots. Ambiguous Git
    character classes and globstars overapproximate, so they cannot hide an override.
    Directory-only rules cannot reinclude a file matched by the root report rule.
    """
    pattern = pattern.rstrip(" ").casefold()
    if not pattern or pattern.endswith("/"):
        return False
    if not pattern.startswith("/") and "/" not in pattern:
        prefix = ""
    suffix = storage.REPORT_SUFFIX
    letters = [*prefix, *(digits,) * 4, "-", *(digits,) * 2, "-", *(digits,) * 2, *suffix]
    offsets = {0}
    i = int(pattern.startswith("/"))
    while offsets and i < len(pattern):
        c = pattern[i]
        i += 1
        if c == "*":
            cross = i < len(pattern) and pattern[i] == "*"
            while i < len(pattern) and pattern[i] == "*":
                i += 1
            if cross and i < len(pattern) and pattern[i] == "/":
                i += 1  # **/ can match zero directories
            stop = len(letters)
            offsets = set().union(*(range(start, stop + 1 if cross else next(
                (j + 1 for j in range(start, stop) if letters[j] == "/"), stop + 1)) for start in offsets))
            continue
        if c == "[":
            start = i + int(i < len(pattern) and pattern[i] in "!^")
            start += int(start < len(pattern) and pattern[start] == "]")
            end = pattern.find("]", start)
            if end < 0 or any(mark in pattern[i:end] for mark in "[\\"):
                return True  # an unfamiliar class cannot prove disjointness
            c, i = "?", end + 1  # overapproximate the class with one non-slash character
        elif c == "\\" and i < len(pattern):
            literal, i = pattern[i], i + 1
            offsets = {pos + 1 for pos in offsets if pos < len(letters) and literal in letters[pos]}
            continue
        offsets = {pos + 1 for pos in offsets if pos < len(letters)
                   and ((c == "?" and letters[pos] != "/") or c in letters[pos])}
    return len(letters) in offsets


def check_report_rules(tree: ProjectTree, *, installing: bool = False) -> None:
    """The managed rooted rule covers each future date unless a more specific rule reopens it."""
    for folder in ("", "Artifacts/", storage.LEGACY_REPORTS + "/"):
        rel = folder + ".gitignore"
        try:
            lines = tree.read(rel, limit=256 * 1024).decode("utf-8-sig", "surrogateescape").split("\n")
        except FileNotFoundError:
            lines = []
        lines = [line.removesuffix("\r") for line in lines]
        if not folder:
            rule = storage.LEGACY_REPORT_IGNORE
            last = max((i for i, line in enumerate(lines) if line == rule), default=-1)
            if last == -1 and not installing:
                raise AdmissionError(rel, f"нет точного правила для будущих отчётов: {rule}")
            lines = lines[last + 1:]
        prefix = (storage.LEGACY_REPORTS + "/").removeprefix(folder).casefold()
        later_ignores = set()
        for line in reversed(lines):
            if line.startswith("!") and line[1:] not in later_ignores and _report_pattern_intersects(line[1:], prefix):
                raise AdmissionError(rel, f"правило {line!a} может открыть старый датированный отчёт в Git")
            if line and not line.startswith(("!", "#")):
                later_ignores.add(line)


def check_legacy_ignore(tree: ProjectTree, entries: list[Copy], tracked: list[str]) -> None:
    excluded = set(tracked)
    report = f"{storage.LEGACY_REPORTS}/2099-12-31{storage.REPORT_SUFFIX}"
    paths = [*STATIC, *(entry.source for entry in entries), f"{NET}/", f"{storage.META}/graphify/", report]
    assert_ignored(tree, [rel for rel in dict.fromkeys(paths) if rel not in excluded])
    check_report_rules(tree)


def pair_digests(tree: ProjectTree, entry: Copy, budget: Budget, *, expected_oid: bytes | None = None) -> tuple[bytes, bytes]:
    """Hold both descriptors at once; verify native identities and require a private destination."""
    with _descriptor(tree, entry.source) as old, _descriptor(tree, entry.destination) as new:
        old_info = tree.verify_fd(entry.source, old)
        new_info = tree.verify_fd(entry.destination, new)
        if identity(old_info) == identity(new_info) or new_info.st_nlink != 1:
            raise AdmissionError(entry.destination, f"копия не независима от {entry.source!a}: жёсткая ссылка")
        old_digest = _digest(tree, entry.source, fd=old, budget=budget, expected_oid=expected_oid)
        new_digest = _digest(tree, entry.destination, fd=new, budget=budget)
        old_after, new_after = tree.verify_fd(entry.source, old), tree.verify_fd(entry.destination, new)
        if new_after.st_nlink != 1:
            raise AdmissionError(entry.destination, "копия перестала быть независимым файлом")
        for rel, before, after in ((entry.source, old_info, old_after), (entry.destination, new_info, new_after)):
            if _fingerprint(before) != _fingerprint(after):
                raise AdmissionError(rel, "файл менялся при сверке пары")
        return old_digest, new_digest


def _verify_copy(tree: ProjectTree, entry: Copy, budget: Budget, *, expected_oid: bytes | None = None) -> str:
    try:
        old, new = pair_digests(tree, entry, budget, expected_oid=expected_oid)
    except FileNotFoundError as e:
        raise AdmissionError(entry.source, f"источник или копия {entry.destination!a} исчезли") from e
    if old != new:
        raise AdmissionError(entry.source, f"байты не совпадают с копией {entry.destination!a}")
    return old.decode("ascii")


def verify_admission(tree: ProjectTree, entries: list[Copy], git: GitFiles, budget: Budget, *,
                     compare_existing: bool = True) -> None:
    check_destinations(tree, check_paths(tree, entries, verify_ownership=True), git)
    first: dict[str, str] = {}
    for entry in entries:
        budget.check(entry.source)
        git.source(tree, entry.source, budget)
        prior = first.setdefault(_key(entry.destination), entry.source)
        if prior != entry.source and _digest(tree, prior, budget=budget) != _digest(tree, entry.source, budget=budget):
            raise AdmissionError(entry.source, f"байты отличаются от другого источника {prior!a}")
        if compare_existing and entry.destination != STAMP and tree.check_file(entry.destination):
            _verify_copy(tree, entry, budget)


def prepare_copies(tree: ProjectTree, entries: list[Copy], budget: Budget) -> None:
    """Publish only new files; the final verification builds the baseline."""
    for entry in entries:
        if entry.destination == STAMP:
            continue  # only the final version stamp can switch the layout
        try:
            tree.write(entry.destination, lambda out, source=entry.source: _digest(tree, source, copy_to=out, budget=budget),
                       exclusive=True, mode=0o600)
        except FileExistsError:
            continue  # do not replace a retry's copy (or a concurrently published file)
        except FileNotFoundError as e:
            raise AdmissionError(entry.source, "источник исчез при копировании") from e


def verified_baseline(tree: ProjectTree, entries: list[Copy], budget: Budget, git: GitFiles) -> list[dict]:
    return [{"old": entry.source, "sha256": _verify_copy(tree, entry, budget, expected_oid=git.staged_oid(entry.source))}
            for entry in entries if entry.destination != STAMP]

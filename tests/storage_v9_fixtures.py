"""Assertions for the v9 cutover. No migration or panel behavior is implemented here."""
from __future__ import annotations

import hashlib
import json
import os
from dataclasses import dataclass

from storage_v6_fixtures import (
    NEW_RUNLOG,
    OLD_STAMP,
    REPORT_SUFFIX,
    RUNLOG,
    STATE,
    assert_bytes,
)


@dataclass(frozen=True)
class Receipt:
    rel: str
    data: bytes
    identity: tuple[int, int, int]

    def assert_unchanged(self, root, events=()):
        assert_bytes(root, {self.rel: self.data})
        assert _identity(root / self.rel) == self.identity, "comparison baseline was replaced or written again"
        assert not any(event[0] == "state-publish" and event[1] == self.rel for event in events), events


def _identity(path):
    st = path.stat()
    return st.st_dev, st.st_ino, st.st_mtime_ns


def assert_independent(root, pairs):
    for old, new in pairs.items():
        assert not os.path.samefile(root / old, root / new), f"{old} and {new} alias the same file"


def untrack_fixture_sources(sv, root, *paths):
    """Prepare the ordinary untracked-source case in the disposable 1.231.20 repo only."""
    sv.git(root, "rm", "--cached", "--force", "--ignore-unmatch", "--", *paths)
    changed = sv.git(root, "diff", "--cached", "--quiet", rc=None)
    assert changed.returncode in (0, 1), changed.stderr
    if changed.returncode == 1:
        sv.commit(root)
    assert not sv.git(root, "ls-files", "--", *paths).stdout


def untrack_release_outputs(sv, root):
    reports = list(report_pairs(root))
    untrack_fixture_sources(sv, root, OLD_STAMP, RUNLOG, *reports)
    return reports


def report_pairs(root):
    return {path.relative_to(root).as_posix(): f"{STATE}/install-reports/{path.name}"
            for path in (root / "Artifacts/reports").glob(f"*{REPORT_SUFFIX}")}


def assert_dry_add(sv, root, *, local, shared):
    before = sv.index(root)
    out = sv.git(root, "-c", "core.quotePath=false", "add", "--dry-run", "-A").stdout
    assert sv.index(root) == before
    for rel in sorted(local):
        assert sv.ignored(root, rel), f"effective ignore does not cover {rel}"
        assert f"'{rel}'" not in out, f"dry-run would stage {rel}"
    for rel in sorted(shared):
        assert not sv.ignored(root, rel) and f"'{rel}'" in out, f"shared path not stageable: {rel}"


def git_snapshot(sv, root):
    return (sv.git(root, "rev-parse", "HEAD").stdout, sv.index(root), (root / ".git/index").read_bytes())


def _matches_baseline(data, expected):
    # A row names the legacy file. Its new path follows the independent RFC pair
    # map supplied by each case, not a second field in the record or the product parser.
    try:
        rows = json.loads(data)
    except (ValueError, RecursionError):
        return False
    if not isinstance(rows, list) or len(rows) != len(expected):
        return False
    seen = {}
    for row in rows:
        if (not isinstance(row, dict) or set(row) != {"old", "sha256"}
                or not isinstance(row["old"], str) or row["old"] in seen):
            return False
        seen[row["old"]] = row["sha256"]
    return seen == expected


def _observed_baselines(root, candidates, expected):
    for rel in candidates:
        path = root / rel
        if path.is_file() and not path.is_symlink():
            data = path.read_bytes()
            if _matches_baseline(data, expected):
                yield Receipt(rel, data, _identity(path))


def assert_receipt(sv, root, pairs, contents, *, secret=()):
    boundary = next((i for i, e in enumerate(sv.events) if e[0] == "publish" and not e[4]), None)
    assert boundary is not None, "no first atomic stamp publication observed"
    assert set(pairs) == set(contents), "receipt expectations do not describe the same inventory"
    assert not sv.events[boundary][3], "an expected pair did not match at first stamp publication"
    expected = {old: hashlib.sha256(contents[old]).hexdigest() for old in pairs}
    before = sv.events[:boundary]
    prior = {event[1]: event[2] for event in before if event[0] == "state-publish"}
    found = list(_observed_baselines(root, prior, expected))
    assert len(found) == 1, f"expected one atomic baseline for {list(pairs)} before stamp, observed {prior}"
    receipt = found[0]
    digest = hashlib.sha256(receipt.data).hexdigest()
    assert prior[receipt.rel] == digest, "published comparison baseline was not retained"
    assert ["state-at-stamp", receipt.rel, digest, 0] in before, "baseline was not retained and ignored at stamp"
    assert receipt.rel.startswith(STATE + "/") and sv.ignored(root, receipt.rel), receipt.rel
    assert not sv.git(root, "ls-files", "--", receipt.rel).stdout
    assert not sv.git(root, "ls-tree", "-r", "--name-only", "HEAD", "--", receipt.rel).stdout
    assert all(value not in receipt.data for value in secret), "baseline embeds fixture contents"
    assert all(not contents[old] or contents[old] not in receipt.data for old in pairs), "baseline embeds source bytes"
    return receipt


def write_panel_log(sv, root, kit, label, *, legacy):
    active, inactive = (RUNLOG, NEW_RUNLOG) if legacy else (NEW_RUNLOG, RUNLOG)
    other = root / inactive
    before = other.read_bytes() if other.is_file() else None
    sv.py('''
import sys
sys.path.insert(0, sys.argv[1] + "/cockpit")
import aurora_cockpit as panel
panel.write_runlog(sys.argv[2], "kit:list", 0, sys.argv[3], secs=6)
''', kit, root, label, cwd=root)
    assert label.encode() in (root / active).read_bytes(), f"writer did not reach {active}"
    assert_bytes(root, {inactive: before})
    return (root / active).read_bytes()


def legacy_stamp(root):
    return (root / OLD_STAMP).read_bytes()

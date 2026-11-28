"""Acceptance of the public v9 cutover, its source ignore policy and file identities."""
from __future__ import annotations

import os
import re
from pathlib import Path
from unittest import TestCase

from harness import test
from storage_v6_fixtures import (
    LEGACY_LOG,
    LEGACY_VERSION,
    NEW_RUNLOG,
    OLD_STAMP,
    REPORT_SUFFIX,
    RUNLOG,
    STAMP,
    STATE,
    Sandbox,
    assert_bytes,
    assert_rc,
    assert_stamp,
    no_file,
    put,
    refusal,
)
from storage_v9_fixtures import (
    assert_dry_add,
    assert_independent,
    assert_receipt,
    git_snapshot,
    untrack_fixture_sources,
    untrack_release_outputs,
    write_panel_log,
)

REPORT_DIR = "Artifacts/reports"
FUTURE_DATE = "2099-07-17"
FUTURE = f"{REPORT_DIR}/{FUTURE_DATE}{REPORT_SUFFIX}"
SHARED = f"{REPORT_DIR}/{FUTURE_DATE}_report_team.md"
PRIVATE_MARKER = b"local acceptance source, not a status message"
WATCH = {"v9": True, "copies": {RUNLOG: NEW_RUNLOG}}
RECEIPT_CONTROL = f"{STATE}/observer-control/baseline.json"
_CONTROL_PROGRAM = '''
import hashlib, json, sys
from pathlib import Path
kit, root, receipt, old, stamp, mode = sys.argv[1:]
sys.path.insert(0, kit + "/scripts")
from project_tree import ProjectTree
from install_aurora import install_ignore
project = Path(root)
content = (project / old).read_bytes()
digest = hashlib.sha256(content if mode != "wrong" else b"wrong input").hexdigest()
row = {"old": old, "sha256": digest}
if mode == "extra":
    row["new"] = ".aurora/state/run_log.md"
data = json.dumps([row]).encode()
with ProjectTree(project) as tree:
    install_ignore(tree)
    if mode not in ("missing", "late"):
        tree.write(receipt, data, exclusive=True)
    tree.write(stamp, (Path(kit) / "VERSION").read_bytes(), exclusive=True)
    if mode == "late":
        tree.write(receipt, data, exclusive=True)
'''


def _install_report(project):
    reports = list((project / REPORT_DIR).glob(f"*{REPORT_SUFFIX}"))
    assert len(reports) == 1, reports
    return reports[0].relative_to(project).as_posix()


@test
def test_storage_v9_ordinary_update_keeps_both_real_writers_and_excludes_future_install_report(tmp: Path):
    sv = Sandbox(tmp)
    project = sv.old_project()
    report = _install_report(project)
    destination = f"{STATE}/install-reports/{Path(report).name}"
    pairs = {RUNLOG: NEW_RUNLOG, report: destination}
    untrack_fixture_sources(sv, project, OLD_STAMP, RUNLOG, report)
    old_stamp = (project / OLD_STAMP).read_bytes()
    old_report = (project / report).read_bytes() + b"\n" + PRIVATE_MARKER
    put(project, report, old_report)
    log = write_panel_log(sv, project, sv.legacy(), "real-old-writer-before-update", legacy=True)
    put(project, SHARED, b"# Shared report from the same day\n")
    assert no_file(project, FUTURE) and all(no_file(project, path) for path in pairs.values())
    before = git_snapshot(sv, project)

    cp = sv.update(project, rc=None, watch={"copies": pairs, "v9": True,
                                           "legacy_ignores": [OLD_STAMP, *pairs, FUTURE],
                                           "future_report": [str(sv.legacy()), FUTURE_DATE]})
    sv.assert_candidate_updater()
    assert git_snapshot(sv, project) == before, "update wrote HEAD or index"
    assert_rc(cp)
    version = (sv.candidate() / "VERSION").read_text(encoding="utf-8").strip()
    stamp = assert_stamp(project, version)
    assert ["publish", version, True, [], False, LEGACY_VERSION] in sv.events, sv.events
    assert ["legacy-ignores", dict.fromkeys((OLD_STAMP, *pairs, FUTURE), 0)] in sv.events, sv.events
    assert ["late-report", 0, True, False, 0] in sv.events, "late archived report not observed and ignored before stamp"
    assert b"Aurora install report" in (project / FUTURE).read_bytes()
    assert_bytes(project, {OLD_STAMP: old_stamp, RUNLOG: log, NEW_RUNLOG: log, report: old_report, destination: old_report})
    assert_independent(project, pairs)
    receipt = assert_receipt(sv, project, pairs, {RUNLOG: log, report: old_report}, secret=(PRIVATE_MARKER,))
    assert_dry_add(sv, project, local={*pairs, *pairs.values(), OLD_STAMP, STAMP, FUTURE, receipt.rel}, shared={SHARED})

    old_active = write_panel_log(sv, project, sv.legacy(), "real-old-writer-after-update", legacy=True)
    new_active = write_panel_log(sv, project, sv.candidate(), "real-new-writer-after-update", legacy=False)
    assert old_active != new_active
    future_report = (project / FUTURE).read_bytes()
    sv.update(project, watch={"copies": pairs, "v9": True})
    assert not any(e[0] == "remove" for e in sv.events), sv.events
    assert_bytes(project, {RUNLOG: old_active, NEW_RUNLOG: new_active, OLD_STAMP: old_stamp, STAMP: stamp,
                           report: old_report, destination: old_report, FUTURE: future_report})
    assert_independent(project, pairs)
    receipt.assert_unchanged(project, sv.events)
    assert git_snapshot(sv, project) == before, "repeat wrote HEAD or index"
    assert_dry_add(sv, project, local={*pairs, *pairs.values(), OLD_STAMP, STAMP, FUTURE, receipt.rel}, shared={SHARED})


def _refuses_legacy_negation(tmp, *, rule_file, rule, source, names):
    sv = Sandbox(tmp)
    project = sv.old_project()
    put(project, RUNLOG, LEGACY_LOG)
    untrack_fixture_sources(sv, project, RUNLOG, OLD_STAMP, _install_report(project))
    prior = project / rule_file
    user_rule = (prior.read_bytes() if prior.is_file() else b"") + b"\n" + rule + b"\n"
    put(project, rule_file, user_rule)
    original = (project / OLD_STAMP).read_bytes()
    before = git_snapshot(sv, project)
    assert not sv.ignored(project, source), f"invalid fixture negation for {source}"
    verbose = sv.git(project, "check-ignore", "--no-index", "-v", "--", source, rc=None)
    assert rule.decode() in verbose.stdout, verbose.stdout + verbose.stderr

    cp = sv.update(project, rc=None, watch=WATCH)
    sv.assert_candidate_updater()
    assert git_snapshot(sv, project) == before
    assert_bytes(project, {STAMP: None, OLD_STAMP: original, RUNLOG: LEGACY_LOG, rule_file: user_rule})
    assert not any(e[0] == "publish" for e in sv.events), sv.events
    refusal(cp, names, reason=r"ignore|игнор|исключ")


@test
def test_storage_v9_existing_legacy_ignore_override_refuses_before_stamp(tmp: Path):
    _refuses_legacy_negation(tmp, rule_file=str(Path(RUNLOG).parent / ".gitignore"),
                             rule=b"!/run_log.md", source=RUNLOG, names=(RUNLOG,))


@test
def test_storage_v9_future_legacy_report_ignore_override_refuses_before_stamp(tmp: Path):
    _refuses_legacy_negation(tmp, rule_file=f"{REPORT_DIR}/.gitignore", rule=b"!/*_report_aurora-install.md",
                             source=FUTURE, names=(REPORT_SUFFIX, f"{REPORT_DIR}/.gitignore"))


@test
def test_storage_v9_tracked_sources_warn_without_unstaging_or_hiding_git_visibility(tmp: Path):
    sv = Sandbox(tmp)
    project = sv.old_project()
    report = _install_report(project)
    sources = (RUNLOG, report)
    put(project, RUNLOG, LEGACY_LOG)
    sv.git(project, "add", "-f", "--", *sources)
    sv.commit(project)
    before = git_snapshot(sv, project)
    previous = {rel: (project / rel).read_bytes() for rel in (OLD_STAMP, *sources)}
    cp = sv.update(project, rc=None, watch={**WATCH, "notice": True})
    sv.assert_candidate_updater()
    assert_bytes(project, previous)
    assert git_snapshot(sv, project) == before
    assert all(sv.git(project, "ls-files", "--", rel).stdout.strip() == rel for rel in sources)
    output = cp.stdout + cp.stderr
    if not no_file(project, STAMP):
        notes = [e[1] for e in sv.events if e[0] == "before-stamp-output"]
        output = notes[0] if notes else ""
    assert re.search(r"track|отслеж|(?:остан|уже)[^\n]*\bGit\b", output, re.IGNORECASE), output or cp.stdout + cp.stderr
    normalized = output.replace("\\", "/")
    assert all(rel in normalized for rel in sources), normalized
    assert not re.search(r"все (?:локальные )?файлы (?:изолированы|скрыты)|all (?:local )?files (?:isolated|ignored)",
                         cp.stdout + cp.stderr, re.IGNORECASE)
    write_panel_log(sv, project, sv.legacy(), "still-tracked-after-update", legacy=True)
    dry = sv.git(project, "add", "--dry-run", "-A").stdout
    assert f"'{RUNLOG}'" in dry, "fixture tracked source should still be stageable despite ignore"
    assert git_snapshot(sv, project) == before


@test
def test_storage_v9_hardlinked_source_and_destination_are_refused_on_repeat(tmp: Path):
    sv = Sandbox(tmp)
    project = sv.old_project()
    untrack_release_outputs(sv, project)
    source = put(project, RUNLOG, LEGACY_LOG)
    target = project / NEW_RUNLOG
    target.parent.mkdir(parents=True, exist_ok=True)
    os.link(source, target)
    before = git_snapshot(sv, project)
    old_stamp = (project / OLD_STAMP).read_bytes()
    identity = source.stat()
    assert identity.st_nlink == 2 and target.samefile(source), "fixture not a shared inode"
    for _ in range(2):
        cp = sv.update(project, rc=None, watch=WATCH)
        sv.assert_candidate_updater()
        assert git_snapshot(sv, project) == before
        assert_bytes(project, {STAMP: None, OLD_STAMP: old_stamp, RUNLOG: LEGACY_LOG, NEW_RUNLOG: LEGACY_LOG})
        assert target.samefile(source) and os.path.samestat(identity, source.stat()), "alias replaced by the updater"
        assert not any(e[0] == "publish" for e in sv.events), sv.events
        refusal(cp, (RUNLOG, NEW_RUNLOG), reason=r"hard.?link|ж[её]стк|один.*файл|независим|alias|идентич")


@test
def test_storage_v9_unattested_file_identity_does_not_activate_or_replace_either_file(tmp: Path):
    sv = Sandbox(tmp)
    project = sv.old_project()
    untrack_release_outputs(sv, project)
    old_stamp = (project / OLD_STAMP).read_bytes()
    files = [put(project, rel, LEGACY_LOG) for rel in (RUNLOG, NEW_RUNLOG)]
    assert_independent(project, WATCH["copies"])
    identities = [path.stat() for path in files]
    before = git_snapshot(sv, project)
    cp = sv.update(project, rc=None, watch={**WATCH, "file_identity": True})
    sv.assert_candidate_updater()
    assert ["file-identity", RUNLOG, True] in sv.events, "the actual source descriptor was never checked"
    assert_bytes(project, {STAMP: None, OLD_STAMP: old_stamp, RUNLOG: LEGACY_LOG, NEW_RUNLOG: LEGACY_LOG})
    for path, original in zip(files, identities):
        current = path.stat()
        assert os.path.samestat(original, current) and current.st_mtime_ns == original.st_mtime_ns, path
    assert git_snapshot(sv, project) == before
    refusal(cp, (RUNLOG, NEW_RUNLOG), reason=r"identity|идентич|независим")


@test
def test_storage_v9_elapsed_comparison_budget_before_stamp_defers_without_losing_either_version(tmp: Path):
    sv = Sandbox(tmp)
    project = sv.old_project()
    untrack_release_outputs(sv, project)
    old_stamp = (project / OLD_STAMP).read_bytes()
    for rel in (RUNLOG, NEW_RUNLOG):
        put(project, rel, LEGACY_LOG)
    before = git_snapshot(sv, project)
    cp = sv.update(project, rc=None, watch={**WATCH, "expire_comparison": True})
    sv.assert_candidate_updater()
    assert ["comparison-clock-expired", RUNLOG] in sv.events, "clock jump must follow an actual source read"
    assert not any(e[0] == "publish" for e in sv.events), sv.events
    assert_bytes(project, {STAMP: None, OLD_STAMP: old_stamp, RUNLOG: LEGACY_LOG, NEW_RUNLOG: LEGACY_LOG})
    assert git_snapshot(sv, project) == before
    refusal(cp, (RUNLOG, NEW_RUNLOG), reason=r"бюджет|лимит|deadline|timeout|time.*limit|истекло.*время")


@test
def test_storage_v9_byte_budget_before_stamp_preserves_matching_files_and_refuses_activation(tmp: Path):
    sv = Sandbox(tmp)
    project = sv.old_project()
    for report in untrack_release_outputs(sv, project):
        (project / report).unlink()
    old_stamp = (project / OLD_STAMP).read_bytes()
    data = LEGACY_LOG * 32
    for rel in (RUNLOG, NEW_RUNLOG):
        put(project, rel, data)
    before = git_snapshot(sv, project)
    # Each file can be read alone. The combined input does not fit the updater's reduced test budget.
    limit = 2 * len(data) - 1
    cp = sv.update(project, rc=None, watch={**WATCH, "migration_byte_limit": limit})
    sv.assert_candidate_updater()
    assert ["migration-byte-limit", limit] in sv.events, "the real updater did not receive the test budget"
    assert not any(e[0] == "publish" for e in sv.events), sv.events
    assert_bytes(project, {STAMP: None, OLD_STAMP: old_stamp, RUNLOG: data, NEW_RUNLOG: data})
    assert git_snapshot(sv, project) == before
    refusal(cp, (RUNLOG, NEW_RUNLOG), reason=r"бюджет|лимит|budget|byte.*limit")


@test
def test_storage_v9_atomic_observer_positive_control_runs_archived_writers_before_real_primitive(tmp: Path):
    sv = Sandbox(tmp)
    project = sv.old_project()
    for rel in (RUNLOG, NEW_RUNLOG):
        put(project, rel, LEGACY_LOG)
    kit = sv.candidate()
    cp = sv.py(_CONTROL_PROGRAM, kit, project, RECEIPT_CONTROL, RUNLOG, STAMP, "valid", cwd=sv.tmp, rc=None,
               watch={**WATCH, "root": str(project), "kit": str(kit), "publish_writer": str(sv.legacy()),
                      "future_report": [str(sv.legacy()), FUTURE_DATE]})
    assert_rc(cp)
    assert ["late-writer", 0, True] in sv.events, sv.events
    # On the v6 base the future path is not ignored. This control checks only the real writer and
    # the pre-stamp observation, not acceptance of ignore policy or of fabricated activation.
    assert any(e[:4] == ["late-report", 0, True, False] for e in sv.events), sv.events
    receipt = assert_receipt(sv, project, WATCH["copies"], {RUNLOG: LEGACY_LOG})
    assert receipt.rel == RECEIPT_CONTROL
    assert_bytes(project, {NEW_RUNLOG: LEGACY_LOG})


@test
def test_storage_v9_baseline_observer_rejects_missing_wrong_extra_and_late_atomic_records(tmp: Path):
    sv = Sandbox(tmp)
    kit = sv.candidate()
    for mode, expected in {
        "missing": ["publish"], "wrong": ["state-publish", "publish"],
        "extra": ["state-publish", "publish"], "late": ["publish", "state-publish"],
    }.items():
        project = sv.repo(mode)
        for rel in (RUNLOG, NEW_RUNLOG):
            put(project, rel, LEGACY_LOG)
        sv.py(_CONTROL_PROGRAM, kit, project, RECEIPT_CONTROL, RUNLOG, STAMP, mode, cwd=sv.tmp,
              watch={**WATCH, "root": str(project), "kit": str(kit)})
        events = [e[0] for e in sv.events if e[0] == "publish" or e[:2] == ["state-publish", RECEIPT_CONTROL]]
        assert events == expected, f"{mode}: {events}"
        with TestCase().assertRaisesRegex(AssertionError, "expected one atomic baseline"):
            assert_receipt(sv, project, WATCH["copies"], {RUNLOG: LEGACY_LOG})


@test
def test_release_cached_dirs_keeps_the_project_root_handle(tmp: Path):
    """The project root is a cached child of the volume anchor, not an anchor.

    Closing it before relayout leaves `self._fd` stale; the next check_root or
    write fails on Windows with "handle is invalid". The fake backend reproduces
    the cache shape without needing Windows.
    """
    from project_tree import ProjectTree

    class Backend:
        def __init__(self):
            self._dirs = {
                (None, "C:\\"): ("anchor", 1),
                (1, "project"): ("root", 7),
                (7, "sub"): ("sub", 9),
            }
            self.closed = []

        def close_handle(self, handle):
            self.closed.append(handle)

    tree = object.__new__(ProjectTree)
    tree._fd = 7
    tree._win = Backend()
    tree.release_cached_dirs()
    assert tree._win.closed == [9], tree._win.closed
    assert set(tree._win._dirs) == {(None, "C:\\"), (1, "project")}, tree._win._dirs

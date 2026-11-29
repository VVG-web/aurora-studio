"""State preservation (v6) and deterministic acceptance at publication cut points (v9)."""
from __future__ import annotations

import hashlib
import json
import os
import re
from pathlib import Path

from harness import test
from storage_v6_fixtures import (
    CACHE,
    LEGACY_LOG,
    LEGACY_VERSION,
    META,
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
    make_link,
    no_file,
    put,
    refusal,
)
from storage_v9_fixtures import (
    assert_independent,
    assert_receipt,
    git_snapshot,
    legacy_stamp,
    report_pairs,
    untrack_release_outputs,
    write_panel_log,
)

CONTROL = f"{STATE}/keep-my-bytes.bin"
CACHED = f"{CACHE}/keep-my-cache.bin"
KEEP = {CONTROL: b"clone-only\0\xff\r\n", NEW_RUNLOG: LEGACY_LOG,
        CACHED: b"existing-cache\0\x80\r\n", f"{CACHE}/graph.json": b'{"nodes":[],"edges":[]}\r\n'}
INSTALLER_REPORTS = f"{STATE}/install-reports"
ENGINE_SCRIPT = ".aurora/scripts/aurora_update.py"
GRAPH = f"{CACHE}/graph.json"
OLD_GRAPH = f"{META}/graph.json"
COPIES = {RUNLOG: NEW_RUNLOG}


def _seed_state(project):
    for rel, content in KEEP.items():
        put(project, rel, content)


def _current_stamp(sv):
    return (sv.candidate() / "VERSION").read_text(encoding="utf-8").strip()


def _installed_report(project, directory):
    files = sorted((project / directory).glob(f"*{REPORT_SUFFIX}"))
    assert len(files) == 1, f"no single installer report in {directory}"
    return files[0]


@test
def test_storage_v6_prepare_structure_and_forced_reinstall_preserve_local_state(tmp: Path):
    sv = Sandbox(tmp)
    project = sv.old_project()
    _seed_state(project)
    put(project, RUNLOG, LEGACY_LOG)
    report = _installed_report(project, "Artifacts/reports")
    report.write_bytes(report.read_bytes() + b"\nPersonal note: retain on reinstall.\r\n")
    expected = {STAMP: None, RUNLOG: LEGACY_LOG, **KEEP, report.relative_to(project).as_posix(): report.read_bytes()}
    old_stamp = (project / OLD_STAMP).read_bytes()

    sv.update(project, "--engine-only")
    assert_bytes(project, {**expected, OLD_STAMP: old_stamp})
    sv.update(project, "--structure-only")
    assert_bytes(project, expected)
    sv.install(project, "--force")
    assert_bytes(project, expected)


@test
def test_storage_v6_forced_install_does_not_replace_existing_local_install_report(tmp: Path):
    sv = Sandbox(tmp)
    project = sv.repo()
    sv.new(project)
    report = _installed_report(project, INSTALLER_REPORTS)
    retained = report.read_bytes() + b"\nPersonal note: retain on reinstall.\r\n"
    report.write_bytes(retained)
    sv.install(project, "--force")
    assert report.read_bytes() == retained
    assert not list((project / "Artifacts/reports").glob(f"*{REPORT_SUFFIX}")), "installer wrote an old-path report"


def _engine_snapshot(sv):
    manifests = sorted((sv.home / ".aurora/engine-backups").glob("*/*/manifest.json"))
    assert manifests, "did not exercise an engine snapshot"
    return manifests[-1]


@test
def test_storage_v9_update_and_real_engine_rollback_keep_state_cache_and_activation(tmp: Path):
    sv = Sandbox(tmp)
    project = sv.old_project()
    old_script = (project / ENGINE_SCRIPT).read_bytes()
    _seed_state(project)
    # A known destination already present before cutover needs a matching legacy input.
    put(project, OLD_GRAPH, KEEP[GRAPH])
    pairs, contents = _legacy_pairs(project, {OLD_GRAPH: GRAPH})
    untrack_release_outputs(sv, project)
    old_stamp = legacy_stamp(project)
    before = git_snapshot(sv, project)
    cp = sv.update(project, rc=None, watch={"copies": pairs, "v9": True})
    sv.assert_candidate_updater()
    assert_rc(cp)
    assert (project / ENGINE_SCRIPT).read_bytes() != old_script, "no engine update to roll back"
    receipt = assert_receipt(sv, project, pairs, contents)
    active = {**KEEP, **contents, **{new: contents[old] for old, new in pairs.items()},
              STAMP: assert_stamp(project, _current_stamp(sv)), OLD_STAMP: old_stamp}
    assert_bytes(project, active)
    assert git_snapshot(sv, project) == before
    records = json.loads(_engine_snapshot(sv).read_bytes())["files"]
    assert ENGINE_SCRIPT in records
    assert not any(rel == ".aurora" or rel.startswith((STATE + "/", CACHE + "/")) for rel in records), records.keys()

    cp = sv.update(project, "--rollback", rc=None, watch={"copies": pairs, "v9": True})
    sv.assert_candidate_updater()
    assert_rc(cp)
    assert_bytes(project, {**active, ENGINE_SCRIPT: old_script})
    receipt.assert_unchanged(project, sv.events)
    assert git_snapshot(sv, project) == before
    note = (cp.stdout + cp.stderr).lower()
    assert re.search(r"прежн|стар|old|earlier|previous", note) and re.search(r"пут|располож|storage|path|location", note), \
        "rollback to old code did not warn about moved local data paths"


@test
def test_storage_v9_orphan_cache_destination_refuses_activation_without_changes_to_data(tmp: Path):
    sv = Sandbox(tmp)
    project = sv.old_project()
    _seed_state(project)
    put(project, RUNLOG, LEGACY_LOG)
    untrack_release_outputs(sv, project)
    assert no_file(project, OLD_GRAPH), "orphan test accidentally has a legacy source"
    old_stamp = legacy_stamp(project)
    before = git_snapshot(sv, project)
    graph = (project / GRAPH).stat()
    cp = sv.update(project, rc=None, watch={"copies": COPIES, "v9": True})
    sv.assert_candidate_updater()
    refusal(cp, (GRAPH,), reason=r"без подтвержд[её]нн.*источник|without.*source|unattested")
    assert not [e for e in sv.events if e[0] == "publish"], sv.events
    assert_bytes(project, {**KEEP, RUNLOG: LEGACY_LOG, STAMP: None, OLD_STAMP: old_stamp, OLD_GRAPH: None})
    assert os.path.samestat(graph, (project / GRAPH).stat())
    assert git_snapshot(sv, project) == before


def _snapshot_with_non_engine_paths(sv, project, records):
    # Build the existing persisted snapshot format in the disposable home, not in the product.
    cp = sv.py('''
from pathlib import Path
import sys
sys.path.insert(0, sys.argv[1])
import engine_txn
print(engine_txn.snapshot(Path.cwd(), [sys.argv[2]], {"from": "1.231.20", "to": "1.231.21"}))
''', sv.candidate() / "scripts", ENGINE_SCRIPT, cwd=project)
    snap = Path(cp.stdout.splitlines()[-1])
    manifest = snap / "manifest.json"
    data = json.loads(manifest.read_bytes())
    for rel, content in records.items():
        rec = {"existed": content is not None, "sha256": ""}
        if content is not None:
            put(snap / "files", rel, content)
            rec["sha256"] = hashlib.sha256(content).hexdigest()
        data["files"][rel] = rec
    manifest.write_text(json.dumps(data), encoding="utf-8")


@test
def test_storage_v6_rollback_never_replaces_or_deletes_state_and_cache_from_snapshot(tmp: Path):
    sv = Sandbox(tmp)
    project = sv.old_project()
    _seed_state(project)
    _snapshot_with_non_engine_paths(sv, project, {CONTROL: b"obsolete snapshot bytes", CACHED: None})
    sv.update(project, "--rollback", rc=None)
    sv.assert_candidate_updater()
    assert_bytes(project, KEEP)


@test
def test_storage_v6_rollback_does_not_restore_through_a_link_into_state(tmp: Path):
    sv = Sandbox(tmp)
    project = sv.old_project()
    _seed_state(project)
    directory = project / ".aurora/scripts/local-alias"
    make_link(sv, directory, project / STATE)
    local = f".aurora/scripts/local-alias/{Path(CONTROL).name}"
    _snapshot_with_non_engine_paths(sv, project, {local: b"must not replace local state"})
    sv.update(project, "--rollback", rc=None)
    sv.assert_candidate_updater()
    assert directory.is_symlink()
    assert_bytes(project, KEEP)


def _legacy_pairs(project, extra=()):
    put(project, RUNLOG, LEGACY_LOG)
    pairs = {**COPIES, **report_pairs(project), **dict(extra)}
    return pairs, {old: (project / old).read_bytes() for old in pairs}


def _interrupted(sv, project, stage):
    pairs, contents = _legacy_pairs(project)
    cp = sv.update(project, rc=None, watch={"copies": pairs, "v9": True, "interrupt": stage})
    sv.assert_candidate_updater()
    ver = _current_stamp(sv)
    event = ["publish", ver, True, [], False, LEGACY_VERSION] if stage == "publish" else ["after-publish", ver]
    assert event in sv.events, f"did not reach {stage} cut point: {[e for e in sv.events if e[0] != 'main']}"
    assert not any(e[0] == "remove" for e in sv.events), sv.events
    assert cp.returncode != 0, f"interrupted {stage} reported success"
    return assert_receipt(sv, project, pairs, contents)


@test
def test_storage_v9_interruption_before_stamp_retains_source_and_matching_copy_for_retry(tmp: Path):
    sv = Sandbox(tmp)
    project = sv.old_project()
    untrack_release_outputs(sv, project)
    index = sv.index(project)
    old_stamp = (project / OLD_STAMP).read_bytes()
    _interrupted(sv, project, "publish")
    old = {RUNLOG: LEGACY_LOG, NEW_RUNLOG: LEGACY_LOG, STAMP: None, OLD_STAMP: old_stamp}
    assert_bytes(project, old)
    assert sv.index(project) == index
    write_panel_log(sv, project, sv.candidate(), "writer-before-retry", legacy=True)
    # Reset only the synthetic input so the next call tests retry with matching bytes, not reconciliation.
    put(project, RUNLOG, LEGACY_LOG)
    sv.update(project, watch={"copies": COPIES, "v9": True})
    assert_stamp(project, _current_stamp(sv))
    assert_bytes(project, {RUNLOG: LEGACY_LOG, NEW_RUNLOG: LEGACY_LOG, OLD_STAMP: old_stamp})
    assert_independent(project, COPIES)
    assert sv.index(project) == index


@test
def test_storage_v9_interruption_after_stamp_does_not_recopy_over_active_writer(tmp: Path):
    sv = Sandbox(tmp)
    project = sv.old_project()
    untrack_release_outputs(sv, project)
    index = sv.index(project)
    old_stamp = legacy_stamp(project)
    receipt = _interrupted(sv, project, "after-publish")
    new_stamp = assert_stamp(project, _current_stamp(sv))
    assert_bytes(project, {RUNLOG: LEGACY_LOG, NEW_RUNLOG: LEGACY_LOG})
    active = write_panel_log(sv, project, sv.candidate(), "writer-after-interruption", legacy=False)
    sv.update(project, watch={"copies": COPIES, "v9": True})
    assert_bytes(project, {RUNLOG: LEGACY_LOG, NEW_RUNLOG: active, STAMP: new_stamp, OLD_STAMP: old_stamp})
    receipt.assert_unchanged(project, sv.events)
    assert sv.index(project) == index
    assert_independent(project, COPIES)


def _seed_verified_copy(project):
    put(project, RUNLOG, LEGACY_LOG)
    put(project, NEW_RUNLOG, LEGACY_LOG)


@test
def test_storage_v9_late_legacy_writer_at_stamp_remains_separate_from_new_writer(tmp: Path):
    sv = Sandbox(tmp)
    project = sv.old_project()
    untrack_release_outputs(sv, project)
    _seed_verified_copy(project)
    pairs, contents = _legacy_pairs(project)
    old_stamp = (project / OLD_STAMP).read_bytes()
    index = sv.index(project)
    cp = sv.update(project, rc=None, watch={"copies": pairs, "v9": True, "publish_writer": str(sv.legacy())})
    sv.assert_candidate_updater()
    assert sv.index(project) == index
    assert_rc(cp)
    ver = _current_stamp(sv)
    assert ["publish", ver, True, [], False, LEGACY_VERSION] in sv.events, sv.events
    assert ["late-writer", 0, True] in sv.events, "did not exercise the old writer between comparison and stamp"
    receipt = assert_receipt(sv, project, pairs, contents, secret=(b"late-legacy-writer",))
    stamped = assert_stamp(project, ver)
    written = (project / RUNLOG).read_bytes()
    assert b"late-legacy-writer" in written
    assert_bytes(project, {NEW_RUNLOG: LEGACY_LOG, OLD_STAMP: old_stamp})
    assert_independent(project, COPIES)
    active = write_panel_log(sv, project, sv.candidate(), "new-writer-after-stamp", legacy=False)
    written = write_panel_log(sv, project, sv.legacy(), "old-writer-after-stamp", legacy=True)
    sv.update(project, watch={"copies": COPIES, "v9": True})
    assert_bytes(project, {STAMP: stamped, RUNLOG: written, NEW_RUNLOG: active, OLD_STAMP: old_stamp})
    receipt.assert_unchanged(project, sv.events)
    assert sv.index(project) == index


@test
def test_storage_v6_loss_of_worktree_binding_defers_activation(tmp: Path):
    sv = Sandbox(tmp)
    project = sv.old_project()
    _seed_verified_copy(project)
    before = sv.index(project)
    old_stamp = (project / OLD_STAMP).read_bytes()
    cp = sv.update(project, rc=None, watch={"lose_binding": True})
    sv.assert_candidate_updater()
    mark = project / ".aurora/engine_version.txt"
    try:
        mark_text = mark.read_text(encoding="utf-8", errors="replace") if mark.is_file() else None
    except OSError:
        mark_text = "unreadable"
    assert ["binding-lost"] in sv.events, (
        "updater did not reach the equal-byte comparison probe",
        cp.returncode, cp.stdout[-800:], cp.stderr[-800:],
        [e[0] for e in sv.events][-30:], mark_text,
        no_file(project, STAMP), no_file(project, ".git"))
    assert no_file(project, ".git"), "updater replaced the lost Git binding"
    detached = sv.tmp / "DetachedFixtureGit"
    assert sv.git(sv.tmp, "--git-dir", detached, "--work-tree", project, "ls-files", "-z", "--stage").stdout == before
    assert_bytes(project, {RUNLOG: LEGACY_LOG, NEW_RUNLOG: LEGACY_LOG, STAMP: None, OLD_STAMP: old_stamp})
    refusal(cp)


@test
def test_storage_v9_matching_preexisting_copy_is_verified_without_replacing_either_file(tmp: Path):
    sv = Sandbox(tmp)
    project = sv.old_project()
    untrack_release_outputs(sv, project)
    _seed_verified_copy(project)
    old_stamp = legacy_stamp(project)
    copies = {rel: (project / rel).stat() for rel in (RUNLOG, NEW_RUNLOG)}
    index = sv.index(project)
    cp = sv.update(project, rc=None, watch={"copies": COPIES, "v9": True})
    sv.assert_candidate_updater()
    assert_rc(cp)
    assert_stamp(project, _current_stamp(sv))
    assert_bytes(project, {RUNLOG: LEGACY_LOG, NEW_RUNLOG: LEGACY_LOG, OLD_STAMP: old_stamp})
    assert sv.index(project) == index
    assert_independent(project, COPIES)
    for rel, before in copies.items():
        after = (project / rel).stat()
        assert os.path.samestat(before, after) and before.st_mtime_ns == after.st_mtime_ns, rel

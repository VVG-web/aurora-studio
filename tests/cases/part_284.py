"""Fail-closed storage acceptance cases for RFC 0003 v6 §2 and §3.2."""
from __future__ import annotations

import os
from pathlib import Path

from harness import test
from storage_v6_fixtures import (
    LEGACY_LOG,
    LOCK,
    META,
    NEW_RUNLOG,
    OLD_STAMP,
    RUNLOG,
    STAMP,
    STATE,
    Sandbox,
    assert_bytes,
    assert_tree,
    make_link,
    put,
    refusal,
    tree,
)

SECRET = "private-fixture-do-not-print"
LOCK_BYTES = b"control update.lock\0\xff\r\n"


def _migration_refuses_twice(sv, project, expected, reason):
    index = sv.index(project)
    head = sv.git(project, "rev-parse", "HEAD").stdout
    old_version = (project / OLD_STAMP).read_bytes()
    for attempt in (1, 2):
        cp = sv.update(project, rc=None)
        sv.assert_candidate_updater()
        assert sv.index(project) == index, f"attempt {attempt}: update changed staged entries"
        assert sv.git(project, "rev-parse", "HEAD").stdout == head
        assert_bytes(project, {STAMP: None, **expected})
        refusal(cp, (RUNLOG, NEW_RUNLOG), secret=SECRET, reason=reason)
        assert_bytes(project, {OLD_STAMP: old_version})


def _identical_destination(sv):
    project = sv.old_project()
    put(project, RUNLOG, LEGACY_LOG)
    put(project, NEW_RUNLOG, LEGACY_LOG)
    return project


@test
def test_storage_v6_destination_ignore_override_rejects_even_identical_bytes(tmp: Path):
    sv = Sandbox(tmp)
    project = _identical_destination(sv)
    rules = (project / ".gitignore").read_bytes()
    put(project, ".gitignore", rules + b"\n!/.aurora/\n/.aurora/*\n!/.aurora/state/\n"
        b"/.aurora/state/*\n!/.aurora/state/run_log.md\n")
    assert not sv.ignored(project, NEW_RUNLOG), "fixture did not override ignore at the exact destination"
    _migration_refuses_twice(sv, project, {RUNLOG: LEGACY_LOG, NEW_RUNLOG: LEGACY_LOG}, r"ignor|игнор|исключ")
    assert not sv.ignored(project, NEW_RUNLOG), "update rewrote the user's exception"


def _assert_git_membership(sv, project, rel, *, head, index):
    assert bool(sv.git(project, "ls-tree", "HEAD", "--", rel).stdout) is head
    assert bool(sv.git(project, "ls-files", "--", rel).stdout) is index
    assert sv.ignored(project, rel), "fixture destination should still match the ignore rules"


@test
def test_storage_v6_destination_in_head_only_rejects_even_identical_bytes(tmp: Path):
    sv = Sandbox(tmp)
    project = _identical_destination(sv)
    sv.git(project, "add", "-f", "--", NEW_RUNLOG)
    sv.commit(project)
    sv.git(project, "rm", "--cached", "--", NEW_RUNLOG)
    _assert_git_membership(sv, project, NEW_RUNLOG, head=True, index=False)
    _migration_refuses_twice(sv, project, {RUNLOG: LEGACY_LOG, NEW_RUNLOG: LEGACY_LOG}, r"HEAD|tracked|отслеж|коммит")


@test
def test_storage_v6_destination_in_stage_only_rejects_even_identical_bytes(tmp: Path):
    sv = Sandbox(tmp)
    project = _identical_destination(sv)
    sv.git(project, "add", "-f", "--", NEW_RUNLOG)
    _assert_git_membership(sv, project, NEW_RUNLOG, head=False, index=True)
    _migration_refuses_twice(sv, project, {RUNLOG: LEGACY_LOG, NEW_RUNLOG: LEGACY_LOG}, r"stage|index|tracked|индекс|отслеж")


@test
def test_storage_v6_different_copy_preserves_both_versions_on_repeat(tmp: Path):
    sv = Sandbox(tmp)
    project = sv.old_project()
    local = (SECRET + "\r\n").encode()
    put(project, RUNLOG, LEGACY_LOG)
    put(project, NEW_RUNLOG, local)
    _migration_refuses_twice(sv, project, {RUNLOG: LEGACY_LOG, NEW_RUNLOG: local}, r"mismatch|differ|conflict|совпад|различ|конфликт")


@test
def test_storage_v6_distinct_head_stage_and_worktree_bytes_are_retained(tmp: Path):
    sv = Sandbox(tmp)
    project = sv.old_project()
    head, stage, work = (f"{SECRET}-{part}\n".encode() for part in ("head", "stage", "worktree"))
    put(project, RUNLOG, head)
    sv.git(project, "add", "-f", "--", RUNLOG)
    sv.commit(project)
    put(project, RUNLOG, stage)
    sv.git(project, "add", "-f", "--", RUNLOG)
    put(project, RUNLOG, work)
    _migration_refuses_twice(sv, project, {RUNLOG: work, NEW_RUNLOG: None}, r"stage|index|индекс|staged")
    assert sv.git(project, "show", f"HEAD:{RUNLOG}").stdout.encode() == head
    assert sv.git(project, "show", f":{RUNLOG}").stdout.encode() == stage


def _install_refuses_link(tmp, *, junction=False):
    sv = Sandbox(tmp)
    project = sv.repo()
    external = sv.tmp / "Unrelated"
    put(external, "conventions.md", b"outside bytes\0\xff")
    (project / META).parent.mkdir()
    make_link(sv, project / META, external, junction=junction)
    before, outer = tree(project), tree(external)
    cp = sv.install(project, "--force", rc=None)
    assert_tree(external, outer)
    assert_tree(project, before)
    refusal(cp)


@test
def test_storage_v6_installer_refuses_symlinked_meta_before_writing(tmp: Path):
    _install_refuses_link(tmp)


@test
def test_storage_v6_installer_refuses_junction_before_writing(tmp: Path):
    _install_refuses_link(tmp, junction=True)


@test
def test_storage_v6_public_new_refuses_raw_symlinked_root_before_writing(tmp: Path):
    sv = Sandbox(tmp)
    project = sv.repo()
    put(project, "keep.txt", b"original Git worktree")
    alias = sv.tmp / "Alias"
    make_link(sv, alias, project)
    before = tree(project)
    cp = sv.new(alias, rc=None)
    assert_tree(project, before)
    assert alias.is_symlink()
    refusal(cp)


@test
def test_storage_v6_public_update_refuses_raw_symlinked_root(tmp: Path):
    sv = Sandbox(tmp)
    project = sv.old_project()
    put(project, RUNLOG, LEGACY_LOG)
    alias = sv.tmp / "Alias"
    make_link(sv, alias, project)
    before = tree(project)
    cp = sv.update(alias, rc=None)
    assert_tree(project, before)
    assert alias.is_symlink()
    refusal(cp)


@test
def test_storage_v6_update_does_not_use_enclosing_git_worktree_for_migration(tmp: Path):
    sv = Sandbox(tmp)
    project = sv.old_project()
    enclosing = sv.repo("Enclosing")
    put(enclosing, "keep.txt", b"enclosing worktree")
    (project / ".git").rename(sv.tmp / "OldGitDir")
    nested = enclosing / "Nested"
    project.rename(nested)
    put(nested, RUNLOG, LEGACY_LOG)
    sv.git(enclosing, "add", "--", "keep.txt")
    sv.commit(enclosing)
    assert Path(sv.git(nested, "rev-parse", "--show-toplevel").stdout.strip()).resolve() == enclosing
    before = tree(enclosing)
    cp = sv.update(nested, rc=None)
    assert_tree(enclosing, before)
    refusal(cp)


@test
def test_storage_v6_engine_prepare_refuses_linked_engine_directory(tmp: Path):
    sv = Sandbox(tmp)
    project = sv.old_project()
    scripts = project / ".aurora/scripts"
    external = sv.tmp / "UnrelatedScripts"
    scripts.rename(external)
    make_link(sv, scripts, external)
    before, outer = tree(project), tree(external)
    cp = sv.update(project, "--engine-only", rc=None)
    sv.assert_candidate_updater()
    assert_tree(external, outer)
    assert_tree(project, before)
    refusal(cp)


def _lock_alias(tmp, *, leaf=False, junction=False, engine_only=False):
    sv = Sandbox(tmp)
    project = sv.old_project()
    lock = put(project, LOCK, LOCK_BYTES)
    alias = lock if leaf else lock.parent
    external = sv.tmp / ("external.lock" if leaf else "ExternalState")
    alias.rename(external)
    external_lock = external if leaf else external / lock.name
    make_link(sv, alias, external, junction=junction)
    before = tree(project)
    cp = sv.update(project, *(["--engine-only"] if engine_only else []), rc=None)
    sv.assert_candidate_updater()
    assert external_lock.read_bytes() == LOCK_BYTES, "update modified bytes of the external lock"
    assert_tree(project, before)
    refusal(cp)


@test
def test_storage_v6_updater_refuses_symlinked_lock_parent(tmp: Path):
    _lock_alias(tmp)


@test
def test_storage_v6_updater_refuses_junction_on_lock_path(tmp: Path):
    _lock_alias(tmp, junction=True)


@test
def test_storage_v6_updater_refuses_symlink_at_the_lock_file(tmp: Path):
    _lock_alias(tmp, leaf=True)


@test
def test_storage_v6_engine_prepare_refuses_symlinked_lock_parent(tmp: Path):
    _lock_alias(tmp, engine_only=True)


@test
def test_storage_v6_update_refuses_hardlinked_lock_without_touching_either_name(tmp: Path):
    sv = Sandbox(tmp)
    project = sv.old_project()
    lock = put(project, LOCK, LOCK_BYTES)
    external = sv.tmp / "outside-update.lock"
    os.link(lock, external)
    assert lock.stat().st_nlink == 2 and os.path.samefile(lock, external)
    before = tree(project)
    cp = sv.update(project, rc=None)
    sv.assert_candidate_updater()
    assert external.read_bytes() == LOCK_BYTES, "update changed bytes through a second hard link"
    assert_tree(project, before)
    refusal(cp)


def _lock_metadata_failure(tmp, mode):
    sv = Sandbox(tmp)
    project = sv.old_project()
    lock = put(project, LOCK, LOCK_BYTES)
    assert lock.stat().st_nlink == 1
    before = tree(project)
    cp = sv.update(project, rc=None, watch={"lock_metadata": mode})
    sv.assert_candidate_updater()
    assert ["lock-fstat", mode, 1] in sv.events, "fault on the opened lock descriptor was not exercised"
    assert lock.read_bytes() == LOCK_BYTES, "open or lock truncated the file despite unknown link count"
    assert_tree(project, before)
    refusal(cp)


@test
def test_storage_v6_update_refuses_if_lock_fstat_fails(tmp: Path):
    _lock_metadata_failure(tmp, "error")


@test
def test_storage_v6_update_refuses_if_lock_link_count_is_zero(tmp: Path):
    _lock_metadata_failure(tmp, "unknown")


@test
def test_storage_v6_update_refuses_nonregular_lock(tmp: Path):
    sv = Sandbox(tmp)
    project = sv.old_project()
    lock = project / LOCK
    lock.rename(sv.tmp / "OriginalLock")
    put(project, f"{STATE}/update.lock/canary", LOCK_BYTES)
    before = tree(project)
    cp = sv.update(project, rc=None)
    sv.assert_candidate_updater()
    assert_tree(project, before)
    refusal(cp)

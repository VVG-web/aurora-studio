"""Fresh and cloned storage (v6) and ordinary 1.231.20 cutover (v9)."""
from __future__ import annotations

import json
from pathlib import Path

from harness import test
from storage_v6_fixtures import (
    CACHE,
    CARD,
    CARD_BYTES,
    LEGACY_LOG,
    LEGACY_VERSION,
    META,
    NEW_RUNLOG,
    OLD_STAMP,
    REPORT_SUFFIX,
    RUNLOG,
    SHARD,
    SKILL,
    STAMP,
    STATE,
    Sandbox,
    assert_bytes,
    assert_rc,
    assert_stamp,
    no_file,
    put,
)
from storage_v9_fixtures import (
    assert_dry_add,
    assert_independent,
    assert_receipt,
    untrack_fixture_sources,
)

RETRIEVAL = "retrieval-last.json"
RECENT = "recent-files.json"
LAUNCHERS = ("start-aurora.command", "start-aurora.bat")
USER_IGNORE = b"# user-owned rule\n/local-scratch.txt\n"
CORE_CACHE = ("embeddings.bin", "embeddings.json", "graph.json", "graphify/graph.json", "graphify/code.json")
LEGACY_FILES = {OLD_STAMP, RUNLOG, *(f"{META}/{rel}" for rel in (RECENT, RETRIEVAL, *CORE_CACHE))}
ENGINE_PROBE = ".aurora/scripts/kb_graph.py"


def _version(sv):
    return (sv.candidate() / "VERSION").read_text(encoding="utf-8").strip()


def _panel(sv, project, kit, label="", recent=CARD):
    """Real panel handlers without starting an HTTP server, jobs, or background workers."""
    cp = sv.py('''
import json, sys
kit, project, label, recent = sys.argv[1:]
sys.path.insert(0, kit + "/cockpit")
import aurora_cockpit as panel
from net_report import list_reports
before = panel.read_runlog(project)
seen = panel.recent(project)
if label:
    panel.write_runlog(project, "kb:graph", 0, label, secs=3)
    panel.recent(project, recent)
print(json.dumps({"previous": before, "runlog": panel.read_runlog(project),
                  "seen": seen, "recent": panel.recent(project),
                  "retrieval": panel.retrieval_state(project),
                  "net_runs": [row["run"] for row in list_reports([project])],
                  "stamp": panel.engine_status_of(project)["stamp"],
                  "version": panel.project_card(project)["engine"]}))
''', kit, project, label, recent, cwd=project)
    data = json.loads(cp.stdout.splitlines()[-1])
    if label:
        assert data["runlog"].get("kb:graph", {}).get("line") == label, data
        assert data["recent"][:1] == [recent], data
    return data


def _retrieval(sv, project, *, query="Запасной насос", save=True):
    return sv.py(project / ".aurora/scripts/kb_retrieval.py", "--no-semantic", "--query", query,
                 *(["--save"] if save else []), cwd=project).stdout


def _build_cache(sv, project, model):
    scripts = project / ".aurora/scripts"
    sv.py(scripts / "kb_code_graph.py", "--apply", cwd=project)
    sv.py(scripts / "kb_graph.py", "--export", "--conf", str(sv.tmp / "no-wiki"), cwd=project)
    # The normal index serializer and reader with deterministic vectors, not a remote embeddings model.
    sv.py('''
import array, sys
sys.path.insert(0, sys.argv[1])
from kb_embed import save_index, load_index, load_vectors
model = sys.argv[2]
save_index(model, 2, {"pump": {"row": 0, "hash": "fixture"}}, array.array("f", [1.0, 0.0]), None)
assert load_index()["model"] == model
assert list(load_vectors(2, 1)) == [1.0, 0.0]
''', scripts, model, cwd=project)


def _net_run(sv, project, run_id):
    sv.py('''
import os, sys
from pathlib import Path
from unittest.mock import patch
sys.path.insert(0, sys.argv[1])
import net_observe
os.environ["AURORA_NET_OBSERVE"] = "1"
run_id = sys.argv[2]
sample = {"state": "ok", "scope": "end", "at": "2026-10-01T12:00:00Z"}
# The real runner gives each run a separate directory. finish reuses the
# snapshot in an existing run directory, so sharing one would write a stale id.
run_dir = str(Path(".aurora/runs/acceptance-probe") / run_id)
with patch.object(net_observe, "snapshot", return_value=sample):
    result = net_observe.finish("job", str(Path.cwd()), run_id, run_dir, cmd="kb:graph")
assert result.get("id") == run_id, result
''', project / ".aurora/scripts", run_id, cwd=project)


def _net_read(sv, project, run_id):
    out = sv.py(project / ".aurora/scripts/net_report.py", "--run", run_id, "--json", cwd=project).stdout
    data = json.loads(out)
    assert data.get("id") == run_id and data.get("cmd") == "kb:graph", data


def _net_file(project, base, run_id):
    found = list((project / base / "net-runs.d").glob(f"*/{run_id}.json"))
    assert len(found) == 1, f"expected one archived network run {run_id} under {base}, got {found}"
    assert "-" in found[0].parent.name, "actor-machine layout lost"
    return found[0].relative_to(project).as_posix()


def _report(project, directory):
    matches = sorted((project / directory).glob(f"*{REPORT_SUFFIX}"))
    assert len(matches) == 1, f"expected one installer report at {directory}, got {matches}"
    assert b"Aurora install report" in matches[0].read_bytes()
    return matches[0].relative_to(project).as_posix()


def _set_stamp_readers(sv, project, want):
    data = _panel(sv, project, sv.candidate())
    assert (data["stamp"], data["version"]) == (want, want), data
    scripts = project / ".aurora/scripts"
    cp = sv.py('''
import sys
from pathlib import Path
sys.path.insert(0, sys.argv[1])
import aurora_mcp
assert aurora_mcp.version(str(Path.cwd())) == sys.argv[2], aurora_mcp.version(str(Path.cwd()))
''', scripts, want, cwd=project, rc=None)
    assert_rc(cp)
    report = sv.tmp / "kit-list.md"
    sv.py(scripts / "kit_commands.py", "--md", report, cwd=project)
    assert f"**{want}**" in report.read_text(encoding="utf-8")
    doctor = sv.py(scripts / "aurora_doctor.py", cwd=project, rc=None)
    assert f"движок: {want}" in doctor.stdout, doctor.stdout[:1200] + doctor.stderr[-800:]


def _shared_files(project):
    shared = {
        CARD: CARD_BYTES, SHARD: b'{"updated":"2026-10-01T12:00:00Z"}\n',
        SKILL: b"---\nname: acceptance\n---\nShared in Git.\n",
        f"{META}/search-quality.d/acceptance.json": b"{}\n", f"{META}/timing.d/acceptance.json": b"{}\n",
        f"{META}/usage.d/acceptance.json": b"{}\n", f"{META}/ask/acceptance.md": b"# Shared question\n",
        "AuroraKnowledgeDB/MOC/Сообщества/acceptance.md": b"# Shared community\n",
        "AuroraKnowledgeDB/.obsidian/plugins/recent-files-obsidian/manifest.json": b"{}\n",
        "Artifacts/reports/2026-10-01_report_team.md": b"# Shared report\n",
    }
    for rel, data in shared.items():
        put(project, rel, data)
    return set(shared) | {"aurora.config.yaml", f"{META}/manifest.json"}


def _fixed_local_files(project):
    obs = "AuroraKnowledgeDB/.obsidian"
    paths = {f"{obs}/{name}.json" for name in ("workspace", "workspace-mobile", "app", "appearance",
                                             "graph", "hotkeys", "bookmarks", "starred")}
    paths.add(f"{obs}/plugins/recent-files-obsidian/data.json")
    paths.update({"Code/mirror/example.py", "local-scratch.txt"})
    for rel in paths:
        if no_file(project, rel):
            put(project, rel, b"{}\n")
    return paths | set(LAUNCHERS)


@test
def test_storage_v6_fresh_install_writes_local_state_and_cache_before_git_add(tmp: Path):
    sv = Sandbox(tmp)
    project = sv.repo()
    put(project, ".gitignore", USER_IGNORE)
    sv.new(project, watch={"root": str(project), "ignore": True})
    first_writes = [e[1] for e in sv.events if e[0] == "ignore-before-write"]
    assert first_writes and all(codes == [0, 0, 0] for codes in first_writes), (
        first_writes, [e[0] for e in sv.events][:30])
    assert set(USER_IGNORE.decode().splitlines()) <= set((project / ".gitignore").read_text(encoding="utf-8").splitlines())

    shared = _shared_files(project)
    fixed = _fixed_local_files(project)
    for rel in ("Code/README.md", "Code/.gitkeep"):
        put(project, rel, b"shared\n")
        shared.add(rel)
    _retrieval(sv, project)
    panel = _panel(sv, project, sv.candidate(), "fresh-writer")
    assert panel["retrieval"].get("queries") == 1, panel
    _build_cache(sv, project, "fresh-index")
    _net_run(sv, project, "fresh-net")
    _net_read(sv, project, "fresh-net")
    expected = {STAMP, NEW_RUNLOG, f"{STATE}/{RECENT}", f"{STATE}/{RETRIEVAL}",
                *(f"{CACHE}/{rel}" for rel in CORE_CACHE)}
    missing = sorted(rel for rel in expected if not (project / rel).is_file())
    stale_paths = sorted(rel for rel in LEGACY_FILES if not no_file(project, rel))
    sv.git(project, "add", "-A")
    tracked = set(sv.git(project, "ls-files", "-z").stdout.split("\0")) - {""}
    local_prefixes = (".aurora/", f"{META}/net-runs.d/", f"{META}/graphify/")
    leaked = sorted(rel for rel in tracked if rel.startswith(local_prefixes) or rel in fixed
                    or rel.endswith(REPORT_SUFFIX) or rel in LEGACY_FILES)
    assert not (missing or stale_paths or leaked or shared - tracked), (
        f"fresh: missing local={missing}; leaked into Git={leaked}; missing shared={sorted(shared - tracked)}; "
        f"old paths still written={stale_paths}")
    _net_file(project, STATE, "fresh-net")
    assert not list((project / META / "net-runs.d").glob("*/*.json")), "double write of net snapshots"
    _report(project, f"{STATE}/install-reports")
    assert not list((project / "Artifacts/reports").glob(f"*{REPORT_SUFFIX}")), "legacy install report still written"
    _set_stamp_readers(sv, project, _version(sv))


def _prepare_legacy_data(sv, project):
    put(project, CARD, CARD_BYTES)
    _retrieval(sv, project)
    _panel(sv, project, sv.legacy(), "before-prepare")
    _build_cache(sv, project, "legacy-index")
    _net_run(sv, project, "legacy-net")
    for name in ("graph.html", "graph.cypher", "insights.md"):
        put(project, f"{META}/graphify/{name}", f"legacy Graphify {name}\r\n".encode())
    old_report = _report(project, "Artifacts/reports")
    net = _net_file(project, META, "legacy-net")
    copies = {f"{META}/{rel}": f"{STATE}/{rel}" for rel in ("run_log.md", RECENT, RETRIEVAL)}
    copies.update({f"{META}/{rel}": f"{CACHE}/{rel}" for rel in (*CORE_CACHE, "graphify/graph.html",
                  "graphify/graph.cypher", "graphify/insights.md")})
    copies[old_report] = f"{STATE}/install-reports/{Path(old_report).name}"
    copies[net] = net.replace(META, STATE, 1)
    return copies


def _expect_activation(sv, project, copies, contents):
    version = _version(sv)
    publish = [e for e in sv.events if e[0] == "publish"]
    assert_stamp(project, version)
    assert publish == [["publish", version, True, [], False, LEGACY_VERSION]], f"unsound activation: {publish}"
    assert not [e for e in sv.events if e[0] == "remove"], "v9 must not remove any source"
    assert_bytes(project, {**contents, **{new: contents[old] for old, new in copies.items()}})
    assert_independent(project, copies)


@test
def test_storage_v9_engine_only_keeps_legacy_writers_then_full_update_activates_without_removal(tmp: Path):
    sv = Sandbox(tmp)
    project = sv.old_project(install=True)
    copies = _prepare_legacy_data(sv, project)
    untrack_fixture_sources(sv, project, OLD_STAMP, *copies)
    head = sv.git(project, "rev-parse", "HEAD").stdout
    index = sv.index(project)
    old_stamp = (project / OLD_STAMP).read_bytes()

    sv.update(project, "--engine-only")
    sv.assert_candidate_updater()
    assert (project / ".aurora/engine_version.txt").read_text(encoding="utf-8").strip() == _version(sv)
    assert_bytes(project, {STAMP: None, OLD_STAMP: old_stamp, **dict.fromkeys(copies.values())})
    assert sv.index(project) == index, "engine-only altered the Git index"
    _set_stamp_readers(sv, project, LEGACY_VERSION)
    label = _panel(sv, project, sv.candidate(), "engine-only-writer", recent="AGENTS.md")
    assert label["previous"].get("kb:graph", {}).get("line") == "before-prepare", label
    assert "legacy-net" in label["net_runs"], label
    assert b"engine-only-writer" in (project / RUNLOG).read_bytes()
    assert json.loads((project / META / RECENT).read_bytes())[:1] == ["AGENTS.md"]
    _retrieval(sv, project, query="after engine only")
    _build_cache(sv, project, "engine-only-index")
    assert "after engine only" in json.loads((project / META / RETRIEVAL).read_bytes())
    assert json.loads((project / META / "embeddings.json").read_bytes())["model"] == "engine-only-index"
    assert_bytes(project, {STAMP: None, **dict.fromkeys(copies.values())})

    launchers = {name: f"user customised {name}\n".encode() for name in LAUNCHERS}
    common_report = "Artifacts/reports/2026-10-01_report_team.md"
    unaffected = {**launchers, common_report: b"# Team report\r\n"}
    for rel, data in unaffected.items():
        put(project, rel, data)
    mcp_config = put(sv.candidate(), "local/mcp.json", b'{"mcpServers":{},"auroraRemote":{"mode":"safe"}}\n')
    mcp_before = mcp_config.read_bytes()
    contents = {old: (project / old).read_bytes() for old in copies}
    # The prepare step already installed the engine. Require one repair during the full update
    # so the publication probe cannot use an old copy of the engine as proof of apply ordering.
    (project / ENGINE_PROBE).unlink()
    cp = sv.update(project, rc=None, watch={"copies": copies, "engine_probe": ENGINE_PROBE, "v9": True})
    sv.assert_candidate_updater()
    assert sv.index(project) == index, "full update altered the Git index"
    assert sv.git(project, "rev-parse", "HEAD").stdout == head
    assert_rc(cp)
    _expect_activation(sv, project, copies, contents)
    assert_bytes(project, {OLD_STAMP: old_stamp})
    receipt = assert_receipt(sv, project, copies, contents)
    assert_bytes(project, unaffected)
    assert mcp_config.read_bytes() == mcp_before

    _set_stamp_readers(sv, project, _version(sv))
    # A surviving historic input must not reintroduce a second writer under meta/.
    put(project, ".opencode/run_log.md", LEGACY_LOG)
    panel = _panel(sv, project, sv.candidate(), "activated-writer")
    assert panel["previous"]["kb:graph"]["line"] == "engine-only-writer"
    assert panel["seen"][:1] == ["AGENTS.md"] and panel["retrieval"].get("queries") == 1
    assert "legacy-net" in panel["net_runs"], panel
    assert b"activated-writer" in (project / NEW_RUNLOG).read_bytes()
    _net_read(sv, project, "legacy-net")
    _net_run(sv, project, "active-net")
    _net_file(project, STATE, "active-net")
    _net_read(sv, project, "active-net")
    _retrieval(sv, project, query="after activation")
    _build_cache(sv, project, "active-index")
    assert "after activation" in json.loads((project / STATE / RETRIEVAL).read_bytes())
    assert json.loads((project / CACHE / "embeddings.json").read_bytes())["model"] == "active-index"
    assert_bytes(project, {OLD_STAMP: old_stamp, **contents})

    before = {rel: (project / rel).read_bytes() for rel in (*copies.values(), STAMP)}
    sv.update(project, watch={"copies": copies, "v9": True})
    assert not [e for e in sv.events if e[0] == "remove"], "repeat moved local data again"
    assert_bytes(project, {**before, **contents, OLD_STAMP: old_stamp})
    receipt.assert_unchanged(project, sv.events)
    assert sv.index(project) == index
    assert_dry_add(sv, project, local={OLD_STAMP, *copies, *before, receipt.rel}, shared={common_report})


@test
def test_storage_v6_two_local_clones_share_only_git_data(tmp: Path):
    sv = Sandbox(tmp)
    seed = sv.repo("Seed")
    put(seed, "README.md", b"# Base\n")
    sv.git(seed, "add", "-A")
    sv.commit(seed)
    first, second = sv.tmp / "First", sv.tmp / "Second"
    for clone in (first, second):
        sv.git(sv.tmp, "clone", "--no-local", "-q", seed, clone)
    before_head = sv.git(second, "rev-parse", "HEAD").stdout
    sv.new(first)
    shared = _shared_files(first)
    three = {CARD, SHARD, SKILL}
    assert three <= shared
    _panel(sv, first, sv.candidate(), "only-first-clone")
    _build_cache(sv, first, "only-first-clone")
    other_local = f"{STATE}/only-second.bin"
    put(second, other_local, b"keep second clone\0\xff")
    sv.git(first, "add", "-A")
    sv.commit(first)
    sv.git(second, "pull", "--ff-only", first, "main")
    actual_head = sv.git(second, "rev-parse", "HEAD").stdout
    assert actual_head != before_head and actual_head == sv.git(first, "rev-parse", "HEAD").stdout
    assert_bytes(second, {**{rel: (first / rel).read_bytes() for rel in three}, other_local: b"keep second clone\0\xff",
                          STAMP: None, OLD_STAMP: None, NEW_RUNLOG: None, RUNLOG: None,
                          f"{STATE}/{RECENT}": None, f"{META}/{RECENT}": None, CACHE: None,
                          ".aurora/engine_version.txt": None})
    assert not list((second / "Artifacts/reports").glob(f"*{REPORT_SUFFIX}")), "clone received an installation report"
    assert_stamp(first, _version(sv))
    assert b"only-first-clone" in (first / NEW_RUNLOG).read_bytes()
    assert json.loads((first / CACHE / "embeddings.json").read_bytes())["model"] == "only-first-clone"

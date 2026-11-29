"""Behavior of the cockpit v9 UI, across distinct frontend and backend processes."""
from __future__ import annotations

import json
import re
import shutil
import sys
from pathlib import Path
from unittest import SkipTest
from urllib.parse import parse_qs, quote, urlsplit

from harness import test
from storage_v6_fixtures import (
    LEGACY_LOG,
    LEGACY_VERSION,
    LOCK,
    NEW_RUNLOG,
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
    assert_receipt,
    git_snapshot,
    untrack_release_outputs,
    write_panel_log,
)

HERE = Path(__file__).resolve().parents[1]
PAIR = {RUNLOG: NEW_RUNLOG}
WATCH = {"v9": True, "copies": PAIR}
ATTEMPT = f"{STATE}/storage-migration.json"
STATUS_API = "/api/storage/migration"
ACTIVE = "Новые пути включены"
RETAINED = "Старые файлы оставлены"
DIVERGED = "Версии различаются"
UNVERIFIED = "Сверка не подтверждена"
DEFERRED = "Перенос отложен"
ORIGINAL = "Действуют прежние пути"
PREPARING = "Проверяем и копируем локальные файлы"
CHECKED = "Известные пары совпали при проверке"
PRIVATE = "acceptance-secret-never-in-status"
GUARD = "Artifacts/reports/unrelated-team-report.md"


def _fixture(tmp):
    sv = Sandbox(tmp)
    project = sv.old_project()
    other = sv.tmp / "Unselected clone"
    sv.git(sv.tmp, "clone", "--no-local", "-q", project, other)
    for root in (project, other):
        for rel in (RUNLOG, NEW_RUNLOG, GUARD):
            put(root, rel, LEGACY_LOG + f"{PRIVATE}-{root.name}\n".encode())
    return sv, project, other


def _ui_command(sv, project, other, action, old_backend=False, **inputs):
    node = shutil.which("node")
    if not node:
        raise SkipTest("Node.js is required to execute the real cockpit ES module")
    frontend = sv.candidate()
    backend = sv.legacy() if old_backend else frontend
    return [node, HERE / "storage_v9_panel.mjs", frontend, backend, sys.executable,
            HERE / "storage_v9_panel_probe.py", project, other, action, json.dumps(inputs)]


def _ui(sv, project, other, action="read", **inputs):
    cp = sv._run(_ui_command(sv, project, other, action, **inputs), sv.tmp)
    assert_rc(cp)
    return _ui_data(cp.stdout)


def _ui_data(stdout):
    data = json.loads(stdout.splitlines()[-1])
    assert PRIVATE not in json.dumps(data, ensure_ascii=False), "status exposed local report or run log contents"
    assert not re.search(r"вс[её] перенесено", data["result"]["text"], re.IGNORECASE), data["result"]
    return data


def _passive(data, project, *, required=STAMP):
    phases = ("mount", "reconnect", "poll") if data["route"] == "version" else ("reconnect", "poll")
    for phase in phases:
        traces = [x for x in data["traces"] if x["phase"] == phase]
        assert traces, f"observable migration status not queried on {phase}: {data['initial']['text']}"
        for x in traces:
            url = urlsplit(x["path"])
            assert (x["method"], url.path, parse_qs(url.query)) == ("GET", STATUS_API, {"project": [str(project)]}), x
            assert x["code"] == 200 and x["data"]["protocol"] == 1, x
            assert not x["listings"], f"{phase} enumerated files: {x['listings']}"
            assert not x["commands"], f"{phase} launched a process: {x['commands']}"
        opens = {tuple(item) for x in traces for item in x["opens"]}
        assert (0, required) in opens, f"{phase} never read {required}: {sorted(opens)}"
        assert opens <= {(0, STAMP), (0, ATTEMPT)}, f"{phase} opened non-status files: {sorted(opens)}"


def _text(snapshot, *phrases):
    actual = snapshot["text"]
    for phrase in phrases:
        assert phrase.casefold() in actual.casefold(), f"missing {phrase!r} in {actual!r}"
    return actual


def _migrate(sv, project, **extra_watch):
    # File-migration tests already cover installer reports. Give explicit comparison a single known pair.
    for report in untrack_release_outputs(sv, project):
        (project / report).unlink()
    copy = (project / RUNLOG).read_bytes()
    before = git_snapshot(sv, project)
    cp = sv.update(project, rc=None, watch={**WATCH, **extra_watch})
    sv.assert_candidate_updater()
    assert git_snapshot(sv, project) == before
    assert_rc(cp)
    version = (sv.candidate() / "VERSION").read_text(encoding="utf-8").strip()
    stamp = assert_stamp(project, version)
    assert_bytes(project, {RUNLOG: copy, NEW_RUNLOG: copy})
    return assert_receipt(sv, project, PAIR, {RUNLOG: copy}, secret=(PRIVATE.encode(),)), stamp


@test
def test_storage_v9_ui_preparation_during_real_cli_update_in_console(tmp: Path):
    sv, project, other = _fixture(tmp)
    command = _ui_command(sv, project, other, "read", route="console")
    _migrate(sv, project, running_ui=list(map(str, command)))
    observed = [e for e in sv.events if e[0] == "running-ui"]
    assert len(observed) == 1, f"console did not observe a real running update: {observed}"
    _, stamp_present, rc, stdout, stderr = observed[0]
    assert not stamp_present and rc == 0, (stdout, stderr)
    data = _ui_data(stdout)
    for phase in ("initial", "polled"):
        text = _text(data[phase], PREPARING)
        assert ACTIVE.casefold() not in text.casefold() and DEFERRED.casefold() not in text.casefold(), text
        assert not re.search(r"запись (?:приостановлена|остановлена)", text, re.IGNORECASE), text
    _passive(data, project, required=ATTEMPT)
    ready = _ui(sv, project, other, route="console")
    _text(ready["initial"], ACTIVE, RETAINED)
    _passive(ready, project)


@test
def test_storage_v9_ui_preview_names_selected_project_and_asks_to_save_input(tmp: Path):
    sv, project, other = _fixture(tmp)
    config = project / "aurora.config.yaml"
    name = "Selected acceptance project"
    revised, count = re.subn(r'(?m)^(\s*name:) .*$', rf'\1 "{name}"', config.read_text(encoding="utf-8"), count=1)
    assert count == 1
    put(project, config.name, revised.encode())
    before = git_snapshot(sv, project)
    data = _ui(sv, project, other, "preview")
    assert data["project"] == name, data["project"]
    text = _text(data["result"], name)
    assert re.search(r"сохран[^.]{0,65}(?:ввод|правк|изменен|введ[её]н|данн)", text, re.IGNORECASE), text
    assert not re.search(r"запись (?:приостановлена|остановлена)", text, re.IGNORECASE), text
    assert no_file(project, STAMP) and git_snapshot(sv, project) == before


@test
def test_storage_v9_ui_reconnect_does_not_treat_stamp_without_receipt_as_verified(tmp: Path):
    sv, project, other = _fixture(tmp)
    # Negative UI fixture only: does not substitute a manufactured stamp for real CLI acceptance.
    stamp = (sv.candidate() / "VERSION").read_bytes()
    put(project, STAMP, stamp)
    data = _ui(sv, project, other)
    _text(data["initial"], ACTIVE, UNVERIFIED)
    _text(data["polled"], ACTIVE, UNVERIFIED)
    _passive(data, project)
    assert_bytes(project, {STAMP: stamp})


@test
def test_storage_v9_ui_honest_with_new_javascript_and_archived_backend(tmp: Path):
    sv, project, other = _fixture(tmp)
    put(project, STAMP, (sv.candidate() / "VERSION").read_bytes())
    data = _ui(sv, project, other, old_backend=True)
    text = _text(data["initial"], LEGACY_VERSION, "не поддерживает статус переноса")
    for false_promise in (ACTIVE, RETAINED, DIVERGED, UNVERIFIED):
        assert false_promise.casefold() not in text.casefold(), text
    assert data["traces"] and all(x["code"] == 404 and urlsplit(x["path"]).path == STATUS_API
                                  and not x["opens"] for x in data["traces"]), data["traces"]


def _comparison(sv, project, other, receipt, **inputs):
    before = git_snapshot(sv, project)
    data = _ui(sv, project, other, "compare", **inputs)
    assert git_snapshot(sv, project) == before, "explicit comparison changed HEAD or index"
    _passive(data, project)
    requests = [x for x in data["traces"] if x["phase"] == "compare"]
    assert len(requests) == 1, (
        f"explicit comparison did not reach a unique handler: {requests}; "
        f"clicked={data.get('clicked')!r}; errors={data.get('errors')!r}; "
        f"text={data['result']['text']!r}")
    reply = requests[0]
    assert (reply["method"], reply["path"]) == ("POST", f"{STATUS_API}/compare"), reply
    assert json.loads(reply["body"]) == {"project": str(project), "protocol": 1}, reply
    assert reply["code"] == 200 and reply["data"]["protocol"] == 1, reply
    opens = {tuple(item) for item in reply["opens"]}
    assert opens <= {(0, rel) for rel in (RUNLOG, NEW_RUNLOG, STAMP, receipt.rel, ATTEMPT, LOCK)}, opens
    return data, reply, opens


def _changed(data, named):
    text = _text(data["result"], ACTIVE, DIVERGED, RUNLOG, NEW_RUNLOG)
    # Wording can vary. It must distinguish what changed, not give the same generic warning each time.
    patterns = {
        "old": r"(?:измен\w*|отлич\w*)[^.]{0,40}(?:стар|прежн)|(?:стар|прежн)\w*[^.]{0,30}измен",
        "new": r"(?:измен\w*|отлич\w*)[^.]{0,40}(?:нов|активн)|(?:нов|активн)\w*[^.]{0,30}измен",
        "both": r"(?:измен\w*|отлич\w*)[^.]{0,40}об[ае]|об[ае][^.]{0,40}(?:измен|отлич)",
    }
    assert re.search(patterns[named], text, re.IGNORECASE), f"did not describe {named} change: {text}"
    owner = r"(?:нов\w* панел|активн\w* пут|использу|читает)"
    path = re.escape(NEW_RUNLOG)
    assert re.search(rf"{owner}.{{0,85}}{path}|{path}.{{0,85}}{owner}", text, re.IGNORECASE), text
    for rel in PAIR.keys() | PAIR.values():
        assert rel not in data["result"]["html"], f"path rendered through an HTML sink: {rel}"
    return text


def _compare_changed(sv, project, other, receipt, named):
    data, _, opens = _comparison(sv, project, other, receipt)
    assert {(0, RUNLOG), (0, NEW_RUNLOG)} <= opens, f"real comparison did not read both files: {opens}"
    return _changed(data, named)


@test
def test_storage_v9_ui_after_real_cli_cutover_polls_metadata_and_distinguishes_both_writers(tmp: Path):
    sv, project, other = _fixture(tmp)
    receipt, stamp = _migrate(sv, project)
    baseline = (project / RUNLOG).read_bytes()
    first = _ui(sv, project, other)
    _text(first["mounted"], ACTIVE, RETAINED)
    _text(first["initial"], ACTIVE, RETAINED)
    _text(first["polled"], ACTIVE, RETAINED)
    _passive(first, project)

    old = write_panel_log(sv, project, sv.legacy(), "old-only", legacy=True)
    old_text = _compare_changed(sv, project, other, receipt, "old")
    new = write_panel_log(sv, project, sv.candidate(), "new-also", legacy=False)
    both_text = _compare_changed(sv, project, other, receipt, "both")
    assert_bytes(project, {RUNLOG: old, NEW_RUNLOG: new})
    put(project, RUNLOG, baseline)  # Leave only the new file different from the comparison base.
    new_text = _compare_changed(sv, project, other, receipt, "new")
    assert len({old_text, both_text, new_text}) == 3, "UI shows the same result for distinct outcomes"
    reopened = _ui(sv, project, other)
    _text(reopened["initial"], ACTIVE, DIVERGED, RUNLOG, NEW_RUNLOG)
    _passive(reopened, project)
    (project / RUNLOG).unlink()
    missing, _, opens = _comparison(sv, project, other, receipt)
    assert (0, RUNLOG) not in opens, f"comparison opened missing source: {opens}"
    _text(missing["result"], ACTIVE)
    assert re.search(r"нет файл|не найден|отсутств|сверка не подтверждена", missing["result"]["text"], re.IGNORECASE)
    receipt.assert_unchanged(project)
    assert_bytes(project, {STAMP: stamp, RUNLOG: None, NEW_RUNLOG: new})


@test
def test_storage_v9_ui_unusable_baseline_cannot_authorize_payload_reads(tmp: Path):
    sv, project, other = _fixture(tmp)
    receipt, stamp = _migrate(sv, project)
    existing = {rel: (project / rel).read_bytes() for rel in PAIR.keys() | PAIR.values()}
    # The second record parses and its digest is valid hex, but it attests to different bytes.
    wrong = json.dumps([{"old": RUNLOG, "sha256": "0" * 64}]).encode()
    attempt = (project / ATTEMPT).read_bytes()
    for content in (b"\x00\xffunreadable baseline", wrong):
        put(project, ATTEMPT, attempt)  # Each case starts from the real updater's successful observation.
        put(project, receipt.rel, content)
        data, reply, opens = _comparison(sv, project, other, receipt)
        for phase in ("initial", "polled", "result"):
            text = _text(data[phase], ACTIVE, UNVERIFIED)
            assert CHECKED.casefold() not in text.casefold(), text
        assert reply["data"].get("action") == "inspect", reply
        assert not opens & {(0, RUNLOG), (0, NEW_RUNLOG)}, opens
        assert_bytes(project, {STAMP: stamp, receipt.rel: content, **existing})


@test
def test_storage_v9_ui_deadline_exhaustion_does_not_confirm_a_comparison_or_revoke_the_stamp(tmp: Path):
    sv, project, other = _fixture(tmp)
    receipt, stamp = _migrate(sv, project)
    existing = {rel: (project / rel).read_bytes() for rel in (RUNLOG, NEW_RUNLOG)}
    # A deadline that expires before the bounded tree opens must also leave the failure on disk.
    data, reply, _ = _comparison(sv, project, other, receipt, seconds=0)
    assert reply["data"].get("phase") == "unconfirmed", reply
    _text(data["result"], ACTIVE, UNVERIFIED)
    reopened = _ui(sv, project, other)
    for phase in ("initial", "polled"):
        text = _text(reopened[phase], ACTIVE, UNVERIFIED)
        assert CHECKED.casefold() not in text.casefold(), text
    # A real pass restores the confirmed verdict, then the read budget expires inside the comparison.
    ok, ok_reply, _ = _comparison(sv, project, other, receipt)
    assert ok_reply["data"]["phase"] == "verified", ok_reply
    _text(ok["result"], ACTIVE, CHECKED)
    data, reply, _ = _comparison(sv, project, other, receipt, expire=[(0, RUNLOG), (0, NEW_RUNLOG)])
    assert reply["expired"], "comparison never reached the test clock cut point"
    assert reply["data"].get("action") == "budget", reply
    _text(data["result"], ACTIVE, UNVERIFIED)
    # The saved verdict, not only this reply, must stop claiming a confirmed pass: the panel polls it.
    reopened = _ui(sv, project, other)
    for phase in ("initial", "polled"):
        text = _text(reopened[phase], ACTIVE, UNVERIFIED)
        assert CHECKED.casefold() not in text.casefold(), text
    receipt.assert_unchanged(project)
    assert_bytes(project, {STAMP: stamp, **existing})


@test
def test_storage_v9_ui_byte_budget_bounds_explicit_comparison_without_revoking_stamp(tmp: Path):
    sv, project, other = _fixture(tmp)
    receipt, stamp = _migrate(sv, project)
    existing = {rel: (project / rel).read_bytes() for rel in PAIR.keys() | PAIR.values()}
    total = sum(map(len, existing.values()))
    # Only the limit is supplied by the test. The same real inputs and handler straddle it by one byte.
    for limit in (total, total - 1):
        data, reply, _ = _comparison(sv, project, other, receipt, byte_limit=limit)
        read = sum(n for clone, rel, n in reply["reads"] if clone == 0 and rel in existing)
        if limit == total:
            assert read == total and reply["data"]["phase"] == "verified", reply
            _text(data["result"], ACTIVE, CHECKED)
        else:
            assert 0 < read <= limit and reply["data"].get("action") == "budget", reply
            text = _text(data["result"], ACTIVE, UNVERIFIED)
            assert CHECKED.casefold() not in text.casefold(), text
        receipt.assert_unchanged(project)
        assert_bytes(project, {STAMP: stamp, **existing})


@test
def test_storage_v9_ui_reconnect_surfaces_actual_cli_deferral_reason_and_action(tmp: Path):
    sv, project, other = _fixture(tmp)
    foreign = (PRIVATE + "-foreign\n").encode()
    put(project, NEW_RUNLOG, foreign)
    before = git_snapshot(sv, project)
    cp = sv.update(project, rc=None, watch=WATCH)
    sv.assert_candidate_updater()
    assert git_snapshot(sv, project) == before
    refusal(cp, (RUNLOG, NEW_RUNLOG), secret=PRIVATE, reason=r"mismatch|differ|conflict|совпад|различ|конфликт")
    data = _ui(sv, project, other)
    text = _text(data["initial"], DEFERRED, ORIGINAL)
    _passive(data, project, required=ATTEMPT)
    assert re.search(r"различ|конфликт|не совпад", text, re.IGNORECASE), text
    assert re.search(r"сравните|сохраните|проверьте|разрешите|в отдельн|выберите", text, re.IGNORECASE), text
    assert ACTIVE.casefold() not in text.casefold(), text
    assert_bytes(project, {STAMP: None, NEW_RUNLOG: foreign})


@test
def test_storage_v9_ui_observer_positive_control_sees_content_read_by_real_runlog_api(tmp: Path):
    sv, project, other = _fixture(tmp)
    spec = {"path": "/api/runlog?project=" + quote(str(project)), "expire": [(0, RUNLOG)]}
    cp = sv.py(HERE / "storage_v9_panel_probe.py", sv.candidate(), project, other, json.dumps(spec), cwd=sv.tmp)
    data = json.loads(next(line[3:] for line in cp.stdout.splitlines() if line.startswith("AC ")))
    assert data["code"] == 200 and data["data"], data
    assert [0, RUNLOG] in data["opens"] and data["expired"], data

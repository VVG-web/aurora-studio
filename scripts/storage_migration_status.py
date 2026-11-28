"""Project-local migration metadata shared by the CLI and cockpit.

A baseline describes only bytes observed together during migration. The stamp, not
this record, selects the live paths. Status never reads the pair contents.
"""
from __future__ import annotations

import json
import os
import re
import time
from pathlib import Path

import project_storage as storage
from aurora_common import pid_alive
from project_tree import BoundaryError, ProjectTree
from storage_migration import (
    STAMP,
    AdmissionError,
    Budget,
    BudgetError,
    Copy,
    GitFiles,
    check_destinations,
    legacy_destination,
    pair_digests,
)

BASELINE = f"{storage.STATE}/storage-migration-baseline.json"
ATTEMPT = f"{storage.STATE}/storage-migration.json"
PROTOCOL = 1
METADATA_BYTES = 512 * 1024
MIGRATION_SECONDS = 120
MIGRATION_BYTES = 1024 * 1024 * 1024
COMPARE_SECONDS = 10
COMPARE_BYTES = 256 * 1024 * 1024
_PHASES = {"running", "ready", "deferred", "verified", "different", "unconfirmed"}
_CHANGES = {"old_changed", "new_changed", "both_changed", "old_missing", "new_missing", "both_missing", "unreadable"}


def has_stamp(tree: ProjectTree) -> bool:
    try:
        value = tree.read(STAMP, limit=128).decode("ascii").strip()
    except FileNotFoundError:
        return False
    except UnicodeError:
        raise BoundaryError(STAMP, "недействительный штамп локальных путей") from None
    if not storage.VERSION.fullmatch(value):
        raise BoundaryError(STAMP, "недействительный штамп локальных путей")
    return True


def _encoded(rel: str, value) -> bytes:
    data = (json.dumps(value, separators=(",", ":")) + "\n").encode("ascii")
    if len(data) > METADATA_BYTES:
        raise BudgetError(rel, "исчерпан лимит размера метаданных сверки")
    return data


def _read_json(tree: ProjectTree, rel: str):
    try:
        return json.loads(tree.read(rel, limit=METADATA_BYTES))
    except (ValueError, RecursionError) as e:
        raise AdmissionError(rel, "непригодные метаданные сверки") from e


def check_records(tree: ProjectTree, git: GitFiles) -> None:
    check_destinations(tree, [BASELINE, ATTEMPT], git)
    for rel in (BASELINE, ATTEMPT):
        _private_record(tree, rel)


def _private_record(tree: ProjectTree, rel: str):
    info = tree.check_file(rel)
    if info is not None and info.st_nlink != 1:
        raise AdmissionError(rel, "метаданным сверки нужен отдельный файл без жёстких ссылок")
    return info


def _baseline_signature(tree: ProjectTree) -> list[int]:
    info = _private_record(tree, BASELINE)
    if info is None or not info.st_ino or info.st_size > METADATA_BYTES:
        raise AdmissionError(BASELINE, "нет подтверждённой базы сравнения")
    return [info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns]


def save_baseline(tree: ProjectTree, rows: list[dict], budget: Budget) -> list[int]:
    data = _encoded(BASELINE, rows)
    try:
        tree.write(BASELINE, data, exclusive=True, mode=0o600, before_publish=lambda: budget.check(BASELINE))
    except FileExistsError:
        pass  # a retry may accept the same confirmed metadata, never replace it
    proof = _baseline_signature(tree)
    if tree.read(BASELINE, limit=METADATA_BYTES) != data or _baseline_signature(tree) != proof:
        raise AdmissionError(BASELINE, "существующая база не совпадает с проверенными парами")
    return proof


def save_attempt(tree: ProjectTree, phase: str, *, budget: Budget | None = None,
                 at: int | None = None, **result) -> None:
    _private_record(tree, ATTEMPT)
    if phase in ("running", "ready"):
        result["pid"] = os.getpid()
    data = _encoded(ATTEMPT, {"protocol": PROTOCOL, "phase": phase,
                              "at": int(time.time()) if at is None else at, **result})
    guard = (lambda: budget.check(ATTEMPT)) if budget is not None else None
    tree.write(ATTEMPT, data, mode=0o600, before_publish=guard)


def failure(exc: OSError) -> dict:
    if isinstance(exc, BudgetError):
        return {"path": exc.path, "reason": exc.reason, "action": "budget"}
    if isinstance(exc, BoundaryError):
        return {"path": exc.path, "reason": exc.reason, "action": "inspect"}
    if isinstance(exc, FileNotFoundError):
        return {"path": BASELINE, "reason": "нет читаемой базы сравнения", "action": "inspect"}
    return {"reason": "файловая операция не завершилась", "action": "inspect"}


def save_refusal(tree: ProjectTree, active: bool, exc: OSError) -> None:
    record = _read_attempt(tree) if active else {}
    save_attempt(tree, "unconfirmed" if active else "deferred", tracked=record.get("tracked", []),
                 proof=record.get("proof"), **failure(exc))


def _display(text: str) -> str:
    return text.encode("utf-8", "backslashreplace").decode("utf-8")


def _result(active: bool | None, phase: str, **details) -> dict:
    layout = "unknown" if active is None else "local" if active else "legacy"
    for field in ("reason", "path"):
        if field in details:
            details[field] = _display(details[field])
    return {"protocol": PROTOCOL, "layout": layout, "phase": phase, **details}


def _read_attempt(tree: ProjectTree) -> dict:
    """Validate the local record before presenting it; never return hashes or arbitrary keys."""
    try:
        _private_record(tree, ATTEMPT)
        value = _read_json(tree, ATTEMPT)
    except OSError:
        return {}
    if not isinstance(value, dict) or value.get("protocol") != PROTOCOL:
        return {}
    if not isinstance(value.get("phase"), str) or value["phase"] not in _PHASES:
        return {}
    if type(value.get("at")) is not int or not 0 < value["at"] <= int(time.time()) + 60:
        return {}
    tracked = value.get("tracked", [])
    changes = value.get("pairs", [])
    if not isinstance(tracked, list) or not all(isinstance(s, str) for s in tracked):
        return {}
    if not isinstance(changes, list):
        return {}
    for row in changes:
        if not isinstance(row, dict) or set(row) != {"old", "new", "change"}:
            return {}
        if not all(isinstance(s, str) for s in row.values()) or row["change"] not in _CHANGES:
            return {}
        try:
            if legacy_destination(row["old"]) != row["new"] or row["new"] == STAMP:
                return {}
        except BoundaryError:
            return {}
    return {"phase": value["phase"], "at": value["at"],
            "tracked": list(map(_display, tracked)),
            "pairs": [{k: _display(v) for k, v in row.items()} for row in changes],
            "proof": value.get("proof"), "pid": value.get("pid"),
            **{k: _display(value[k]) for k in ("path", "reason", "action") if isinstance(value.get(k), str)}}


def status(project: str | Path) -> dict:
    """Two bounded reads; only stat the baseline. No Git or project-data access."""
    try:
        with ProjectTree(project, read_only=True) as tree:
            active = has_stamp(tree)
            record = _read_attempt(tree)
            phase = record.pop("phase", "")
            proof = record.pop("proof", None)
            pid = record.pop("pid", None)
            if active and phase in ("ready", "verified", "different"):
                try:
                    if proof != _baseline_signature(tree):
                        raise AdmissionError(BASELINE, "база изменилась после последней сверки")
                except OSError as exc:
                    return _result(True, "unconfirmed", tracked=record["tracked"], **failure(exc))
    except OSError as exc:
        return _result(None, "unconfirmed", **failure(exc))
    if active:
        phase = "verified" if phase == "ready" else phase
        return _result(True, phase if phase in ("verified", "different", "unconfirmed") else "unconfirmed", **record)
    if (phase in ("running", "ready") and time.time() - record["at"] < MIGRATION_SECONDS
            and type(pid) is int and 0 < pid <= 0x7FFFFFFF and pid_alive(pid)):
        return _result(False, "running", **record)
    if phase == "deferred":
        return _result(False, "deferred", **record)
    if phase:
        return _result(False, "deferred", action="inspect", reason="штамп перехода не опубликован")
    return _result(False, "pending")


def _baseline_rows(tree: ProjectTree) -> list[dict]:
    value = _read_json(tree, BASELINE)
    if not isinstance(value, list):
        raise AdmissionError(BASELINE, "база сравнения не подходит этому переходу")
    seen: set[str] = set()
    rows = []
    for row in value:
        if (not isinstance(row, dict) or set(row) != {"old", "sha256"}
                or not all(isinstance(v, str) for v in row.values()) or row["old"] in seen
                or not re.fullmatch(r"[0-9a-f]{64}", row["sha256"]) or (new := legacy_destination(row["old"])) in (None, STAMP)):
            raise AdmissionError(BASELINE, "неизвестная пара или контрольная сумма в базе сравнения")
        seen.add(row["old"])
        rows.append({**row, "new": new})
    return rows


def _change(tree: ProjectTree, row: dict, budget: Budget) -> str:
    old, new = row["old"], row["new"]
    try:
        missing = tree.check_file(old) is None, tree.check_file(new) is None
        if any(missing):
            return {(True, True): "both_missing", (True, False): "old_missing", (False, True): "new_missing"}[missing]
        old_hash, new_hash = pair_digests(tree, Copy(old, new), budget)
    except BudgetError:
        raise
    except OSError:
        return "unreadable"
    expected = row["sha256"].encode("ascii")
    return {(True, True): "both_changed", (True, False): "old_changed", (False, True): "new_changed"}.get(
        (old_hash != expected, new_hash != expected), "")


def _compare(tree: ProjectTree, budget: Budget) -> tuple[str, dict]:
    changes = []
    for row in _baseline_rows(tree):
        budget.check(row["old"])
        if change := _change(tree, row, budget):
            changes.append({"old": row["old"], "new": row["new"], "change": change})
    budget.check(BASELINE)
    complete = all(row["change"].endswith("_changed") for row in changes)
    if not complete:
        phase = "unconfirmed"
    else:
        phase = "different" if changes else "verified"
    return phase, {"pairs": changes}


def _save_unconfirmed(project: str | Path, at: int, exc: OSError) -> bool:
    """Record a failed pass through a fresh tree when the bounded one is unusable."""
    import engine_txn as txn

    try:
        with ProjectTree(project) as tree:
            if not has_stamp(tree):
                return False
            record = _read_attempt(tree)
            lock = txn.update_lock(tree.root, tree=tree)
            if not lock.acquire(timeout=0):
                return False  # another updater owns the record
            try:
                tree.bind_lock(lock)
                save_attempt(tree, "unconfirmed", at=at, tracked=record.get("tracked", []),
                             proof=record.get("proof"), **failure(exc))
                return True
            finally:
                lock.release()
    except OSError:
        return False


def compare(project: str | Path) -> dict:
    """An explicit check of the baseline's known pairs. Never writes the pair or baseline."""
    import engine_txn as txn

    active = None
    # Keep the attempt readable even when wall time jumps during a bounded read.
    at = int(time.time())
    budget = Budget(seconds=COMPARE_SECONDS, byte_limit=COMPARE_BYTES)
    try:
        with ProjectTree(project, deadline=budget.until) as tree:
            active = has_stamp(tree)
            if not active:
                return status(project)
            record = _read_attempt(tree)

            def _record_failure(exc, held=None):
                """Leave the failure on disk so a passive poll cannot repeat the old verdict."""
                if held is None:
                    _save_unconfirmed(project, at, exc)
                    return
                try:
                    tree.bind_lock(held)
                    save_attempt(tree, "unconfirmed", at=at, tracked=record.get("tracked", []),
                                 proof=record.get("proof"), **failure(exc))
                except OSError:
                    pass

            try:
                txn.check_update_lock(tree)
                check_destinations(tree, [ATTEMPT, txn.UPDATE_LOCK])
                lock = txn.update_lock(tree.root, tree=tree)
                if not lock.acquire(timeout=0.5):
                    return _result(True, "unconfirmed", reason="проект обновляется", action="busy")
                try:
                    tree.bind_lock(lock)
                    git = GitFiles.read(tree, ATTEMPT)
                    check_destinations(tree, [ATTEMPT], git)
                    tracked = record.get("tracked", [])
                    proof = record.get("proof")
                    check_destinations(tree, [BASELINE], git)
                    if proof != _baseline_signature(tree):
                        raise AdmissionError(BASELINE, "база не совпадает с записью о переносе")
                    phase, details = _compare(tree, budget)
                    if proof != _baseline_signature(tree):
                        raise AdmissionError(BASELINE, "база изменилась при сверке")
                    save_attempt(tree, phase, budget=budget, at=at, proof=proof, tracked=tracked, **details)
                except OSError as exc:
                    # Save inside the lock: after release the tree refuses writes,
                    # and a failed pass must not leave the previous verdict current.
                    _record_failure(exc, held=lock)
                    return _result(True, "unconfirmed", **failure(exc))
                finally:
                    lock.release()
            except OSError as exc:
                # A failure before the lock (for example a Git deadline) must not
                # keep the previous verdict either; a busy updater keeps its own.
                _record_failure(exc)
                return _result(True, "unconfirmed", **failure(exc))
        return status(project)
    except OSError as exc:
        # The bounded tree may not even open (for example a Git deadline).
        recorded = _save_unconfirmed(project, at, exc)
        return _result(True if recorded else active, "unconfirmed", **failure(exc))

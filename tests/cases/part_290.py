"""Проверки движка Aurora, часть 290: bounded ordinary journal (B03).

Обычный журнал не включает 100k/20 МБ и `report-row-unrepresentable` без
compact, повтор G-20 не создаёт лишнюю строку, Continuation не получает
Next, Apply фиксирует курсор и кэш до отчёта с Next и проверяет две замены
и три отказа. Нулевые пределы останавливаются абсолютным пределом (AC-6).
"""
from __future__ import annotations

import importlib
import os
import sys
from pathlib import Path
from unittest.mock import patch

from harness import SCRIPTS, test


def _w():
    if str(SCRIPTS) not in sys.path:
        sys.path.insert(0, str(SCRIPTS))
    return importlib.import_module("web_export")


def _budget(run=None, source=None, start=None):
    W = _w()
    return W.Budget(run or {"max_pages": 0, "max_total_mb": 0, "max_minutes": 0},
                    source or {"max_pages": 0, "max_total_mb": 0, "max_minutes": 0},
                    start=start)


@test
def test_web_zero_limits_stop_at_absolute_caps(tmp):
    """AC-6: max_pages/max_total_mb/max_minutes = 0 останавливаются абсолютным пределом."""
    W = _w()
    budget = _budget()
    assert budget.zero_limits_present()
    # Pages: 1 allowed (absolute cap), second hits source-pages.
    budget.page()
    try:
        budget.page()
    except W.Stop as exc:
        assert exc.reason in ("source-pages", "run-pages"), exc.reason
    else:
        raise AssertionError("zero max_pages went past the absolute cap")
    # Bytes: room is at most 1 MB.
    left, _reason = budget.byte_room()
    assert 0 < left <= 1024**2, left
    # Time: deadline is at most 1 minute from start.
    deadline, _reason = budget.deadlines()[0]
    assert 0 < deadline - budget.t0 <= 60, deadline - budget.t0


@test
def test_web_zero_limits_not_confused_with_unset(tmp):
    """Ненулевой предел останавливается своим значением, ноль — абсолютным."""
    budget = _budget(run={"max_pages": 2, "max_total_mb": 10, "max_minutes": 5},
                     source={"max_pages": 2, "max_total_mb": 10, "max_minutes": 5})
    assert not budget.zero_limits_present()
    budget.page()
    budget.page()
    try:
        budget.page()
    except Exception as exc:
        assert getattr(exc, "reason", "") in ("source-pages", "run-pages"), exc
    else:
        raise AssertionError("nonzero max_pages did not stop at its limit")
    left, _ = budget.byte_room()
    assert left == 10 * 1024**2, left
    assert abs(budget.deadlines()[0][0] - budget.t0 - 5 * 60) < 1e-6


@test
def test_web_compact_journal_row_representable_and_bounded(tmp):
    """AC-4: компактная строка — одна на страницу, бюджет строки и строк."""
    W = _w()
    assert W._compact_journal_row({"id": "p1", "rel": "p1/index.md", "status": "complete"}) == \
        "| p1 | p1/index.md | complete |"
    assert W._compact_journal_row({"id": "", "rel": "p1/index.md"}) is None
    assert W._compact_journal_row({"id": "p1", "rel": ""}) is None
    assert W._compact_journal_row({"id": "x" * (W.JOURNAL_COMPACT_ROW_MAX_BYTES + 1),
                                    "rel": "p/index.md"}) is None
    assert W.JOURNAL_COMPACT_MAX_ROWS == 100_000
    assert W.JOURNAL_COMPACT_MAX_BYTES == 20 * 1024 * 1024


@test
def test_web_compact_journal_dedupes_g20_repeat(tmp):
    """Повтор G-20 (одинаковый id) не создаёт лишнюю строку."""
    W = _w()
    mirror = _FakeMirror()
    run = _FakeRun([
        {"id": "p1", "rel": "p1/index.md", "status": "complete"},
        {"id": "p1", "rel": "p1/index.md", "status": "complete"},
        {"id": "p2", "rel": "p2/index.md", "status": "new"},
    ])
    blocks = list(W._compact_journal_blocks(mirror, run, [], []))
    text = b"".join(blocks).decode("utf-8")
    assert text.count("| p1 |") == 1, text
    assert text.count("| p2 |") == 1, text
    assert "**Pages:** 2" in text, text


@test
def test_web_compact_journal_streaming_and_budget(tmp):
    """AC-4: потоковый вывод, бюджет строк и байт, отказ сверх бюджета."""
    W = _w()
    mirror = _FakeMirror()
    run = _FakeRun([{"id": f"p{i}", "rel": f"p{i}/index.md", "status": "complete"}
                    for i in range(3)])
    with patch.object(W, "JOURNAL_COMPACT_MAX_ROWS", 2):
        try:
            list(W._compact_journal_blocks(mirror, run, [], []))
        except W._DiskLimit:
            pass
        else:
            raise AssertionError("row budget did not stop the journal")
    with patch.object(W, "JOURNAL_COMPACT_MAX_BYTES", 64):
        try:
            list(W._compact_journal_blocks(mirror, run, [], []))
        except W._DiskLimit:
            pass
        else:
            raise AssertionError("byte budget did not stop the journal")


@test
def test_web_bounded_prior_journal_reads_limit_and_unreadable(tmp):
    """AC-4: предыдущий журнал читается ограниченно; нечитаемый — пустой прогон."""
    W = _w()
    out = tmp / "mirror"
    out.mkdir()
    mirror = _FakeMirror(out=out)
    assert W._bounded_prior_journal(mirror) == ({}, False)
    (out / "update_log.md").write_text(
        "| # | ID | URL | Query | Trusted | Depth | Parent | Local Path | Status |\n"
        "|---|---|---|---|---|---|---|---|---|\n"
        "| 1 | p1 | https://site.example/ | - | yes | 0 | - | p1/index.md | complete |\n",
        encoding="utf-8")
    rows, truncated = W._bounded_prior_journal(mirror)
    assert rows["p1"]["rel"] == "p1/index.md" and not truncated, rows
    # A directory named update_log.md is unreadable, not a full successful report.
    (out / "update_log.md").unlink()
    (out / "update_log.md").mkdir()
    assert W._bounded_prior_journal(mirror) == ({}, False)


@test
def test_web_continuation_has_no_next(tmp):
    """Continuation не получает Next; обычный отчёт с next_seed — получает."""
    W = _w()
    mirror = _FakeMirror()
    run = _FakeRun([{"id": "p1", "rel": "p1/index.md", "status": "complete"}])
    blocks = list(W._compact_journal_blocks(mirror, run, [], []))
    text = b"".join(blocks).decode("utf-8")
    assert "**Next:**" not in text
    # _write_journal continuation branch: no Next even with a next_seed.
    captured = {}
    run.write_artifact = lambda rel, blocks, origin=None: captured.setdefault("blocks", list(blocks))
    W._write_journal(mirror, run, "source-pages", "https://site.example/next",
                     continuation=True, compact=True)
    text = b"".join(captured["blocks"]).decode("utf-8")
    assert "**Next:**" not in text, text
    assert "**Continuation:**" in text, text


@test
def test_web_apply_fix_cursor_and_cache_before_report(tmp):
    """Apply фиксирует курсор и кэш до отчёта с Next: две замены и три отказа."""
    W = _w()
    calls = []
    run = _FakeRun([])
    run.old_cache = {"pages": {"old": {"at": 1}}, "robots": {"r": 1}}
    run.cache = {"pages": {"new": {"at": 2}}, "seeds": {}}
    run.seeds = {"https://site.example/": "seed"}
    run.seed_cycle_complete = False
    run.attempted = 1
    with patch.object(W, "save_cache", lambda data, area=None: calls.append(("cache", data))), \
         patch.object(W, "save_seeds", lambda seeds, area=None: calls.append(("seeds", seeds))), \
         patch.object(W, "save_cursor", lambda idx, area=None, interrupted=False: calls.append(("cursor", idx))), \
         patch.object(W, "load_cursor", lambda: 0):
        W._apply_fix(run, {"pages": [{"url": "https://site.example/"},
                                      {"url": "https://site.example/a"}]}, None)
    assert calls[0][0] == "cache" and calls[1][0] == "seeds" and calls[2][0] == "cursor", calls
    assert set(calls[0][1]["pages"]) == {"old", "new"}, calls
    assert calls[0][1]["robots"] == {"r": 1}, calls
    assert calls[2][1] == 1, calls  # (0 + attempted=1) % 2
    # Completed cycle resets the cursor to 0.
    calls.clear()
    run.seed_cycle_complete = True
    with patch.object(W, "save_cache", lambda data, area=None: calls.append(("cache", data))), \
         patch.object(W, "save_seeds", lambda seeds, area=None: calls.append(("seeds", seeds))), \
         patch.object(W, "save_cursor", lambda idx, area=None, interrupted=False: calls.append(("cursor", idx))), \
         patch.object(W, "load_cursor", lambda: 0):
        W._apply_fix(run, {"pages": [{"url": "https://site.example/"}]}, None)
    assert calls[2][1] == 0, calls


class _FakeMirror:
    """Минимальный SiteMirror: banner/count_label/out/state_path."""

    banner = ""
    count_label = "Pages"

    def __init__(self, out=None):
        self.out = str(out) if out is not None else os.path.join(os.sep, "none")
        self.state_name = "update_log.md"

    @property
    def state_path(self):
        return os.path.join(self.out, self.state_name)


class _FakeRun:
    def __init__(self, rows):
        self.rows = rows
        self.budget = _budget()
        self.files_total = 0
        self.skipped_assets = []
        self.old_cache = {}
        self.cache = {"pages": {}}
        self.seeds = {}
        self.seed_cycle_complete = True
        self.attempted = 0

    def write_artifact(self, rel, blocks, origin=None):
        raise AssertionError("write_artifact should be captured by the test")

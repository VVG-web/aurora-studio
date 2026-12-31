"""Проверки движка Aurora, часть 295: сводка нагрузочного гейта fail-closed (RFC 0020 §6).

Гейт `tests/perf/web_100k.py` не входит в `run_tests.py` и нагрузку здесь не запускает:
проверяется его сводка. Раньше `build_summary` безусловно ставил `complete=True, rc=0`,
и пустой список замеров проходил как успех, а `gate_artifact_safe` проверял только ключи
и пути — синтетическая метка, имя раннера или «версия» вроде `models/current` проходили
как обезличенные. Здесь: полнота выводится из фактов, а допуск значений — из схемы.

Замер G-20 считается один раз за прогон и переиспользуется: он детерминирован, а
четыре одинаковых арифметических прогона добавили бы минут к набору без нового
покрытия.
"""
from __future__ import annotations

import contextlib
import copy
from functools import cache
import io
import json
import math
import os
import sys
import tempfile
from pathlib import Path
from unittest.mock import patch

from harness import KIT, test

if str(KIT / "tests" / "perf") not in sys.path:
    sys.path.insert(0, str(KIT / "tests" / "perf"))

import web_100k as G  # noqa: E402 — гейт лежит вне tests/cases и импортируется по пути

_G20: list = []
RUN = "b81f16a5bd674109ab7ee2932cc12aba"



def _g20() -> dict:
    """Фактический замер допуска отчёта, один раз за прогон."""
    if not _G20:
        _G20.append(G.oracle_g20())
    return copy.deepcopy(_G20[0])


@cache
def _measured_fixture() -> dict:
    # Генератор и тип тома настоящие. Свободное место делят все процессы раннера:
    # в тесте логики допуска подаём две фиксированные точки, включая отказ ниже.
    with tempfile.TemporaryDirectory(prefix="aurora-gate-") as directory, \
            patch.object(G, "free_bytes", side_effect=(2**30, 2**30 - 20_000_000)):
        return G.oracle_fixture("1k", Path(directory))


def _fixture() -> dict:
    return _measured_fixture().copy()


@test
def test_web_gate_empty_summary_is_not_complete(_t):
    """Зонд ревью: `build_summary([])` не даёт `complete=True, rc=0`.

    Успех без нагрузки — худший из возможных исходов гейта: он читается как «пороги
    пройдены». Признак полноты обязан быть независим от `rc` и выводиться из фактов.
    """
    empty = G.build_summary([])
    assert empty["complete"] is False and empty["rc"] == 2, empty
    assert "stage-missing" in empty["defects"], empty["defects"]

    # Незнакомый или пустой оракул — тоже не полнота: нечего сверять.
    for junk in ([{"oracle": "unknown"}], [{"oracle": "g20", "cases": []}], [None]):
        summary = G.build_summary(junk)
        assert summary["complete"] is False and summary["rc"] == 2, (junk, summary)


@test
def test_web_gate_requires_closed_stages(_t):
    """Этапы вне стенда (sync, audit, paths) не считаются пройденными по умолчанию.

    Заверение принимается только с тем же SHA кандидата, `rc=0` и положительными
    замерами wall и RSS: «этап закрыт» не выводится из отсутствия возражений.
    """
    results = [_fixture()]
    open_stages = G.build_summary(results, gate_wall_s=1.0)
    assert open_stages["complete"] is False, open_stages["defects"]
    for stage in G.EXTERNAL_STAGES:
        assert f"stage-{stage}-missing" in open_stages["defects"], open_stages["defects"]

    stages = G._self_attestation(results[0], RUN)
    for broken in ({"rc": 1}, {"candidate_sha": "0" * 40}, {"wall_s": 0},
                   {"rss_peak_bytes": 0}, {"rss_peak_bytes": 2**30 + 1},
                   {"wall_s": float("inf")}, {"rc": False}):
        bad = {**stages, "sync": {**stages["sync"], **broken}}
        summary = G.build_summary(results, stages=bad, run_id=RUN, gate_wall_s=1.0)
        assert "stage-sync-missing" in summary["defects"], (broken, summary["defects"])


@test
def test_web_gate_full_summary_is_complete(_t):
    """Положительный контроль: фактические замеры обоих оракулов закрывают сводку.

    Без положительного пути любой отказ можно было бы объявить «правильным fail-closed»:
    гейт обязан проходить ровно тогда, когда измерены допуск отчёта, генерация профиля,
    занятие тома и закрыты внешние этапы.
    """
    fixture = _fixture()
    stages = G._self_attestation(fixture, RUN)
    summary = G.build_summary([_g20(), fixture], stages=stages, run_id=RUN, gate_wall_s=1.0,
                              gate_rss_peak_bytes=1024)
    assert summary["complete"] is True, summary["defects"]
    assert summary["rc"] == 0 and summary["stages"] == list(G.EXTERNAL_STAGES), summary

    safe, reason = G.gate_artifact_safe(summary)
    assert safe, f"своя полная сводка не прошла допуск: {reason}"

    # Недостроенный профиль (не все файлы на диске) — неполная сводка, а не PASS.
    inconsistent = {**fixture, "volume_free_after_bytes": fixture["volume_free_before_bytes"] + 1}
    bad = G.build_summary([_g20(), inconsistent], stages=stages, run_id=RUN, gate_wall_s=1.0)
    assert bad["rc"] == 2 and "fixture-volume-inconsistent" in bad["defects"]
    assert "python" not in summary
    fixture["files_on_disk"] -= 1
    broken = G.build_summary([_g20(), fixture], stages=stages, run_id=RUN, gate_wall_s=1.0)
    assert broken["complete"] is False and "fixture-files-short" in broken["defects"]


@test
def test_web_gate_rejects_stale_partial_or_replayed_sync(_t):
    """RC0, тот же SHA и полные числа в старом отчёте не закрывают текущий запуск."""
    fixture = _fixture()
    results = [_g20(), fixture]
    stages = G._self_attestation(fixture, RUN)
    before = G.build_summary(results, stages=stages, run_id=RUN, gate_wall_s=1.0,
                             gate_rss_peak_bytes=1024)
    assert before["complete"] and before["rc"] == 0, before["defects"]
    for fields in ({"stop": "report-budget"}, {"seed_cycle_complete": False},
                   {"pages": 999, "assets": 4995, "report_pages": 1000, "report_assets": 5000},
                   {"report_pages": 998}, {"report_assets": 4999},
                   {"control_sha256": "c" * 64}, {"run_id": "d" * 32},
                   {"report_run_id": "e" * 32}, {"profile": "100k"},
                   {"platform": "other"}, {"filesystem": "other"}):
        invalid = {**stages, "sync": {**stages["sync"], **fields}}
        bad = G.build_summary(results, stages=invalid, run_id=RUN, gate_wall_s=1.0)
        assert bad["rc"] == 2 and not bad["complete"] and "sync" not in bad["stages"], fields
    missing = dict(stages["sync"])
    del missing["seed_cycle_complete"]
    for invalid in ({**stages, "sync": missing}, {**stages, "sync-repeat": stages["sync"]},
                    {**stages, "sync-repeat": {**stages["sync-repeat"], "unchanged": False}}):
        assert G.build_summary(results, stages=invalid, run_id=RUN, gate_wall_s=1.0)["rc"] == 2
    assert G.build_summary(results, stages=stages, run_id="f" * 32, gate_wall_s=1.0)["rc"] == 2
    for stage, fields in (("audit", {"audit_heads": 999}), ("audit", {"tree_walks": 2}),
                          ("paths", {"partial": True}), ("paths", {"walk_completed": False}),
                          ("paths", {"unreadable": True}), ("paths", {"refused": "recovery"})):
        invalid = {**stages, stage: {**stages[stage], **fields}}
        bad = G.build_summary(results, stages=invalid, run_id=RUN, gate_wall_s=1.0)
        assert bad["rc"] == 2 and stage not in bad["stages"], fields


@test
def test_web_gate_g20_thresholds_are_measured_not_declared(_t):
    """Контроль переполнения обязан отвергаться, положительная форма — пройти целиком.

    Порог 20 МБ и 100 000 строк не считается выполненным, если он не проверялся:
    принятый контроль переполнения или укороченная серия строк дают неполную сводку.
    """
    oracle = _g20()
    for case in oracle["cases"]:
        if case["control"] == "g20_overflow":
            case["fits"] = True
    fixture = _fixture()
    summary = G.build_summary([oracle, fixture], stages=G._self_attestation(fixture, RUN),
                              run_id=RUN, gate_wall_s=1.0)
    assert summary["complete"] is False, summary["defects"]
    assert "g20-overflow-accepted" in summary["defects"], summary["defects"]

    oracle = _g20()
    for case in oracle["cases"]:
        if case["control"] == "g20_clean" and case["format"] == "compact":
            case["rows_admitted"] -= 1
    summary = G.build_summary([oracle, fixture], stages=G._self_attestation(fixture, RUN),
                              run_id=RUN, gate_wall_s=1.0)
    assert summary["complete"] is False, summary["defects"]
    assert "g20-rows-short" in summary["defects"], summary["defects"]


@test
def test_web_gate_value_schema_refuses_synthetic_labels(_t):
    """Допуск по значениям, а не только по ключам и путям (B06).

    Скан ключей и regex по путям пропускали синтетические значения: `models/current`,
    имя раннера, строковую метку вместо замера и «хеш» произвольной длины. Схема
    значений закрывает это: перечислимые поля из фиксированного словаря, хеши нужной
    длины, поля замера — только числа.
    """
    planted = ({"oracle": "g20", "reason": "models/current"},
               {"oracle": "g20", "name": "models/current"},
               {"oracle": "g20", "name": "runner-local-7"},
               {"oracle": "g20", "control": "g20_invented"},
               {"oracle": "g20", "format": "wide"},
               {"oracle": "fixture", "profile": "1m"},
               {"oracle": "g20", "candidate_sha": "not-a-sha"},
               {"oracle": "g20", "control_sha256": "abc"},
               {"oracle": "g20", "wall_s": "быстро"},
               {"oracle": "g20", "python": "runner-1.2.3"},
               {"oracle": "g20", "python": "3.14.0"},
               {"oracle": "g20", "platform": "SomeLocalBuild"},
               {"oracle": "summary", "host_class": "staging"})
    for bad in planted:
        refused, why = G.gate_artifact_safe(bad)
        assert not refused, f"пропущено значение вне схемы: {bad} ({why})"

    # Тот же набор полей внутри разрешённого списка обязан пройти: отказ берётся из
    # значений, а не из присутствия поля.
    ok, reason = G.gate_artifact_safe({"oracle": "g20", "control": "g20_clean",
                                       "format": "compact", "wall_s": 1.0,
                                       "candidate_sha": "0" * 40})
    assert ok, reason


@test
def test_web_gate_cli_rc_follows_completeness(_t):
    """CLI возвращает RC сводки, а не 0 при любой прошедшей приватности форме.

    Замеры подменяются уже посчитанными: проверяется развилка кода возврата в `main`,
    а не оракулы (они — в предыдущих проверках и в `--self-test` самого гейта).
    """
    oracle_g20, oracle_fixture = _g20(), _fixture()
    attest = _t / "attest.json"
    stages = G._self_attestation(oracle_fixture, RUN)
    envelope = {"schema_version": 1, "synthetic": False, "stages": stages}
    argv = ["--oracle", "all", "--profile", "1k", "--scratch", str(_t)]

    def run(*extra, samples=(100, 300)):
        with patch.object(G, "oracle_g20", lambda: oracle_g20), \
                patch.object(G, "oracle_fixture", lambda profile, scratch: oracle_fixture), \
                patch.object(G, "rss_bytes", side_effect=samples), \
                patch.object(G.time, "monotonic", side_effect=(10.0, 10.25)), \
                contextlib.redirect_stdout(io.StringIO()), \
                contextlib.redirect_stderr(io.StringIO()):
            rc = G.main([*argv, *extra])
        return rc, json.loads((_t / "measurements.json").read_text(encoding="utf-8"))["gate"]

    assert run()[0] == 2, "CLI вышел нулём без заверений внешних этапов"
    args = ("--attest", str(attest), "--run-id", RUN)
    for patch_fields in ({"schema_version": 2}, {"schema_version": True}, {"synthetic": True}):
        for source in ({**envelope, **patch_fields},
                       {**envelope, "stages": {**stages, "audit": {**stages["audit"], **patch_fields}}}):
            attest.write_text(json.dumps(source), encoding="utf-8")
            assert G.load_attestations(str(attest)) == {}, source
            rc, summary = run(*args)
            assert rc == 2 and not summary["attested"] and not summary["complete"], summary

    attest.write_text(json.dumps(envelope), encoding="utf-8")
    assert G.load_attestations(str(attest)) == stages, "метаданные этапов потеряны"
    for samples in ((100, 300), (300, 100)):
        rc, summary = run(*args, samples=samples)
        assert rc == 0 and summary["complete"], summary
        assert summary["gate_wall_s"] == 0.25 and summary["gate_rss_peak_bytes"] == 300, summary
    for invalid in (None, 0, True, 1.5, -1):
        for samples in ((300, invalid), (invalid, 300)):
            rc, summary = run(*args, samples=samples)
            assert rc == 2 and "gate-unmeasured" in summary["defects"], (samples, summary)
            assert "gate_rss_peak_bytes" not in summary, summary


@test
def test_web_gate_stage_closure_requires_integer_measurements(_t):
    fixture = _fixture()
    stages = G._self_attestation(fixture, RUN)
    for stage, field in (("sync", "rss_peak_bytes"), ("sync", "report_pages"),
                         ("sync-repeat", "report_assets"), ("audit", "audit_heads"),
                         ("paths", "schema_version")):
        row = stages[stage]
        assert G.stage_closed(stage, row, fixture, RUN), (stage, row)
        for invalid in (True, float(row[field]), row[field] + 0.5, [row[field]], {}, None):
            assert not G.stage_closed(stage, {**row, field: invalid}, fixture, RUN), (field, invalid)


# ------------------------------------------------- прямые границы независимого ревью G-r2

@cache
def _g20_forms() -> tuple:
    """Фактические размеры обеих устанавливаемых форм положительной геометрии G-20.

    Замер один раз за прогон: оракул детерминирован, а пересчёт на каждой границе
    добавился бы минуты без нового покрытия.
    """
    for case in G.oracle_g20()["cases"]:
        if case["control"] == "g20_clean" and case["format"] == "compact":
            return case["form_continuation_bytes"], case["form_next_bytes"]
    raise AssertionError("оракул G-20 не дал положительной компактной формы")


def _web_export():
    if str(KIT / "scripts") not in sys.path:
        sys.path.insert(0, str(KIT / "scripts"))
    import web_export as W
    W.ReportBudget = G.ReportBudget
    W.REPORT_ROWS_MAX = G.REPORT_ROWS_MAX
    W.REPORT_BYTES_MAX = G.REPORT_BYTES_MAX
    return W


def _overflow_record() -> dict:
    """Запись переполнения: те же значения, что в контроле `g20_overflow` (§5)."""
    return {"id": "f" * 64, "url": "https://example.com/p/00/slug", "query": "0123456789abcdef",
            "trusted": True, "depth": 2, "parent": "f" * 64,
            "rel": "p/00/slug/index.md", "status": "kept"}


def _form_bytes(W, tail: list) -> int:
    """Байты хвоста образа той же сериализацией, что и допуск (AC-3)."""
    return sum(W.ReportBudget.line_bytes(line) for line in tail)


def _empty_forms(W, compact: bool) -> tuple:
    """Размеры обоих образов пустого допуска: (Continuation, Next)."""
    mirror = W.SiteMirror(str(Path(tempfile.gettempdir()) / "нет-такого-зеркала"))
    mirror.compact = compact
    budget = W.ReportBudget(mirror, compact=compact)
    return budget.forms()


def _record_row_bytes(W, rec: dict, compact: bool) -> int:
    """Байты строки записи с номером максимальной ширины: резерв допуска (AC-3).

    Допуск хранит на строку именно `row_bytes` (номер — максимальной ширины), поэтому
    дельта образа после добавления строки равна ей, а не длине строки с текущим номером.
    """
    mirror = W.SiteMirror(str(Path(tempfile.gettempdir()) / "нет-такого-зеркала"))
    mirror.compact = compact
    budget = W.ReportBudget(mirror, compact=compact)
    return budget.row_bytes(budget.row_cells(rec))


@test
def test_web_gate_strict_field_types(_t):
    """AC-2: строгая типизация по полям: bool, NaN, контейнеры и отрицательные числа.

    Значение, похожее на замер, но не являющееся измерением (логическое, NaN, список,
    отрицательное), не должно закрывать ни схему, ни этап, ни положительный контроль
    G-20: fail-closed проверяет сам факт замера, а не правдоподобие типа.
    """
    for value in (True, False, math.nan, math.inf, [1], {"x": 1}, "5", -1, -0.5, None):
        assert not G._measured(value), f"_measured пропустил {value!r}"
        ok, _ = G.gate_artifact_safe({"oracle": "g20", "wall_s": value})
        assert not ok, f"пропущено ложное значение замера: {value!r}"
    assert G._measured(1) and G._measured(1.5)
    assert G.gate_artifact_safe({"oracle": "g20", "wall_s": 1.0})[0]

    fixture = _fixture()
    stages = G._self_attestation(fixture, RUN)
    for value in (True, math.nan, math.inf, [1], "1.0", -1.0, None):
        bad = {**stages, "sync": {**stages["sync"], "wall_s": value}}
        summary = G.build_summary([_g20(), fixture], stages=bad, run_id=RUN, gate_wall_s=1.0)
        assert "stage-sync-missing" in summary["defects"], (value, summary["defects"])
        # Строгая типизация и у счётчиков: bool — не число страниц и не RC.
        for field in ("rc", "pages", "assets"):
            wrong = {**stages, "sync": {**stages["sync"], field: bool(stages["sync"][field])}}
            bad = G.build_summary([_g20(), fixture], stages=wrong, run_id=RUN, gate_wall_s=1.0)
            assert "stage-sync-missing" in bad["defects"], (field, value, bad["defects"])

    oracle = _g20()
    for case in oracle["cases"]:
        if case["control"] == "g20_clean" and case["format"] == "compact":
            case["form_next_bytes"] = True
    summary = G.build_summary([oracle, fixture], stages=stages, run_id=RUN, gate_wall_s=1.0)
    assert summary["complete"] is False and "g20-unmeasured" in summary["defects"], summary


@test
def test_web_gate_closed_name_and_reason_sets(_t):
    """AC-2: имя замера и причины отказа — из закрытых списков, а не любая строка."""
    assert G.gate_artifact_safe({"oracle": "g20", "name": "gate"})[0]
    assert G.gate_artifact_safe({"oracle": "g20", "name": "g20_clean/compact"})[0]
    for name in ("", "gate2", "models/current", "runner-1.2.3", "gate "):
        ok, _ = G.gate_artifact_safe({"oracle": "g20", "name": name})
        assert not ok, f"пропущено имя вне закрытого списка: {name!r}"

    assert G.gate_artifact_safe({"oracle": "g20", "reason": "report-too-large"})[0]
    for reason in ("invented-reason", "report-too-large extra", "мусор"):
        ok, _ = G.gate_artifact_safe({"oracle": "g20", "reason": reason})
        assert not ok, f"пропущена причина вне закрытого списка: {reason!r}"

    for defect in ("invented-defect", "stage-bogus-missing", "fixture-broken"):
        ok, _ = G.gate_artifact_safe({"oracle": "summary", "defects": [defect]})
        assert not ok, f"пропущена причина неполноты вне списка: {defect!r}"
    assert G.gate_artifact_safe({"oracle": "summary", "defects": ["stage-missing"]})[0]


@test
def test_web_gate_windows_peak_and_byte_units(_t):
    """AC-2: WinAPI peak и байтовые единицы обеих платформ на настоящих границах.

    `windows_peak` читает структуру PSAPI и бросает при отказе; `rss_from_maxrss`
    переводит кибибайты Linux и байты Darwin и не принимает ложные значения. Проверка
    не требует Windows: ctypes-вызов подменяется, контракт — на входе и выходе.
    """
    import ctypes

    captured = {}

    class _Counters(ctypes.Structure):
        _fields_ = [("cb", ctypes.c_uint32), ("faults", ctypes.c_uint32),
                    ("peak", ctypes.c_size_t), ("rest", ctypes.c_size_t * 7)]

    # На POSIX-сборке `WinDLL` в ctypes нет: ставим заглушку и снимаем после проверки.
    had_windll = hasattr(ctypes, "WinDLL")
    saved_windll = getattr(ctypes, "WinDLL", None)

    def _read_ok(handle, byref, size):
        captured.update(handle=handle, size=size)
        return 1

    class _OkDll:
        """Успешный PSAPI: пик заполнен вызывающей стороной, возврат nonzero."""
        def __init__(self, name, use_last_error=False):
            captured["dll"] = name
            self.GetProcessMemoryInfo = _read_ok

    ctypes.WinDLL = _OkDll
    try:
        assert G.windows_peak(-1) == 0
        assert captured["dll"] == "psapi" and captured["handle"] == -1
    finally:
        if had_windll:
            ctypes.WinDLL = saved_windll
        else:
            del ctypes.WinDLL

    # Отказ WinAPI — исключение, а не тихий ноль.
    def _read_fail(handle, byref, size):
        return 0

    class _FailDll:
        def __init__(self, name, use_last_error=False):
            self.GetProcessMemoryInfo = _read_fail

    ctypes.WinDLL = _FailDll
    try:
        raised = False
        try:
            G.windows_peak(-1)
        except (OSError, AttributeError):
            raised = True
        assert raised, "отказ WinAPI не приведён к исключению"
    finally:
        if had_windll:
            ctypes.WinDLL = saved_windll
        else:
            del ctypes.WinDLL

    # Байтовые единицы: Linux — кибибайты, Darwin — байты, ложные значения — None.
    with patch.object(G.platform, "system", lambda: "Linux"):
        assert G.rss_from_maxrss(2048) == 2_097_152
        assert G.rss_from_maxrss(0) == 0
    with patch.object(G.platform, "system", lambda: "Darwin"):
        assert G.rss_from_maxrss(4096) == 4096
    for bad in (-1, True, False, "1024", None, 1.5):
        assert G.rss_from_maxrss(bad) is None, f"rss_from_maxrss принял {bad!r}"


@test
def test_web_gate_rss_sources_fail_closed(_t):
    """AC-5: оба значения RSS проверяются до максимума; плохой источник — явная неполнота.

    Один испорченный источник не должен маскироваться хорошим вторым: ни старт, ни финиш
    замера не могут быть ложными числами, а отказ источника (нет `resource`, ошибка
    WinAPI) обязан давать `None` и неполную сводку, а не тихий ноль.
    """
    # Нормальный путь: пик — максимум обоих замеров.
    with patch.object(G, "rss_bytes", side_effect=[100, 300]):
        with G.Meter("gate") as meter:
            pass
    assert meter.rss == 300, meter.rss

    # Плохой финиш при хорошем старте и наоборот — неполнота, а не максимум.
    for start, finish in ((100, None), (None, 300), (100, -5), (-5, 300), (100, True)):
        with patch.object(G, "rss_bytes", side_effect=[start, finish]):
            with G.Meter("gate") as meter:
                pass
        assert meter.rss is None, (start, finish, meter.rss)

    if os.name != "nt":
        # Отказ источника POSIX (ru_maxrss отрицательный): явная неполнота, а не исключение.
        fake_resource = type("_R", (), {
            "RUSAGE_SELF": 0,
            "getrusage": staticmethod(lambda _which: type("_U", (), {"ru_maxrss": -7})()),
        })
        with patch.dict(sys.modules, {"resource": fake_resource}):
            assert G.rss_bytes() is None

    # Отказ источника Windows: OSError из WinAPI — тоже явная неполнота.
    with patch.object(G, "windows_peak", side_effect=OSError("psapi отказал")), \
            patch.object(G.os, "name", "nt"):
        assert G.rss_bytes() is None

    # Неполный замер виден в сводке: фикстура с испорченным RSS не закрывается.
    fixture = _fixture()
    stages = G._self_attestation(_fixture(), RUN)
    for bad_rss in (None, True):
        broken = {**fixture, "rss_peak_bytes": bad_rss}
        summary = G.build_summary([_g20(), broken], stages=stages, run_id=RUN, gate_wall_s=1.0)
        assert summary["complete"] is False and "fixture-unmeasured" in summary["defects"], \
            (bad_rss, summary["defects"])


@test
def test_web_gate_g20_exact_form_sizes_at_overflow(_t):
    """AC-3: точные размеры обеих форм на переполнении и отказ невалидной обёртки.

    Контроль переполнения обязан измерять ровно те байты, что пишет сериализация
    допуска: ни плюс-один, ни минус-один не должны менять исход. Обе формы и оба
    формата считаются независимо; ложные размеры (bool, NaN, контейнер, отрицательное)
    — не измерение, даже если «похожи на числа».
    """
    W = _web_export()
    rec = _overflow_record()

    # Точная граница строк: ровно порог — допуск, порог плюс одна строка — отказ.
    for compact in (False, True):
        mirror = W.SiteMirror(str(Path(tempfile.gettempdir()) / "нет-такого-зеркала"))
        mirror.compact = compact
        exact = W.ReportBudget(mirror, compact=compact, rows_max=1)
        assert exact.add(rec) == "", f"ровно порог строк отказал (compact={compact})"
        over = W.ReportBudget(mirror, compact=compact, rows_max=1)
        over.add(rec)
        assert over.add({"id": "e" * 64, "url": "https://example.com/p/01/other", "query": "-",
                         "trusted": False, "depth": 1, "parent": "-",
                         "rel": "p/01/other/index.md", "status": "new"}) == "report-too-large", \
            f"порог строк плюс одна не отказал (compact={compact})"

    # Точная граница байт: обе формы пустого образа измеряются той же сериализацией,
    # что и допуск; добавление строки переполнения повышает худшую форму ровно на её
    # размер, а порог на один байт меньше — отказ.
    for compact in (False, True):
        row = _record_row_bytes(W, rec, compact)
        cont0, nxt0 = _empty_forms(W, compact)
        mirror = W.SiteMirror(str(Path(tempfile.gettempdir()) / "нет-такого-зеркала"))
        mirror.compact = compact
        budget = W.ReportBudget(mirror, compact=compact)
        budget.add(rec)
        cont1, nxt1 = budget.forms()
        assert cont1 - cont0 == row, f"дельта Continuation != размер строки (compact={compact})"
        assert nxt1 - nxt0 == row, f"дельта Next != размер строки (compact={compact})"
        worst = max(cont1, nxt1)
        tight = W.ReportBudget(mirror, compact=compact, bytes_max=worst - 1)
        tight.add(rec)
        assert tight.check() == "report-too-large", \
            f"переполнение на один байт не отказало (compact={compact})"
        exact = W.ReportBudget(mirror, compact=compact, bytes_max=worst)
        exact.add(rec)
        assert exact.check() == "", f"точная граница байтов отказала (compact={compact})"

    # Точные размеры обеих форм положительной геометрии: измеренные, положительные,
    # в пределах порога и не выше верхней оценки RFC.
    cont, nxt = _g20_forms()
    assert cont > 0 and nxt > 0 and max(cont, nxt) <= W.REPORT_BYTES_MAX
    assert max(cont, nxt) <= G.G20_UPPER_ESTIMATE

    # Невалидная обёртка и вложенные версии: ложные размеры не проходят ни схему, ни допуск.
    for bad in (True, -1, "123", [1], {"b": 1}, math.nan):
        ok, _ = G.gate_artifact_safe({"oracle": "g20", "form_next_bytes": bad})
        assert not ok, f"пропущен ложный размер формы: {bad!r}"
    fixture = _fixture()
    stages = G._self_attestation(fixture, RUN)

    # NaN в положительном контроле: и схема отвергает сводку, и допуск называет замер
    # неизмеренным — два независимых признака неполноты, а не один.
    oracle = _g20()
    for case in oracle["cases"]:
        if case["control"] == "g20_clean" and case["format"] == "compact":
            case["form_next_bytes"] = float("nan")
    summary = G.build_summary([oracle, fixture], stages=stages, run_id=RUN, gate_wall_s=1.0)
    assert summary["complete"] is False and summary["rc"] == 2, summary
    assert "g20-unmeasured" in summary["defects"], summary["defects"]

    # Ложный размер в нефинальном кейсе тоже не проходит: сводка остаётся неполной.
    oracle = _g20()
    for case in oracle["cases"]:
        if case["control"] == "g20_clean" and case["format"] == "plain":
            case["form_next_bytes"] = float("nan")
    summary = G.build_summary([oracle, fixture], stages=stages, run_id=RUN, gate_wall_s=1.0)
    assert summary["complete"] is False and summary["rc"] == 2, summary
    assert summary["defects"], summary


@test
def test_web_gate_disk_admission_before_any_write(_t):
    """AC-7: диск проверяется до генерации и любой записи; неизвестное место — отказ.

    Неизвестное или отрицательное свободное место, ошибка измерения (включая ENOSPC),
    disk-low без старта записи и точная проходящая граница — на настоящих вызовах
    `free_bytes`, а не на симуляции замера.
    """
    import errno

    # Неизвестное/отрицательное/ложное свободное место: замер тома обязан отказать,
    # а не промолчать: free_bytes бросает на любом ложном значении тома.
    for value in (-1, None, True, "1024", math.nan):
        with patch.object(G.shutil, "disk_usage",
                          return_value=type("DU", (), {"free": value})()):
            raised = False
            try:
                G.free_bytes(Path(tempfile.gettempdir()))
            except ValueError:
                raised = True
            assert raised, f"свободное место {value!r} принято молча"

    # Ошибка измерения тома (включая ENOSPC) не проглатывается free_bytes.
    for error in (OSError(errno.ENOSPC, "no space left on device"), OSError("том отказал")):
        with patch.object(G.shutil, "disk_usage", side_effect=error):
            raised = False
            try:
                G.free_bytes(Path(tempfile.gettempdir()))
            except OSError:
                raised = True
            assert raised, "ошибка тома проглочена free_bytes"

    # Disk-low до генерации: том не подтвердил запас — отказ ДО любой записи, и ни один
    # файл фикстуры не создан. Оракул обязан быть честным: отказ виден как исключение,
    # а не как «тихий» неполный результат.
    written = []
    real_write = Path.write_bytes

    def _watch_write(path, data):
        written.append(path)
        return real_write(path, data)

    required = G.fixture_required_bytes("1k")
    with patch.object(G.shutil, "disk_usage",
                      side_effect=[type("DU", (), {"free": required - 1})()]), \
            patch.object(Path, "write_bytes", _watch_write):
        scratch = _t / "not-created"
        with contextlib.redirect_stderr(io.StringIO()) as stderr:
            rc = G.main(["--oracle", "fixture", "--scratch", str(scratch)])
        assert rc == 2 and f"disk-low: {required - 1} < {required}" in stderr.getvalue(), stderr.getvalue()
        assert not scratch.exists(), "disk-low создал каталог или отчёт до допуска"
    assert not written, f"disk-low не остановил запись: создано {len(written)} файлов"

    for failure in (None, -1, OSError("probe failed"), OSError(errno.ENOSPC, "disk full")):
        settings = ({"side_effect": failure} if isinstance(failure, OSError)
                    else {"return_value": type("DU", (), {"free": failure})()})
        with patch.object(G.shutil, "disk_usage", **settings), contextlib.redirect_stderr(io.StringIO()):
            assert G.main(["--oracle", "fixture", "--scratch", str(scratch)]) == 2, failure
        assert not scratch.exists(), failure

    # Точная проходящая граница: ровно подтверждённый запас — допуск проходит, и ни на
    # байт меньше — отказ (граница «ровно хватает / не хватает» проверяема).
    with patch.object(G.shutil, "disk_usage",
                      side_effect=[type("DU", (), {"free": required})(),
                                   type("DU", (), {"free": required - 1024})()]):
        with tempfile.TemporaryDirectory(prefix="aurora-gate-disk-") as directory:
            passed = G.oracle_fixture("1k", Path(directory))
            assert (Path(directory) / "fixture" / "p000" / "index.md").stat().st_size > 0
    assert passed["volume_free_before_bytes"] == required, passed
    assert G._fixture_defects(passed) == [], passed

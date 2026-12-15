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

import copy
from functools import cache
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
    summary = G.build_summary([_g20(), fixture], stages=stages, run_id=RUN, gate_wall_s=1.0)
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
    before = G.build_summary(results, stages=stages, run_id=RUN, gate_wall_s=1.0)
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
    import contextlib
    import io
    import json

    oracle_g20, oracle_fixture = _g20(), _fixture()
    attest = _t / "attest.json"
    attest.write_text(json.dumps({"stages": G._self_attestation(oracle_fixture, RUN)}), encoding="utf-8")

    class _WallMeter:
        """Метер с измеренным wall: подменённые оракулы мгновенны, а нулевой wall —
        отсутствие метрики, и сводка право не полна. Здесь проверяется развилка RC.
        """

        def __init__(self, name):
            self.name = name
            self.wall = 0.0

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            self.wall = 0.001
            return False

    def run(*argv) -> int:
        with patch.object(G, "oracle_g20", lambda: oracle_g20), \
                patch.object(G, "oracle_fixture", lambda profile, scratch: oracle_fixture), \
                patch.object(G, "Meter", _WallMeter), \
                contextlib.redirect_stdout(io.StringIO()), \
                contextlib.redirect_stderr(io.StringIO()):
            return G.main(list(argv))

    # Без заверений внешних этапов сводка не полна, даже когда приватность пройдена.
    assert run("--oracle", "all", "--profile", "1k", "--scratch", str(_t)) == 2, \
        "CLI вышел нулём без заверений внешних этапов"
    # С заверениями тот же прогон закрывается нулём: fail-closed не означает «всегда 2».
    assert run("--oracle", "all", "--profile", "1k", "--scratch", str(_t),
               "--attest", str(attest), "--run-id", RUN) == 0, \
        "CLI не закрылся нулём при полных замерах и заверениях"

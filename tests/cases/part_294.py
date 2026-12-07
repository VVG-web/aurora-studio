"""Проверки движка Aurora, часть 294: допуск по месту web-зеркала (RFC 0020 §4.3, AC-7).

Здесь порог тома `256 МиБ + Σ Dᵢ + Uᵥ`, отказ `disk-low` / RC2 до сети, стадии и записи,
отдельные причины при неподтверждённом томе или непроверяемом остатке, повторная сверка
физической привязки под владением и границы `--verify`. Сеть не нужна: транспорт
подменяется, но отказ обязан произойти раньше первого обращения к нему.
"""
from __future__ import annotations

import os
from pathlib import Path
from unittest.mock import patch

from harness import test

from cases.part_288 import _cfg, _page_links, _run, _w

MIB = 1024**2


class _RecordingRoutes(dict):
    """Маршруты транспорта, которые помнят, о чём их спрашивали.

    `_run` подменяет `W._get` своей заглушкой и читает `routes` по каждому URL, так что
    попадание ключа в `asked` — это фактическое обращение к сети. Отказ допуска обязан
    произойти раньше первого такого обращения.
    """

    def __init__(self, routes, asked: list):
        super().__init__(routes)
        self.asked = asked

    def __getitem__(self, key):
        self.asked.append(key)
        return super().__getitem__(key)


@test
def test_web_disk_admission_threshold_is_reserve_plus_copies(tmp: Path):
    """Порог тома: `256 МиБ + Σ Dᵢ + Uᵥ`; на одном томе вклады складываются, запас один раз."""
    W = _w()
    rows = W.disk_admission([tmp], reserve_mib=0,
                            copies=[(tmp, 1024 * MIB), (tmp, 1024 * MIB)],
                            extra=[(tmp, 128)])[0]
    assert rows["threshold"] == 2 * 1024 * MIB + 128 * MIB, rows
    assert rows["reserve"] == 128 * MIB, rows

    # Запас обычного прогона не зависит от геометрии и не складывается с чужим томом.
    plain = W.disk_admission([tmp])[0]
    assert plain["threshold"] == 256 * MIB, plain

    # Раздельные тома: свой вклад и свой запас у каждого.
    other = tmp / "other"
    other.mkdir()
    split = {os.path.normcase(os.path.abspath(r["path"])): r for r in
             W.disk_admission([tmp, other], reserve_mib=0,
                              copies=[(tmp, 1024 * MIB), (other, 512 * MIB)],
                              extra=[(tmp, 128), (other, 64)])}
    assert split[os.path.normcase(os.path.abspath(tmp))]["threshold"] == 1024 * MIB + 128 * MIB
    assert split[os.path.normcase(os.path.abspath(other))]["threshold"] == 512 * MIB + 64 * MIB


@test
def test_web_disk_admission_refuses_below_threshold_and_admits_at_it(tmp: Path):
    """`T−1` свободных байт → `disk-low`; ровно `T` → допуск (AC-7)."""
    W = _w()
    threshold = 256 * MIB
    with patch.object(W, "volume_available", return_value=threshold - 1):
        low = W.disk_admission([tmp])[0]
    assert low["result"] == "disk-low" and low["threshold"] == threshold, low
    with patch.object(W, "volume_available", return_value=threshold):
        ok = W.disk_admission([tmp])[0]
    assert ok["result"] == "ok", ok
    assert "disk-low" in W.disk_admission_report([low])
    assert W.disk_admission_report([ok]) == ""


@test
def test_web_disk_admission_unverified_volume_and_space(tmp: Path):
    """Неподтверждённый том и непроверяемый остаток — отдельные причины, допуска нет."""
    W = _w()

    def _unbound(_path):
        raise W._DiskVolumeUnverified()

    with patch.object(W, "volume_bind", _unbound):
        row = W.disk_admission([tmp])[0]
    assert row["result"] == "disk-volume-unverified", row
    assert "disk-volume-unverified" in W.disk_admission_report([row])

    with patch.object(W, "volume_available", return_value=None):
        row = W.disk_admission([tmp])[0]
    assert row["result"] == "disk-space-unverified", row

    # Копия без доказуемой конечной границы: не нулевая оценка, а отказ.
    with patch.object(W, "volume_available", return_value=100 * 1024**3):
        row = W.disk_admission([tmp], copies=[(tmp, None)])[0]
    assert row["result"] == "disk-space-unverified", row


@test
def test_web_disk_low_refuses_before_network_and_writes(tmp: Path):
    """`disk-low` / RC2 до сети, стадии и записи; комплект, отчёт и курсор неизменны."""
    W = _w()
    seed = "https://site.example/"
    cfg = _cfg(0, 0)
    routes = {seed: _page_links("/old.jpg"), seed + "old.jpg": b"old"}

    # Прогрев: штатный прогон создаёт комплект, чтобы сравнить снимок до/после отказа.
    rc, out, text = _run(tmp, cfg, routes)
    assert rc == 0, text
    project = tmp / "p"
    before = {p.relative_to(project): p.read_bytes() for p in project.rglob("*") if p.is_file()}

    # Отказ допуска обязан произойти раньше первого обращения к сети: запросы видны
    # по обращениям к маршрутам внутри того же шва, что использует `_run`.
    seen: list = []
    with patch.object(W, "volume_available", return_value=256 * MIB - 1):
        rc, out2, text = _run(tmp, cfg, _RecordingRoutes(routes, seen))
    assert rc == 2 and "disk-low" in text, text
    assert not seen, f"отказ допуска тронул сеть: {seen}"
    after = {p.relative_to(project): p.read_bytes() for p in project.rglob("*") if p.is_file()}
    assert before == after, "отказ допуска изменил комплект, отчёт или курсор"


@test
def test_web_disk_admission_allows_at_threshold(tmp: Path):
    """Ровно порог — допуск: прогон проходит и публикует комплект."""
    W = _w()
    seed = "https://site.example/"
    cfg = _cfg(0, 0)
    routes = {seed: _page_links(), }
    with patch.object(W, "volume_available", return_value=256 * MIB):
        rc, out, text = _run(tmp, cfg, routes)
    assert rc == 0 and "disk-low" not in text, text
    assert list(out.rglob("index.md")), text


@test
def test_web_disk_volume_bind_follows_missing_target_under_safe_parent(tmp: Path):
    """Отсутствующая цель под существующим родителем: привязка родителя, хвост назван."""
    W = _w()
    goal = tmp / "нет" / "глубже" / "Sources" / "Web"
    bind = W.volume_bind(goal)
    assert bind["path"] == str(tmp)
    assert bind["missing_tail"] == ["нет", "глубже", "Sources", "Web"]
    assert bind["bind"] == (os.lstat(tmp).st_dev, os.lstat(tmp).st_ino)
    # Ссылка на иной том как цель: привязки нет, а не «родитель сошёл за цель».
    link = tmp / "link"
    other = tmp / "other"
    other.mkdir()
    link.symlink_to(other)
    try:
        W.volume_bind(link)
    except W._DiskVolumeUnverified:
        pass
    else:
        raise AssertionError("symlink-цель получила допуск без подтверждения тома")


@test
def test_web_disk_admission_recheck_detects_changed_binding(tmp: Path):
    """Изменившаяся привязка после допуска: мутации нет, RC2, состояние не тронуто."""
    W = _w()
    rows = W.disk_admission([tmp])
    assert not W.disk_admission_recheck(rows)

    def shifted(path):
        info = W.volume_bind(path)
        return dict(info, bind=(info["bind"][0] + 7, info["bind"][1]))

    assert W.disk_admission_recheck(rows, bind=shifted) == "disk-volume-unverified"


@test
def test_web_disk_verify_admission_bounds_both_copies(tmp: Path):
    """`--verify`: temp обеих копий учитывается до `TemporaryDirectory`, отдельно от цели."""
    W = _w()
    opt = {"run": {"max_disk_mb": 1024}}
    assert W.verify_copy_bound(opt) == 1024 * MIB
    assert W.verify_copy_bound({"run": {"max_disk_mb": 0}}) is None
    assert W.verify_copy_bound({}) is None

    refused, rows = W.verify_disk_admission(opt, tmp)
    assert refused == "", refused
    temp_root = os.path.abspath(__import__("tempfile").gettempdir())
    by_path = {os.path.normcase(os.path.abspath(r["path"])): r for r in rows}
    temp_row = by_path[os.path.normcase(temp_root)]
    # Две копии по 1 ГиБ плюс Utemp 128 МиБ на temp-томе; цель — только запас.
    assert temp_row["threshold"] == 2 * 1024 * MIB + 128 * MIB + 256 * MIB, temp_row
    goal_row = by_path[os.path.normcase(os.path.abspath(tmp))]
    assert goal_row["threshold"] == 256 * MIB, goal_row

    # Нехватка на temp-томе — отказ и для `--verify`.
    with patch.object(W, "volume_available", return_value=256 * MIB):
        refused, _ = W.verify_disk_admission(opt, tmp)
    assert "disk-low" in refused, refused
    # Копия без доказуемой границы (run-квота диска снята) — допуска нет.
    refused, _ = W.verify_disk_admission({"run": {"max_disk_mb": 0}}, tmp)
    assert "disk-space-unverified" in refused, refused


@test
def test_web_test_parts_all_registered(_t):
    """Каждый `tests/cases/part_NN.py` стоит в списке `run_tests.py` (RFC 0020, слияние).

    Реестр импорта в `run_tests.py` — одна длинная строка, а проверки на то, что каждый
    файл каталога в нём назван, нигде не было. Слияние ветки, где каждая сторона добавила
    свой `part_NN`, молча теряет проверки той стороны, чей список оказался «основой»:
    файл лежит на месте, не импортируется и не краснеет. Проверка сравнивает файлы на
    диске со списком и падает на любом расхождении в обе стороны.
    """
    import re

    root = Path(__file__).resolve().parents[2]
    runner = root / "tests" / "run_tests.py"
    listed = []
    for line in runner.read_text(encoding="utf-8").splitlines():
        if line.startswith("for _part in ["):
            listed = re.findall(r"'(part_\w+)'", line)
    assert listed, "список импорта проверок не найден в run_tests.py"
    on_disk = sorted(p.stem for p in (root / "tests" / "cases").glob("part_*.py"))
    assert len(listed) == len(set(listed)), f"дубли в списке: {listed}"
    missing = sorted(set(on_disk) - set(listed))
    ghost = sorted(set(listed) - set(on_disk))
    assert not missing, f"файлы есть, в списке их нет (проверки не выполняются): {missing}"
    assert not ghost, f"в списке названо то, чего нет на диске: {ghost}"

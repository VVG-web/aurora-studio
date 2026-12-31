"""Проверки движка Aurora, часть 294: допуск по месту web-зеркала (RFC 0020 §4.3, AC-7).

Здесь порог тома `256 МиБ + Σ Dᵢ + Uᵥ`, отказ `disk-low` / RC2 до сети, стадии и записи,
отдельные причины при неподтверждённом томе или непроверяемом остатке, повторная сверка
физической привязки под владением и границы `--verify`. Сеть не нужна: транспорт
подменяется, но отказ обязан произойти раньше первого обращения к нему.
"""
from __future__ import annotations

import ctypes as C
import errno
import os
from pathlib import Path
from unittest.mock import patch

from harness import test

from cases.part_288 import _cfg, _diagnostic_dir_alias, _page_links, _run, _w

MIB = 1024**2


class _FakeKernel32:
    """ABI-двойник `kernel32` ровно для `GetDiskFreeSpaceExW`.

    Подменяется одна граница WinAPI, а вся цепочка `volume_available` →
    `volume_bind` → `disk_admission` исполняется настоящей кодом, поэтому ветка
    Windows проверяется и на macOS/Linux-хосте. Контракт вызова сохранён:
    три указателя, возвращаемый `int`, отказ — ноль.
    """

    def __init__(self, free=0, ok=True):
        self.free, self.ok = free, ok
        self.asked: list = []
        self.null_slots_checked = False

    def GetDiskFreeSpaceExW(self, path, caller_free, total_free, volume_free):
        self.asked.append(path)
        # Вызывающий спрашивает только свой остаток: два остальных слота — NULL.
        if total_free is not None or volume_free is not None:
            raise AssertionError("GetDiskFreeSpaceExW: ожидаются NULL для total/volume")
        self.null_slots_checked = True
        if not self.ok:
            return 0
        caller_free._obj.value = self.free
        return 1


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

    # Раздельные ТОМЫ (разные `st_dev`): свой вклад и свой запас у каждого.
    other = tmp / "other"
    other.mkdir()
    with _other_device(W, other):
        split = {os.path.normcase(os.path.abspath(r["path"])): r for r in
                 W.disk_admission([tmp, other], reserve_mib=0,
                                  copies=[(tmp, 1024 * MIB), (other, 512 * MIB)],
                                  extra=[(tmp, 128), (other, 64)])}
    assert len(split) == 2, split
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

    def _unbound(_path, *, measure):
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
    if os.name == "nt":
        win = W.WinFS()
        with win.directory(str(tmp)) as handle:
            assert bind["bind"] == win.identity(handle)
    else:
        assert bind["bind"] == (os.lstat(tmp).st_dev, os.lstat(tmp).st_ino)
    # Ссылка на иной том как цель: привязки нет, а не «родитель сошёл за цель».
    link = tmp / "link"
    other = tmp / "other"
    other.mkdir()
    _diagnostic_dir_alias(link, other)
    try:
        W.volume_bind(link)
    except W._DiskVolumeUnverified:
        pass
    else:
        raise AssertionError("symlink-цель получила допуск без подтверждения тома")
    assert W.disk_admission([link / "missing"])[0]["result"] == "disk-volume-unverified"


@test
def test_web_disk_rechecks_secondary_anchor_and_new_junction(tmp: Path):
    W = _w()
    secondary = tmp / "secondary"
    secondary.mkdir()
    rows = W.disk_admission([tmp, secondary, tmp / "new" / "leaf"], reserve_mib=0)
    assert len(rows) == 1 and rows[0]["result"] == "ok" and rows[0]["available"] > 0, rows
    secondary.rename(tmp / "old")
    secondary.mkdir()
    assert W.disk_admission_recheck(rows) == "disk-volume-unverified"
    rows = W.disk_admission([tmp, tmp / "new" / "leaf"])
    _diagnostic_dir_alias(tmp / "new", secondary)
    assert W.disk_admission_recheck(rows) == "disk-volume-unverified"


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
    from contextlib import chdir

    # На Windows checkout и TEMP часто на разных томах. Служебные папки
    # относятся к тестовому проекту, а не к checkout с исходниками.
    with chdir(tmp):
        _verify_copy_volumes(tmp)


def _verify_copy_volumes(tmp):
    W = _w()
    opt = {"run": {"max_disk_mb": 1024}}
    assert W.verify_copy_bound(opt) == 1024 * MIB
    assert W.verify_copy_bound({"run": {"max_disk_mb": 0}}) is None
    assert W.verify_copy_bound({}) is None

    refused, rows = W.verify_disk_admission(opt, tmp, temp_root=tmp)
    assert refused == "", refused
    # Здесь цель и temp намеренно на одном томе:
    # поэтому обе границы копии и запас считаются против одного измеренного остатка.
    assert len(rows) == 1, rows
    assert rows[0]["threshold"] == 2 * 1024 * MIB + 128 * MIB + 256 * MIB, rows[0]

    # Разные тома: temp несёт две границы и запас Uᵥ, цель — только базовый запас.
    # temp берётся отдельным каталогом внутри tmp: иначе он предок цели, и модель
    # «свой том у temp» перенесла бы на другой том и саму цель.
    temp_vol = tmp / "tempvol"
    temp_vol.mkdir()
    with _other_device(W, temp_vol):
        refused, rows = W.verify_disk_admission(opt, tmp, temp_root=temp_vol)
    assert refused == "", refused
    by_path = {os.path.normcase(os.path.abspath(r["path"])): r for r in rows}
    assert len(rows) == 2, rows
    temp_row = by_path[os.path.normcase(os.path.abspath(temp_vol))]
    # Свой том несёт две границы копии, свой запас Uᵥ и свой базовый запас 256 МиБ.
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


def _other_device(W, path):
    """Модель отдельного тома: у `path` и его потомков свой `st_dev`.

    Настоящее перемонтирование в проверке недоступно, а номер устройства — ровно та
    величина, по которой допуск группирует пути. Подменяется только она.
    """
    real = W.volume_bind
    prefix = os.path.normcase(path if os.path.isabs(path)
                              else os.path.join(os.getcwd(), path))

    def probe(target, *, measure=False):
        abs_target = target if os.path.isabs(target) else os.path.join(os.getcwd(), target)
        info = real(target, measure=measure)
        if os.path.normcase(abs_target).startswith(prefix):
            info = dict(info, dev=info["dev"] + 99, bind=(info["bind"][0] + 99, info["bind"][1]))
        return info

    return patch.object(W, "volume_bind", probe)


@test
def test_web_disk_admission_groups_by_device_not_path_string(tmp: Path):
    """Пути на одном томе — одна запись допуска: остаток нельзя засчитать несколько раз.

    Зеркало, кэш, state и temp почти всегда на одном томе. Группировка по строке пути
    давала бы каждому пути собственный допуск против одного и того же остатка и
    пропускала бы запись, когда вместе они место уже не влезают (ревью 0cf002fe B04).
    """
    W = _w()
    other = tmp / "other"
    other.mkdir()
    rows = W.disk_admission([tmp, other], reserve_mib=0,
                            copies=[(tmp, 1024 * MIB), (other, 512 * MIB)],
                            extra=[(tmp, 128), (other, 64)])
    assert len(rows) == 1, f"один том разбился по строкам пути: {rows}"
    assert rows[0]["copies"] == 1024 * MIB + 512 * MIB, rows[0]
    assert rows[0]["threshold"] == 1024 * MIB + 512 * MIB + 192 * MIB, rows[0]

    # Суммарный вклад двух путей одного тома против одного остатка: `T−1` → отказ.
    threshold = rows[0]["threshold"]
    with patch.object(W, "volume_available", return_value=threshold - 1):
        rows = W.disk_admission([tmp, other], reserve_mib=0,
                                copies=[(tmp, 1024 * MIB), (other, 512 * MIB)],
                                extra=[(tmp, 128), (other, 64)])
    assert len(rows) == 1 and rows[0]["result"] == "disk-low", rows


@test
def test_web_verify_admission_runs_before_temp_and_keeps_out(tmp: Path):
    """CLI `--verify`: допуск по месту до `TemporaryDirectory`, штатная цель — исходный `--out`.

    Порядок проверяется на входе `main()`, а не на helper: общий `verify` создавал temp
    раньше любого допуска, а копия получала свой `--out`, из-за чего штатная цель в
    допуск не попадала вовсе.
    """
    import importlib

    W = _w()
    core = importlib.import_module("sources_core")
    seed = "https://site.example/"
    # Проверяется порядок при достаточном месте. Две копии с лимитом по
    # умолчанию потребовали бы более 32 ГиБ даже для одной страницы.
    cfg = _cfg(0, 0, extra="  max_disk_mb: 64\n")
    routes = {seed: _page_links()}
    events: list = []
    admitted: list = []

    real_temp = core.tempfile.TemporaryDirectory

    def spy_temp(*args, **kwargs):
        events.append("TemporaryDirectory")
        return real_temp(*args, **kwargs)

    real_admit = W.verify_disk_admission

    def spy_admit(opt, out, temp_root=None):
        events.append("admission")
        admitted.append((out, temp_root))
        return real_admit(opt, out, temp_root)

    with patch.object(core.tempfile, "TemporaryDirectory", spy_temp), \
            patch.object(W, "verify_disk_admission", spy_admit):
        rc, out, text = _run(tmp, cfg, routes, argv=("--verify",))
    assert rc == 0, text
    assert events[0] == "admission", f"допуск не раньше temp: {events}"
    assert "TemporaryDirectory" in events, events
    # Цель допуска — исходный `--out`, а не каталог копии; temp назван заранее.
    assert os.path.normcase(os.path.abspath(admitted[0][0])) == \
        os.path.normcase(os.path.abspath(out)), admitted
    assert admitted[0][1] is not None and os.path.isdir(admitted[0][1]), admitted


@test
def test_web_verify_refuses_before_any_temp_directory(tmp: Path):
    """Отказ допуска `--verify`: temp не создаётся, сеть и комплект не тронуты."""
    import importlib

    W = _w()
    core = importlib.import_module("sources_core")
    seed = "https://site.example/"
    cfg = _cfg(0, 0)
    routes = {seed: _page_links()}
    temp_calls: list = []
    asked: list = []

    real_temp = core.tempfile.TemporaryDirectory

    def spy_temp(*args, **kwargs):
        temp_calls.append(args)
        return real_temp(*args, **kwargs)

    with patch.object(core.tempfile, "TemporaryDirectory", spy_temp), \
            patch.object(W, "verify_disk_admission", lambda opt, out, temp_root=None:
                         ("disk-low: свободно 1 Б, требуется не меньше 2 Б (запас 2 Б)", [])):
        rc, out, text = _run(tmp, cfg, _RecordingRoutes(routes, asked), argv=("--verify",))
    assert rc == 2 and "disk-low" in text, text
    assert not temp_calls, f"temp создан до отказа допуска: {temp_calls}"
    assert not asked, f"отказ допуска тронул сеть: {asked}"
    assert not list(out.rglob("*")), "отказ допуска что-то записал в цель"


@test
def test_web_volume_available_windows_uses_caller_free_bytes(tmp: Path):
    """Windows-фолбэк замера: `GetDiskFreeSpaceExW`, остаток вызывающего, отказ — не ноль.

    На нативной Windows `os.statvfs`/`os.fstatvfs` нет, поэтому без этой ветки любой
    прогон на Windows остался бы без измеренного остатка. Проверяется контракт ABI
    (спрашивается только свой остаток, два остальных слота — `NULL`) и то, что
    неудача замера даёт «невозможно измерить», а не нулевую оценку: ноль означал бы
    `disk-low` там, где место просто не удалось прочитать.
    """
    W = _w()
    target = os.path.abspath(tmp)

    ok = _FakeKernel32(free=512 * MIB)
    assert W._windows_free_bytes(target, kernel=ok) == 512 * MIB
    assert ok.asked == [target], ok.asked
    assert ok.null_slots_checked, "остаток вызывающего прочитан не из lpFreeBytesAvailable"

    failed = _FakeKernel32(ok=False)
    assert W._windows_free_bytes(target, kernel=failed) is None

    # Сбой самой границы (не «вернула 0», а исключение) не уходит наружу нулевой
    # оценкой: `volume_available` превращает его в «невозможно измерить».
    raised = OSError(errno.EINVAL, "GetDiskFreeSpaceExW")
    with patch.object(W.os, "name", "nt"), patch.object(
            W, "_windows_free_bytes",
            lambda anchor, kernel=None: (_ for _ in ()).throw(raised)):
        assert W.volume_available(target) is None


@test
def test_web_volume_available_dispatches_by_platform(tmp: Path):
    """Ветка замера выбирается по платформе: Windows — WinAPI, POSIX — удержанный fd.

    `volume_bind` держит якорь открытым и передаёт в `volume_available` fd (POSIX) либо
    путь якоря (Windows), поэтому ветка обязана выбирать именно источник замера:
    POSIX-путь не должен звать WinAPI, а Windows — `fstatvfs` (там его нет).
    """
    W = _w()
    target = os.path.abspath(tmp)
    nt_spy: list = []

    with patch.object(W.os, "name", "nt"), \
            patch.object(W, "_windows_free_bytes",
                         lambda anchor, kernel=None: nt_spy.append(anchor) or 777 * MIB):
        assert W.volume_available(target) == 777 * MIB
    assert nt_spy == [target], nt_spy

    calls: list = []

    def fake_windows(anchor, kernel=None):
        calls.append(anchor)
        return None

    with patch.object(W.os, "name", "nt"), patch.object(W, "_windows_free_bytes", fake_windows):
        assert W.volume_available(target) is None
    assert calls == [target], calls

    if os.name != "nt":
        # POSIX: меряется удержанный объект (fd), а не имя. Неверный fd — «не измерено».
        fd = os.open(str(tmp), os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
        try:
            usage = os.fstatvfs(fd)
            block = usage.f_frsize or usage.f_bsize
            assert W.volume_available(fd) == int(usage.f_bavail) * int(block)
        finally:
            os.close(fd)
        assert W.volume_available(-1) is None


@test
def test_web_volume_available_windows_failure_is_not_zero(tmp: Path):
    """Сбой WinAPI на Windows-ветке не превращается в нулевой остаток в допуске.

    `disk-space-unverified` и `disk-low` — разные исходы с разными последствиями: при
    неизвестном остатке допуска нет, но причина обязана называть непроверенность, а не
    нехватку. Здесь цепочка собирается из реальной `disk_admission` с подменённым
    только источником замера.
    """
    W = _w()

    with patch.object(W, "volume_available", return_value=None):
        row = W.disk_admission([tmp])[0]
    assert row["result"] == "disk-space-unverified", row
    assert "не подтверждены" in W.disk_admission_report([row])

    with patch.object(W, "volume_available", return_value=256 * MIB - 1):
        row = W.disk_admission([tmp])[0]
    assert row["result"] == "disk-low", row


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

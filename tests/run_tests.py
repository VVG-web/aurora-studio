#!/usr/bin/env python3
"""run_tests.py — регрессионные тесты движка Aurora на синтетическом проекте.

Зачем: скрипты движка пишут разом в сотни файлов живой базы. Дефект «два файла
переименовались в одно имя, карточка молча затёрта» был найден только ручной сверкой
счётчиков — такие вещи должен ловить прогон, а не человек.

  python3 tests/run_tests.py           # прогнать всё
  python3 tests/run_tests.py -v        # с выводом команд

Каждый тест строит проект с нуля во временной папке (структура — из structure_dirs.txt),
кладёт заранее сломанные карточки и проверяет поведение скриптов. Живые проекты не
используются. Пропуски считаются отдельно. Выход: 0 без падений, 1 при падениях
или несовпадении фильтра.
"""
from __future__ import annotations

from pathlib import Path
import os
import subprocess
import sys
import traceback
from unittest import SkipTest

for _s in (sys.stdin, sys.stdout, sys.stderr):
    # Windows: консоль и труба в cp1251/cp866 падают на эмодзи и «—» (UnicodeEncodeError)
    # и портят протокол MCP; движок говорит по-русски и пишет UTF-8 везде.
    try:
        _s.reconfigure(encoding="utf-8", errors="replace")
    except (AttributeError, ValueError, OSError):
        pass

import harness  # noqa: F401 — каркас; заодно кладёт tests/ в sys.path
from harness import (  # noqa: F401
    INVARIANTS,
    KIT,
    NO_INVARIANTS,
    ONLY,
    RESULTS,
    SHARD,
    SMOKE,
    forget_engine_state,
    select_tests,
    test,
    why,
)

# Проверки лежат в tests/cases/part_NN.py; импорт регистрирует их в harness.REGISTRY по порядку.
import importlib  # noqa: E402

for _part in ['part_01', 'part_02', 'part_03', 'part_04', 'part_05', 'part_06', 'part_07', 'part_08', 'part_09', 'part_10', 'part_11', 'part_12', 'part_13', 'part_14', 'part_15', 'part_16', 'part_17', 'part_18', 'part_19', 'part_20', 'part_21', 'part_22', 'part_23', 'part_24', 'part_25', 'part_26', 'part_27', 'part_28', 'part_29', 'part_30', 'part_31', 'part_32', 'part_33', 'part_34', 'part_35', 'part_36', 'part_37', 'part_38', 'part_39', 'part_40', 'part_41', 'part_42', 'part_43', 'part_44', 'part_45', 'part_46', 'part_47', 'part_48', 'part_49', 'part_50', 'part_51', 'part_60', 'part_61', 'part_62', 'part_63', 'part_64', 'part_65', 'part_66', 'part_67', 'part_70', 'part_71', 'part_72', 'part_80', 'part_81', 'part_82', 'part_83', 'part_84', 'part_85', 'part_90', 'part_91', 'part_92', 'part_93', 'part_94', 'part_95', 'part_96', 'part_97', 'part_98', 'part_99', 'part_100', 'part_101', 'part_102', 'part_103', 'part_104', 'part_105', 'part_106', 'part_107', 'part_108', 'part_109', 'part_110', 'part_111', 'part_112', 'part_113', 'part_114', 'part_115', 'part_116', 'part_117', 'part_120', 'part_121', 'part_122', 'part_130', 'part_141', 'part_143', 'part_144', 'part_145', 'part_146', 'part_147', 'part_148', 'part_149', 'part_150', 'part_151', 'part_152', 'part_153', 'part_154', 'part_155', 'part_156', 'part_158', 'part_159', 'part_160', 'part_161', 'part_163', 'part_164', 'part_165', 'part_166', 'part_168', 'part_169', 'part_170', 'part_171', 'part_172', 'part_173', 'part_174', 'part_175', 'part_176', 'part_177', 'part_178', 'part_179', 'part_180', 'part_181', 'part_182', 'part_183', 'part_184', 'part_185', 'part_186', 'part_187', 'part_188', 'part_189', 'part_190', 'part_191', 'part_192', 'part_193', 'part_194', 'part_195', 'part_196', 'part_197', 'part_198', 'part_199', 'part_200', 'part_201', 'part_202', 'part_203', 'part_204', 'part_205', 'part_206', 'part_207', 'part_208', 'part_209', 'part_210', 'part_211', 'part_212', 'part_213', 'part_214', 'part_215', 'part_216', 'part_217', 'part_218', 'part_219', 'part_220', 'part_221', 'part_222', 'part_223', 'part_224', 'part_225', 'part_226', 'part_227', 'part_228', 'part_229', 'part_230', 'part_231', 'part_232', 'part_233', 'part_234', 'part_236', 'part_237', 'part_238', 'part_239', 'part_240', 'part_241', 'part_242', 'part_243', 'part_244', 'part_245', 'part_246', 'part_247', 'part_248', 'part_249', 'part_250', 'part_251', 'part_252', 'part_253', 'part_254', 'part_255', 'part_256', 'part_257', 'part_259', 'part_260', 'part_261', 'part_262', 'part_263', 'part_264', 'part_265', 'part_266', 'part_267', 'part_270', 'part_271', 'part_272', 'part_273', 'part_274', 'part_275', 'part_276', 'part_277', 'part_278', 'part_279', 'part_280', 'part_281', 'part_282', 'part_283', 'part_284', 'part_285', 'part_286', 'part_287', 'part_288', 'part_289', 'part_294', 'part_295', 'part_296', 'part_290', 'part_291', 'part_292', 'part_293']:
    importlib.import_module("cases." + _part)

# ------------------------------------------------------------------- smoke-мета-тесты
# Не являются инвариантами (имена *_smoke_* исключены из рекурсии subprocess).
@test
def test_smoke_invariants_always_run_with_filter(_t):
    """Пустой фильтр: rc 1 + warning «не подошёл», но инварианты всё равно прогнаны (урок T5)."""
    cp = subprocess.run([sys.executable, __file__, "--only=zzz_no_match_zzz"],
                      capture_output=True, text=True, encoding="utf-8", errors="replace",
                      env={**os.environ, "AURORA_TESTS_ISOLATED": "1", "AURORA_CI_NATIVE": "0"})
    out = cp.stdout + cp.stderr
    assert cp.returncode == 1, out
    assert "не подошёл" in out, out
    for name in INVARIANTS:
        assert name in out, (name, out)


@test
def test_smoke_runs_only_invariants(_t):
    """--smoke гоняет только инварианты, без тяжёлых интеграционных проверок."""
    cp = subprocess.run([sys.executable, __file__, "--smoke"],
                      capture_output=True, text=True, encoding="utf-8", errors="replace",
                      env={**os.environ, "AURORA_TESTS_ISOLATED": "1", "AURORA_CI_NATIVE": "0"})
    out = cp.stdout + cp.stderr
    assert cp.returncode == 0, out
    for name in INVARIANTS:
        assert name in out, (name, out)
    assert "aliases serial fallback without parallelism" not in out, out


# ---------------------------------+ import-драйвер: исполняет отобранные проверки
# (декоратор лишь регистрирует; исполнение здесь — чтобы --only/--smoke/--no-invariants
# решали состав до прогона).
selected = select_tests(only=ONLY, smoke=SMOKE, no_invariants=NO_INVARIANTS, shard=SHARD)
required_native = {
    "the console tree nests cron route and command",
    "w1 reference pandoc sees heading1 and firm chain",
    "lifecycle update from past releases n to n plus k",
    "lifecycle update from project copy of a past release adds gitignore rules",
} if os.environ.get("AURORA_CI_NATIVE") == "1" else ()
expected_native = set()
if required_native:
    if not SHARD or SHARD[1] != 3 or SMOKE or ONLY or NO_INVARIANTS or not selected:
        sys.exit("native CI requires a nonempty, unfiltered shard from the three-part suite")
    full = [name for name, _fn in harness.REGISTRY if name not in INVARIANTS]
    if missing := set(required_native).difference(full):
        sys.exit("required native scenarios were not registered: " + ", ".join(sorted(missing)))
    expected_native = {name for i, name in enumerate(full) if i % SHARD[1] == SHARD[0] - 1
                       and name in required_native}
# Прогон строит проекты и git-заготовки во временном каталоге. На почти полном диске он
# падает посреди работы и оставляет мусор: лучше отказаться до первой записи и назвать
# порог числом (5 ГБ).
harness.require_free_space()
FILTER_MISSED = bool(ONLY) and not SMOKE and not any(not is_inv for _n, _f, is_inv in selected)
# Рабочая папка проверок снимается тихо: на Windows её держит открытым любой дочерний процесс,
# не успевший выйти, и `rmtree` падал на самой последней строке — после всех проверок, но
# до итога: красный прогон приходил без списка того, что именно красное.
# Создаёт её каркас и помнит, что она своя: `cleanup_temp_dirs` удаляет только такие папки.
td = harness.temp_dir(prefix="aurora-tests-")
# TMPDIR бывает под настоящим `~` (папка scratch ассистента): границы проекта ищут вверх
# по цепочке маркеров и принимали бы владельческую папку за корень. Рабочая папка кейсов
# должна быть самостоятельной границей: если TMPDIR внутри home — работа на /tmp.
_real_home = os.path.expanduser("~")
if str(td).startswith(_real_home + os.sep) and os.path.isdir("/tmp"):
    harness.remove_temp_dir(td)
    td = harness.temp_dir(prefix="aurora-tests-", parent="/tmp")
skipped = 0
try:
    for _i, (_n, _fn, _is_inv) in enumerate(selected):
        run_td = Path(td) / f"case-{_i}"
        run_td.mkdir(parents=True)
        # Рабочая папка — свойство процесса, а не проверки: движок в потоках делает
        # `os.chdir(проект)` и возвращается туда, где стоял, — а «где стоял» к тому часу уже
        # чужая папка соседнего потока. Проверка «распределяем разбор по слотам» так оставляла
        # процесс в своём временном проекте, и следующая сборка реестра команд панели
        # (она ищет `engine_manifest.txt` относительно рабочей папки) не видела команд `dev:`.
        # Падала при этом не виновница, а третья проверка спустя сотню. Возвращаем после каждой.
        _cwd = os.getcwd()
        # Карантины и паузы кольца живут в словарях движка, а не в вызове: без сброса проверка
        # зависит от соседа и от порядка, а порядок в долях прогона на Windows свой (1.231.9).
        forget_engine_state()
        try:
            _fn(run_td)
            RESULTS.append((_n, None))
            print(f"  ✅ {_n}")
        except SkipTest as e:
            if _n in required_native:
                RESULTS.append((_n, "required native scenario was skipped"))
                print(f"  ❌ {_n}: обязательный нативный сценарий пропущен")
            else:
                skipped += 1
                print(f"  ⏭️ {_n}: пропущено ({e})")
        except AssertionError as e:
            RESULTS.append((_n, why(e)))
            print(f"  ❌ {_n}\n     {why(e).splitlines()[0]}")
        except Exception as e:  # noqa: BLE001
            # Не только тип и текст: на чужой системе по одной строке `ValueError: …` не найти,
            # откуда она пришла. Три последних кадра стека — достаточно, чтобы не гадать.
            frames = " ← ".join(f"{os.path.basename(f.filename)}:{f.lineno}"
                               for f in reversed(traceback.extract_tb(e.__traceback__)[-4:]))
            RESULTS.append((_n, f"{type(e).__name__}: {e}  [{frames}]"))
            print(f"  ❌ {_n} — {type(e).__name__}: {e}  [{frames}]")
        finally:
            os.chdir(_cwd)
            harness.run_cleanups()
finally:
    # Только созданное прогоном: домашняя папка, git-конфиг и рабочая папка кейсов.
    # Чужие каталоги в этот список не попадают.
    harness.cleanup_temp_dirs()


def main() -> int:
    print(f"Aurora engine tests — kit {(KIT / 'VERSION').read_text(encoding='utf-8').strip()}"
          + (f" · только «{ONLY}»" if ONLY else "") + "\n")
    if ONLY and not selected:
        print(f"Ни одна проверка не подошла под «{ONLY}».")
    if FILTER_MISSED:
        print(f"⚠️ фильтр «{ONLY}» не подошёл ни одной проверке — инварианты прогнаны; проверьте опечатку в фильтре")
        return 1
    passed_native = {name for name, error in RESULTS if error is None and name in expected_native}
    if missing := expected_native - passed_native:
        print("Required native scenarios not passed: " + ", ".join(sorted(missing)))
        return 1
    failed = [(n, e) for n, e in RESULTS if e]
    print(f"\nПройдено: {len(RESULTS) - len(failed)}/{len(selected)}")
    if skipped:
        print(f"Пропущено: {skipped}")
    if failed:
        print("\nПадения:")
        for n, e in failed:
            print(f"\n— {n}:\n{e}")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())

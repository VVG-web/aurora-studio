#!/usr/bin/env python3
"""kit_commands.py — справочник команд Авроры: что есть, чем исполняется, с какой версии.

Команд стало больше сорока, и держать их в голове невозможно. Справочник собирается
механически из двух источников: реестр `commands.txt` (что за команда, кто исполняет,
с какой версии) и сами скрипты — модификаторы берутся живьём из `--help`, поэтому
список флагов не может разойтись с кодом.

  python3 .aurora/scripts/kit_commands.py                  # весь справочник
  python3 .aurora/scripts/kit_commands.py kb                # один неймспейс
  python3 .aurora/scripts/kit_commands.py --search зеркал   # поиск по описанию
  python3 .aurora/scripts/kit_commands.py --md docs/commands.md
  python3 .aurora/scripts/kit_commands.py --check           # реестр против движка

Панель: `kit:list`
В отчётах и рекомендациях называйте эту команду так, как она называется в панели
и в реестре, — а не путём к скрипту: человек нажимает кнопку, а не набирает python3.
"""
from __future__ import annotations
import aurora_common  # noqa: F401 — защита версии Python: на старом — понятный текст, а не traceback

import argparse
import json
import os
import re
import subprocess
import sys
for _s in (sys.stdin, sys.stdout, sys.stderr):
    # Windows: консоль и труба в cp1251/cp866 падают на эмодзи и «—» (UnicodeEncodeError)
    # и портят протокол MCP; движок говорит по-русски и пишет UTF-8 везде.
    try:
        _s.reconfigure(encoding="utf-8", errors="replace")
    except (AttributeError, ValueError, OSError):
        pass

HERE = os.path.dirname(os.path.abspath(__file__))
# в проекте реестр лежит рядом со схемой папок, в kit'е — в корне
REGISTRY = next((p for p in (os.path.join(HERE, "..", "commands.txt"),
                             os.path.join(HERE, "..", "..", "commands.txt"))
                 if os.path.isfile(p)), os.path.join(HERE, "..", "commands.txt"))
NS_TITLE = {
    "kit": "kit: — движок и проект",
    "sync": "sync: — зеркала внешних систем",
    "kb": "kb: — извлечение и жизнь знания",
    "ctx": "ctx: — использование знаний",
    "make": "make: — производство артефактов",
    "ship": "ship: — наружу",
    "ops": "ops: — управление и отчётность",
    "agent": "agent: — встроенный агент",
    "git": "git: — Git проекта: сервер, обновление, отправка",
    "bot": "bot: — боты проекта: промпт, MCP, навыки, расписание",
    "net": "net: — доступность соединений: профили VPN, probe, режим работы кита",
    "code": "code: — код проекта: репозитории, синхронизация, языки и размер",
    # Разработка самого движка. В проекте на основе Авроры этих команд нет: их исполнитель
    # не входит в engine_manifest.txt, и показывать их аналитику значит врать про состав.
    "dev": "dev: — разработка движка (только в ките)",
}


def in_kit() -> bool:
    """Мы в самом ките, а не в проекте: dev-команды показываются только здесь."""
    return os.path.isfile("engine_manifest.txt") and not os.path.isfile("aurora.config.yaml")


def read_registry(with_dev: "bool | None" = None) -> list:
    """Строки реестра. Команды `dev:` — только в самом ките: для команды в консоли это решает текущая папка
    (`in_kit`), а панель передаёт `with_dev=True` и решает сама, по папке кита (`kit_is_source`): иначе число команд
    в панели зависело от того, из какой папки её подняли (118 или 111)."""
    dev = in_kit() if with_dev is None else with_dev
    rows = []
    if not os.path.isfile(REGISTRY):
        return rows
    for line in open(REGISTRY, encoding="utf-8"):
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        parts = [p.strip() for p in line.split("|")]
        if len(parts) != 7:
            print(f"kit:list: строка реестра не по формату: {line[:60]}…", file=sys.stderr)
            continue
        ns, cmd, alias, kind, impl, since, what = parts
        if ns == "dev" and not dev:
            continue        # в проекте разрабатывать движок нечем — и незачем показывать
        rows.append({"ns": ns, "cmd": cmd, "alias": "" if alias == "—" else alias,
                     "kind": kind, "impl": impl, "since": since, "what": what})
    return rows


_HELP: dict = {}
_ARGS: dict = {}
# Справка — best-effort: запускать ее через `python_executable()` слишком дорого, он
# проверяет runtime фактическим запуском и на macOS может ждать pydantic-пробу.
# Панель и тесты уже работают на нужном интерпретаторе, поэтому берем текущий процесс.
_PYTHON = ""


def help_text(impl: str) -> str:
    """`--help` скрипта — один раз за прогон.

    Из этого текста берутся и список флагов, и пояснения, и метапеременные, и то, какие
    флаги обязательны. Раньше каждый разбор запускал свой процесс: на полусотне команд
    это четыре сотни запусков Python и двадцать секунд ожидания при открытии панели.
    """
    script = impl.split()[0]
    if script in _HELP:
        return _HELP[script]
    path = os.path.join(HERE, script)
    out = ""
    global _PYTHON
    if script.endswith(".py") and os.path.isfile(path):
        try:
            if not _PYTHON:
                _PYTHON = os.environ.get("AURORA_PYTHON") or sys.executable
            out = subprocess.run([_PYTHON, path, "--help"], capture_output=True,
                                 text=True, encoding="utf-8", errors="replace", timeout=5,
                                 stdin=subprocess.DEVNULL).stdout
        except Exception:  # noqa: BLE001
            out = ""
    _HELP[script] = out
    return out


def argv_flags(path: str, impl: str) -> str:
    """Флаги скриптов без argparse: они проверяют `"--x" in sys.argv` — оттуда и берём."""
    try:
        src = open(path, encoding="utf-8").read()
    except Exception:
        return ""
    fixed = impl.split()[1:]
    seen = []
    for m in re.finditer(r'[\'"](--[a-z][a-z0-9-]*)[\'"]\s*(?:in|not in)\s+sys\.argv', src):
        if m.group(1) not in seen and m.group(1) not in fixed:
            seen.append(m.group(1))
    return " ".join(seen)


def argv_flag_help(path: str) -> dict:
    """Описания флагов у скриптов без argparse — из комментария в той же строке.

    Соглашение: `summary = "--summary" in sys.argv   # только итоговая строка`.
    Пояснение живёт рядом с кодом, как и у argparse, и так же не может с ним разойтись.
    """
    try:
        src = open(path, encoding="utf-8").read()
    except Exception:
        return {}
    out = {}
    for line in src.splitlines():
        m = re.search(r'[\'"](--[a-z][a-z0-9-]*)[\'"]\s*(?:in|not in)\s+sys\.argv', line)
        if not m:
            continue
        c = line.split("#", 1)
        out[m.group(1)] = c[1].strip() if len(c) > 1 else ""
    return out


def flags_of(impl: str) -> str:
    """Модификаторы — из живого `--help`, а не из описания: описание устаревает первым."""
    script = impl.split()[0]
    if not script.endswith(".py"):
        return ""
    path = os.path.join(HERE, script)
    if not os.path.isfile(path):
        return ""
    out = help_text(impl)
    if "usage:" not in out:
        return argv_flags(path, impl)   # скрипт без argparse — читаем флаги из кода
    body = re.split(r"^(?:options|optional arguments):", out, flags=re.M)
    opts = body[1] if len(body) > 1 else ""
    seen, flags = set(), []
    for line in opts.splitlines():
        # объявление флага — это строка вида «  -h, --help   описание»; всё, что похоже
        # на флаг внутри описания (например «pandoc --reference-doc»), флагом не является
        m = re.match(r"\s{1,4}(-[^\s].*?)(?:\s{2,}|$)", line)
        if not m:
            continue
        for f in re.findall(r"(?<![\w-])(--[a-z][a-z0-9-]*)", m.group(1)):
            if f == "--help" or f in seen:
                continue
            seen.add(f)
            flags.append(f)
    fixed = impl.split()[1:]
    return " ".join(f for f in flags if f not in fixed)


def flags_with_value(impl: str) -> list:
    """Флаги, которым argparse требует значение: `--months N`, а не просто `--months`.

    Панель это уже учитывает (рисует поле ввода), а маршрут «Быстрого старта» — нет:
    голый `--source-older-than` в сценарии останавливал весь маршрут на пятом шаге
    сообщением argparse. Различаем по метавару в `--help`: у флага-переключателя после
    имени пусто, у флага со значением стоит `MONTHS`, `PATH`, `{docx,pdf}`.
    """
    out = help_text(impl)
    body = re.split(r"^(?:options|optional arguments):", out, flags=re.M)
    need = []
    for line in (body[1] if len(body) > 1 else "").splitlines():
        m = re.match(r"\s{1,4}(-[^\s].*?)(?:\s{2,}|$)", line)
        if not m:
            continue
        chunk = m.group(1)
        for flag in re.findall(r"(?<![\w-])(--[a-z][a-z0-9-]*)(\s+[^\s,]+)?", chunk):
            name, tail = flag
            if name != "--help" and tail.strip():
                need.append(name)
    return sorted(set(need))


def flag_help(impl: str) -> dict:
    """Флаг → его пояснение из `--help`.

    Список флагов без объяснений бесполезен: `--apply` и `--allow-dirty` выглядят
    одинаково безобидно, пока не прочитаешь, что делает второй. Пояснение пишется
    один раз — в самом скрипте, рядом с кодом, — и отсюда попадает и в справочник,
    и в панель.
    """
    script = impl.split()[0]
    path = os.path.join(HERE, script)
    if not script.endswith(".py") or not os.path.isfile(path):
        return {}
    out = help_text(impl)
    if "usage:" not in out:
        return argv_flag_help(path)
    body = re.split(r"^(?:options|optional arguments):", out, flags=re.M)
    if len(body) < 2:
        return {}
    help_map, current = {}, None
    for line in body[1].splitlines():
        if re.match(r"\s{1,4}-", line):
            # строка объявления: «  --roots [ROOTS ...]   описание». Метапеременная бывает
            # какой угодно ({docx,pdf}, [ROOTS ...], KEEP DROP), поэтому режем не по её
            # форме, а по разрыву в два пробела — так argparse отделяет описание.
            parts = re.split(r"\s{2,}", line.strip(), maxsplit=1)
            flags = re.findall(r"(?<![\w-])(--[a-z][a-z0-9-]*)", parts[0])
            current = flags[0] if flags else None
            if current:
                help_map[current] = parts[1].strip() if len(parts) > 1 else ""
            continue
        if current and line.startswith(" " * 8) and line.strip():     # перенос описания
            help_map[current] = (help_map[current] + " " + line.strip()).strip()
    help_map.pop("--help", None)
    return help_map


def required_flags(impl: str) -> list:
    """Флаги, без которых команда не запускается: в `usage:` они стоят без скобок.

    Панель показывает модификаторы выключенными — «по умолчанию команда работает в базовом
    режиме». Обязательный флаг в этот рассказ не укладывается: человек жмёт «Запустить» и
    получает `error: the following arguments are required`. Пусть панель знает заранее.
    """
    script = impl.split()[0]
    path = os.path.join(HERE, script)
    if not script.endswith(".py") or not os.path.isfile(path):
        return []
    m = re.search(r"usage:[\s\S]*?\n\n", help_text(impl))
    if not m:
        return []
    usage = re.sub(r"\[[^\]]*\]", "", " ".join(m.group(0).split()))
    return sorted(set(re.findall(r"(?<![\w-])(--[a-z][a-z0-9-]*)", usage)))


def flag_args(impl: str) -> dict:
    """Флаг → метапеременная, если он требует значения (`--jql JQL`), иначе пустая строка.

    Без этого панель отправляла `--jql` голой галочкой, и argparse отвечал
    «expected one argument». Берём то же место, что и пояснения, — левую колонку
    объявления в `--help`: там argparse сам печатает метапеременную.
    """
    script = impl.split()[0]
    path = os.path.join(HERE, script)
    if not script.endswith(".py") or not os.path.isfile(path):
        return {}
    out = help_text(impl)
    if "usage:" not in out:
        # скрипт без argparse проверяет `"--x" in sys.argv` — такие флаги всегда без значения
        return {f: "" for f in argv_flags(path, impl).split()}
    body = re.split(r"^(?:options|optional arguments):", out, flags=re.M)
    if len(body) < 2:
        return {}
    args = {}
    for line in body[1].splitlines():
        if not re.match(r"\s{1,4}-", line):
            continue
        decl = re.split(r"\s{2,}", line.strip(), maxsplit=1)[0]
        flags = re.findall(r"(?<![\w-])(--[a-z][a-z0-9-]*)", decl)
        if not flags or flags[0] == "--help":
            continue
        # «--out OUT», «--roots [ROOTS ...]», «--to {2,3}»: метапеременная — это всё,
        # что осталось в объявлении после самих флагов и запятых
        rest = re.sub(r"(?<![\w-])-{1,2}[a-z][a-z0-9-]*", " ", decl).replace(",", " ")
        args[flags[0]] = " ".join(rest.split())
    return args


def strip_option_groups(usage: str) -> str:
    """Убрать из usage группы опций (`[-h]`, `[--md [MD]]`), оставив позиционные.

    Скобки вложены (`[--md [MD]]`), поэтому регуляркой не обойтись: считаем баланс.
    """
    out, i = [], 0
    while i < len(usage):
        ch = usage[i]
        if ch == "[" and i + 1 < len(usage) and usage[i + 1] == "-":
            depth = 0
            while i < len(usage):
                if usage[i] == "[":
                    depth += 1
                elif usage[i] == "]":
                    depth -= 1
                    if depth == 0:
                        i += 1
                        break
                i += 1
            out.append(" ")
            continue
        out.append(ch)
        i += 1
    return "".join(out)


def args_of(impl: str) -> str:
    """Позиционные аргументы из строки usage — что команда просит обязательно."""
    if impl in _ARGS:
        return _ARGS[impl]
    script = impl.split()[0]
    path = os.path.join(HERE, script)
    if not script.endswith(".py") or not os.path.isfile(path):
        _ARGS[impl] = ""
        return ""
    try:
        out = subprocess.run([_PYTHON or os.environ.get("AURORA_PYTHON") or sys.executable, path, "--help"],
                             capture_output=True, text=True, encoding="utf-8", errors="replace",
                             timeout=5, stdin=subprocess.DEVNULL).stdout
    except Exception:
        _ARGS[impl] = ""
        return ""
    if "usage:" not in out:      # скрипт без argparse — позиционных аргументов не знаем
        _ARGS[impl] = ""
        return ""
    usage = re.split(r"\n(?:\S|$)", out.split("usage:", 1)[-1])[0]
    parts = strip_option_groups(usage).split()[1:]     # первое слово — имя скрипта
    _ARGS[impl] = " ".join(p for p in parts if not p.startswith("-"))
    return _ARGS[impl]


def where(row: dict) -> str:
    impl = row["impl"]
    if impl.endswith(".md"):
        return f"skills/aurora-vault/references/{impl}"
    return f".aurora/scripts/{impl}"


def render_text(rows: list) -> str:
    L = []
    for ns in [n for n in NS_TITLE if any(r["ns"] == n for r in rows)]:
        L.append(f"\n{NS_TITLE[ns]}\n" + "─" * len(NS_TITLE[ns]))
        for r in [x for x in rows if x["ns"] == ns]:
            head = r["cmd"] + (f"  ({r['alias']})" if r["alias"] else "")
            L.append(f"\n  {head}")
            L.append(f"      {r['what']}")
            call = where(r) + (" " + args_of(r["impl"]) if args_of(r["impl"]) else "")
            L.append(f"      {r['kind']} · с версии {r['since']} · {call}")
            help_map = flag_help(r["impl"])
            for f in flags_of(r["impl"]).split():
                L.append(f"      {f:<18} {help_map.get(f, '')}".rstrip())
    return "\n".join(L)


def render_md(rows: list, version: str) -> str:
    L = ["# Команды Aurora Studio", "",
         f"Справочник собран автоматически (`kit:list`) для версии движка **{version}**.",
         "Модификаторы взяты из `--help` самих скриптов, поэтому не расходятся с кодом;",
         "остальное — из реестра `commands.txt`. Править руками этот файл бессмысленно:",
         "он перезаписывается командой `python3 .aurora/scripts/kit_commands.py --md`.", "",
         "Короткие имена в скобках — исторические алиасы, работают всегда.",
         "«Исполнитель» показывает, где проходит граница: **скрипт** — детерминированная",
         "механика, её результат воспроизводим; **модель** — работа со смыслом;",
         "**скрипт+модель** — скрипт считает и готовит, решение принимает человек.", ""]
    # Раздел про время статический: он описывает общий формат вывода `agent:*` и
    # `net:report`, а не отдельную команду реестра (S6-LEGACY-001).
    L += ["## Время в выводе команд", "",
          "Работу и ожидание печатают:", "",
          "- задачи `agent:*`: итог прогона строкой `Работа и ожидание` и блок качества",
          "  доступа. Сводка также ложится в `AuroraKnowledgeDB/meta/timing.d` и хранится",
          "  90 дней.",
          "- `net:report`: длительность строкой работы и простоя, ожидание запуска отдельной",
          "  строкой и оценка по снимкам сети со знаком `~`.", "",
          "В панели те же цифры показывают история запусков, итог маршрута, цепочка",
          "расписания и «Замеры». Поле `seconds` остаётся, поэтому строка без `timing`",
          "показывает `простой: нет данных`, а не ноль.", ""]
    for ns in [n for n in NS_TITLE if any(r["ns"] == n for r in rows)]:
        L += [f"## `{NS_TITLE[ns]}`", "",
              "| Команда | Что делает | Исполнитель | Чем | Модификаторы | С версии |",
              "|---|---|---|---|---|---|"]
        for r in [x for x in rows if x["ns"] == ns]:
            name = f"`{r['cmd']}`" + (f" (`{r['alias']}`)" if r["alias"] else "")
            args = args_of(r["impl"])
            impl = f"`{r['impl']}`" + (f" `{args}`" if args else "")
            fl = flags_of(r["impl"])
            L.append(f"| {name} | {r['what']} | {r['kind']} | {impl} | "
                     f"{'`' + fl + '`' if fl else '—'} | {r['since']} |")
        L.append("")
    L += ["## Коды возврата и ворота качества", "",
          "Команда сообщает итог кодом выхода — один для всех скриптов и шагов маршрута:", "",
          "| Код | Смысл |", "|---|---|",
          "| `0` | ок: замечаний нет |",
          "| `1` | замечания: команда отработала и нашла, что чинить; у шага-ворот это "
          "«ворота не пройдены» |",
          "| `2` | сбой выполнения: команда не смогла отработать (плохие аргументы, нет "
          "данных, отказ) |",
          "| `3` | необработанная ошибка скрипта (трассировка — в выводе); как сбой |",
          "| другой код `2` и выше, меньше нуля | сбой; отрицательный — процесс прерван |", "",
          "Обычный шаг маршрута с кодом `1` маршрут не останавливает: это нормальное "
          "состояние живой базы, итог перечислит такие шаги как «нашла, что чинить». "
          "Остановка — код `2` и выше.", "",
          "**Ворота.** Шаг, у которого в `cockpit/scenarios.txt` среди флагов стоит `--gate`, "
          "считается воротами качества: код `1` на нём останавливает маршрут "
          "(причина `gated`, `failed=<команда>`, в журнале «Маршрут остановлен на воротах»). Шаг не попадает в "
          "список пройденных, и «Продолжить маршрут» повторит ворота после правки. "
          "Итог прогона не считает такую остановку сбоем выполнения. Флаг `--gate` передаётся "
          "самому скрипту: скрипт без ворот-режима его не знает, поэтому `--gate` ставится "
          "только у шагов, чьи скрипты его поддерживают. Вывод ворот не должен содержать "
          "признаков обрыва сети («timeout», «ssl», «connection error» и т. п.): код `1` с ними "
          "маршрут принимает за сетевой сбой и ждёт, а не за вердикт (если ворота не назвали "
          "вердикт машинной строкой, см. ниже). В `aurora.py route` "
          "остановка на воротах — выход `1` (остановлен), а не `2` (сбой выполнения).", "",
          "**Строка вердикта.** Скрипт-ворота может, кроме кода выхода, напечатать машинную "
          "строку `AURORA-GATE {\"gate\": \"<имя>\", \"verdict\": \"pass|warn|fail\", "
          "\"items\": [{\"id\": \"…\", \"detail\": \"…\"}], \"waivable\": false}` "
          "(`run_summary.emit_gate`). Консоль её не показывает, а нарушенные пункты (`id` и "
          "`detail`) маршрут выводит в журнал списком, и вердикт ложится в запись шага. Правила "
          "шага-ворот: код `1` — не пройдены; код `0` при вердикте `fail` — тоже не пройдены "
          "(расхождение читается как fail-closed, неизвестный вердикт — это `fail`); `warn` при "
          "коде `0` — маршрут идёт дальше с предупреждением в журнале (режим внедрения); код `0` "
          "без строки — ок: скрипты прошлых выпусков и скрипты без адаптера не ломаются, строка "
          "— деталь, а не вердикт. Шаг, назвавший вердикт строкой, за сетевой сбой не "
          "принимается. У шага без `--gate` вердикт только записывается и показывается.", "",
          "**Скрипты с режимом ворот.** `spec_pack.py` (`make:spec-pack`): с `--gate` риски "
          "передачи Definition of Ready (требования не в `agreed`, открытые вопросы, основания "
          "ниже `verified`, отсутствующие основания) дают код `1` и строку `AURORA-GATE` (ворота "
          "`spec_pack`, у каждого риска `id` и `detail`), без рисков — код `0` и `pass`; "
          "ошибка входа (нет базы, нет спеки) в этом режиме — код `2`. Без `--gate` скрипт "
          "ведёт себя как прежде: риски печатаются, код `0`. Остальные скрипты с флагом: "
          "`kb_trace.py --requirements --gate` (`ops:trace`) — разрывы цепочки пункт ТЗ → "
          "требование → эпик/история → приёмка (раздел «Разрывы» таблицы, у каждого `id` и "
          "`detail`) дают код `1`, цепь цела — `0` и `pass`; `kb_lint.py --gate` (`kb:lint`) и "
          "`artifact_lint.py --gate` — те же ошибки и замечания, что скрипты и так находили, "
          "становятся пунктами вердикта (у `kb_lint` пункт назван видом ошибки — `broken-link`, "
          "`orphan-card`…; в строку вердикта идут первые 50 пунктов, полное число — в поле `total`), а их коды "
          "прежние (`0` — чисто, `1` — есть). Нет базы в режиме ворот — код `2` у всех четырёх "
          "скриптов (у `artifact_lint` «нет базы» — нет ни одной папки артефактов: проект с `Artifacts/us` "
          "проверяется и без `AuroraKnowledgeDB/`); ещё `2` у `kb_lint`, когда база — ссылка за пределы проекта (карточки не "
          "проверены, а не «чисто»), и у `artifact_lint` с файлами без `--profile`. "
          "**Режим внедрения** (у всех четырёх): `--gate=warn` (или переменная окружения `AURORA_GATE_MODE=warn`) "
          "печатает вердикт `warn` и возвращает `0` — для маршрута проекта с историческими "
          "красными проверками; шаг с `--gate=warn` воротами не считается и маршрут не "
          "останавливает, предупреждение попадает в журнал. Без `--gate` строки вердикта нет и "
          "коды прежние. **Ревью** `review_run.py --page … --gate` (`make:review-auto`, одна "
          "страница): порог оценки (9,0) становится кодом выхода — «готова к передаче» без "
          "замечаний даёт `pass` и `0`, с оговорками (не пройдены или не определены мелкие "
          "вопросы, ответы неустойчивы) — `warn` и `0`, оценка ниже порога или критичные и "
          "важные замечания — `fail` и `1`. Первый пункт вердикта `score` несёт баллы, дальше "
          "идут не пройденные и не определённые вопросы чек-листа (`id` вопроса и текст). "
          "Сбой самого прогона (нет доступа к Confluence, страница не прочитана, нет годного "
          "прогона модели, не хватает покрытия, обрыв обращения) — код `2` без вердикта, раньше "
          "это был код `1`. Пакет с `--gate` — ошибка вызова. Без `--gate` коды прежние: "
          "в тексте `0`, у `--json` — по статусу.", ""]
    L += ["## Развёртывание (из клона kit'а, не из проекта)", "",
          "| Команда | Что делает |", "|---|---|",
          "| `python3 aurora.py new <target>` | развернуть Aurora в проект: скелет, движок, "
          "интерактивная настройка |",
          "| `python3 aurora.py setup <target>` | перенастроить проект (Confluence, Jira, "
          "приватность, пороги) |",
          "| `python3 aurora.py update <target>` | обновить движок до версии kit; "
          "`--apply` пишет, `--structure-only` — только папки |", "",
          "Любую команду обслуживания можно звать и из kit'а: "
          "`python3 aurora.py <команда> <target> [флаги]`.", ""]
    return "\n".join(L)


# Английский справочник. Описания команд лежат в данных панели (`cockpit/i18n/data/en.json`) —
# тех же, из которых их берёт сама панель на английском: два перевода одной строки
# разошлись бы на первой правке. Файл есть только в ките, поэтому и справочник строится
# из кита.
EN_DATA = os.path.join(HERE, "..", "cockpit", "i18n", "data", "en.json")
EN_NS = {"kit": "The engine and the project", "sync": "Mirrors of external systems",
         "kb": "Extraction and the life of knowledge", "ctx": "Using knowledge",
         "make": "Producing artifacts", "ship": "Outward", "ops": "Management and reporting",
         "agent": "The built-in agent", "git": "Project Git: server, update, push",
         "bot": "Project bots: prompt, MCP, skills, schedule",
         "net": "Connectivity: VPN profiles, probes, the kit's mode of work",
         "code": "Project code: repositories, sync, languages and size",
         "dev": "QA of the engine"}
EN_KIND = {"скрипт": "script", "модель": "model", "скрипт+модель": "script + model"}


def render_en_md(rows: list, names: dict) -> str:
    """Короткий английский справочник по реестру. Команда без перевода — ошибка, а не пропуск."""
    lost = [r["cmd"] for r in rows if r["cmd"] not in names]
    if lost:
        raise KeyError("нет английского описания: " + ", ".join(lost))
    L = ["# Command reference", "",
         "A short English reference of every command in the registry (`commands.txt`). The complete",
         "reference with modifiers, taken live from the scripts' `--help`, is the generated Russian",
         "[../commands.md](../commands.md), or `python3 aurora.py list <project>` in a terminal.",
         "Русская версия: [../commands.md](../commands.md).", "",
         "Short names in parentheses are historical aliases and always work. **Executor** marks the",
         "border: **script** — deterministic mechanics, the result is reproducible; **model** — work",
         "with meaning, done by the assistant by a procedure from `skills/aurora-vault/references/`;",
         "**script + model** — a script counts and prepares, a model or a human decides. A command",
         "that writes shows a preview without `--apply`.", "",
         "This file is generated: `python3 scripts/kit_commands.py --en-md docs/en/commands.md`.",
         "The descriptions live in `cockpit/i18n/data/en.json` — the same ones the panel shows."]
    for ns, title in EN_NS.items():
        part = [r for r in rows if r["ns"] == ns]
        if not part:
            continue
        L += ["", f"## `{ns}:` — {title}", "",
              "| Command | What it does | Executor | Since |", "|---|---|---|---|"]
        for r in part:
            alias = ("" if not r["alias"] else
                     " (" + ", ".join(f"`{a.strip()}`" for a in r["alias"].split(",")) + ")")
            L.append(f"| `{r['cmd']}`{alias} | {names[r['cmd']]} | "
                     f"{EN_KIND.get(r['kind'], r['kind'])} | {r['since']} |")
    L += ["", "## Exit codes and quality gates", "",
          "A command reports its result by exit code, the same for every script and route step:",
          "", "| Code | Meaning |", "|---|---|",
          "| `0` | ok: no findings |",
          "| `1` | findings: the command worked and found things to fix; on a gate step it "
          "means \"the gate is not passed\" |",
          "| `2` | execution failure: the command could not do its job (bad arguments, no data, "
          "a refusal) |",
          "| `3` | unhandled script error (traceback in the output); treated as a failure |",
          "| any other code `2` or above, below zero | failure; negative means the process was "
          "interrupted |", "",
          "An ordinary route step that returns `1` does not stop the route: this is the normal "
          "state of a live base, and the summary lists such steps as \"found things to fix\". "
          "Code `2` and above stops it.", "",
          "**Gates.** A step with `--gate` among its flags in `cockpit/scenarios.txt` is a "
          "quality gate: code `1` on it stops the route (reason `gated`, `failed=<command>`, the journal says "
          "\"the route is stopped at the gate\"). The step is not recorded as passed, so "
          "\"Continue the route\" repeats the gate after the fix. The run summary does not count "
          "this stop as an execution failure. The `--gate` flag is passed to the script itself, "
          "so it is set only on steps whose scripts support it. A gate's output must not contain "
          "network-failure signs (\"timeout\", \"ssl\", \"connection error\" and the like): "
          "code `1` with them is taken by the route for a network failure and waited out, not for "
          "a verdict (unless the gate named its verdict with a machine line, see below). In "
          "`aurora.py route` a stop at a gate exits `1` (stopped), not `2` "
          "(execution failure).", "",
          "**Verdict line.** Besides the exit code, a gate script may print a machine line "
          "`AURORA-GATE {\"gate\": \"<name>\", \"verdict\": \"pass|warn|fail\", "
          "\"items\": [{\"id\": \"...\", \"detail\": \"...\"}], \"waivable\": false}` "
          "(`run_summary.emit_gate`). The console does not show it; the route lists the violated "
          "items (`id` and `detail`) in the journal and stores the verdict in the step record. "
          "Rules for a gate step: code `1` means not passed; code `0` with verdict `fail` is "
          "also not passed (a mismatch is read fail-closed, an unknown verdict counts as "
          "`fail`); `warn` with code `0` lets the route go on with a warning in the journal "
          "(adoption mode); code `0` without a line is fine: scripts of earlier releases and "
          "scripts without the adapter keep working, the line is a detail, not the verdict. A "
          "step that named its verdict with the line is not taken for a network failure. For a "
          "step without `--gate` the verdict is only recorded and shown.", "",
          "**Scripts with a gate mode.** `spec_pack.py` (`make:spec-pack`): with `--gate` the "
          "handover risks of the Definition of Ready (requirements not `agreed`, open questions, "
          "grounds below `verified`, grounds missing from the base) give code `1` and an "
          "`AURORA-GATE` line (gate `spec_pack`, each risk with an `id` and a `detail`); no "
          "risks give code `0` and `pass`; an input error (no base, no spec) is code `2` in this "
          "mode. Without `--gate` the script behaves as before: risks are printed, code `0`. The "
          "other scripts with the flag: `kb_trace.py --requirements --gate` (`ops:trace`) — "
          "chain gaps requirement item → requirement → epic/story → acceptance (the \"Gaps\" "
          "section of the table, each with an `id` and a `detail`) give code `1`, an intact "
          "chain gives `0` and `pass`; `kb_lint.py --gate` (`kb:lint`) and `artifact_lint.py "
          "--gate` — the errors and findings the scripts already found become verdict items, "
          "and their codes stay (`0` clean, `1` found); a `kb_lint` item is named by its error kind "
          "(`broken-link`, `orphan-card`…), and the verdict line carries the first 50 "
          "items, the full count is in its `total` field. A missing base is code `2` in gate mode for all four scripts (for `artifact_lint` "
          "it means no artifact folder at all: a project with `Artifacts/us` is checked even without "
          "`AuroraKnowledgeDB/`); "
          "`2` also for `kb_lint` when the base is a link outside the project (the cards were "
          "not checked, which is not \"clean\") and for `artifact_lint` with files without "
          "`--profile`. **Adoption mode** (all four scripts): `--gate=warn` (or the environment "
          "variable `AURORA_GATE_MODE=warn`) prints "
          "the verdict `warn` and returns `0` — for a project route with historical red checks; "
          "a step with `--gate=warn` is not a gate and does not stop the route, the warning "
          "goes to the log. Without `--gate` there is no verdict line and the codes are as "
          "before. **Review** `review_run.py --page … --gate` (`make:review-auto`, one page): "
          "the score threshold (9.0) becomes the exit code — \"ready for handover\" with no "
          "findings gives `pass` and `0`, with reservations (minor questions failed or "
          "undetermined, unstable answers) — `warn` and `0`, a score below the threshold or "
          "critical and major findings — `fail` and `1`. The first verdict item `score` carries "
          "the points, then come the failed and undetermined checklist questions (question "
          "`id` and text). A failure of the run itself (no access to Confluence, page not "
          "read, no usable model run, too little coverage, a broken request) is code `2` "
          "without a verdict, formerly code `1`. A batch with `--gate` is a call error. "
          "Without `--gate` the codes are as before: `0` in text mode, by status with "
          "`--json`."]
    return "\n".join(L) + "\n"


def check(rows: list) -> int:
    """Реестр против движка: новая команда не должна появиться мимо справочника."""
    problems = []
    known = {r["impl"].split()[0] for r in rows}
    aurora = os.path.join(HERE, "..", "aurora.py")
    if not os.path.isfile(aurora):
        aurora = os.path.join(HERE, "..", "..", "aurora.py")
    if os.path.isfile(aurora):
        tools = set(re.findall(r'"\s*:\s*"([a-z_]+\.py)"',
                               open(aurora, encoding="utf-8").read()))
        for t in sorted(tools - known):
            problems.append(f"скрипт {t} есть в aurora.py, но не описан в commands.txt")
    for r in rows:
        script = r["impl"].split()[0]
        if script.endswith(".py") and not os.path.isfile(os.path.join(HERE, script)):
            problems.append(f"{r['cmd']}: нет файла {script}")
        if not re.fullmatch(r"\d+\.\d+\.\d+", r["since"]):
            problems.append(f"{r['cmd']}: версия «{r['since']}» не похожа на версию")
    # Зависимости команд от связи (`command_deps.json`): запись на каждую команду реестра, формат полей, модули источников.
    deps = next((p for p in (os.path.join(HERE, "..", "command_deps.json"),
                             os.path.join(HERE, "..", "..", "command_deps.json")) if os.path.isfile(p)), "")
    if deps:
        try:
            import conn_gate as G
            problems += G.check_deps(rows, os.path.dirname(os.path.abspath(deps)), deps)
        except ImportError:
            pass
    for p in problems:
        print("ERROR:", p, file=sys.stderr)
    print(f"kit:list --check: команд {len(rows)}, замечаний {len(problems)}")
    return 1 if problems else 0


def main() -> int:
    ap = argparse.ArgumentParser(description="Справочник команд Aurora")
    ap.add_argument("namespace", nargs="?", help="показать один набор: kit, sync, kb, ctx, make, ship, ops, agent, git, bot, net, code")
    ap.add_argument("--search", help="искать по имени и описанию")
    ap.add_argument("--md", nargs="?", const="",
                    help="записать markdown-справочник (в проекте — AuroraKnowledgeDB/meta/)")
    ap.add_argument("--en-md", metavar="PATH",
                    help="записать короткий английский справочник (только в ките)")
    ap.add_argument("--check", action="store_true", help="сверить реестр с движком")
    a = ap.parse_args()

    rows = read_registry()
    if not rows:
        print(f"kit:list: не нашёл реестр команд ({REGISTRY})", file=sys.stderr)
        return 1
    if a.check:
        return check(rows)
    if a.en_md:
        try:
            with open(EN_DATA, encoding="utf-8") as f:
                names = json.load(f).get("commands") or {}
            text = render_en_md(rows, names)
        except (OSError, ValueError, KeyError) as e:
            print(f"kit:list: английский справочник не собран — {e}", file=sys.stderr)
            return 1
        os.makedirs(os.path.dirname(a.en_md) or ".", exist_ok=True)
        with open(a.en_md, "w", encoding="utf-8", newline="\n") as f:
            f.write(text)
        print(f"✅ {a.en_md}: команд {len(rows)}")
        return 0
    if a.namespace:
        rows = [r for r in rows if r["ns"] == a.namespace.strip(": ")]
    if a.search:
        q = a.search.lower()
        rows = [r for r in rows if q in (r["cmd"] + r["alias"] + r["what"]).lower()]
    if not rows:
        print("kit:list: ничего не нашлось")
        return 0

    if a.md is not None:
        # в проекте справочник живёт в meta/ — папки docs/ в схеме Авроры нет
        a.md = a.md or ("AuroraKnowledgeDB/meta/commands.md"
                        if os.path.isdir(os.path.join("AuroraKnowledgeDB", "meta"))
                        else "docs/commands.md")
        from project_storage import path as storage_path
        vfile = next((p for p in (storage_path(".", "aurora_version.txt"),
                                  os.path.join(HERE, "..", "VERSION"),
                                  os.path.join(HERE, "..", "..", "VERSION"))
                      if os.path.isfile(p)), "")
        version = open(vfile, encoding="utf-8").read().strip() if vfile else "—"
        os.makedirs(os.path.dirname(a.md) or ".", exist_ok=True)
        open(a.md, "w", encoding="utf-8").write(render_md(rows, version).rstrip() + "\n")
        print(f"✅ {a.md}: команд {len(rows)}")
        return 0

    print(render_text(rows))
    print(f"\nВсего команд: {len(rows)}. Подробности процедуры — в файле справки команды.")
    return 0


if __name__ == "__main__":
    sys.exit(main())

#!/usr/bin/env python3
"""kit_i18n.py — языки интерфейса панели (фреймворк «Аврора»).

Строки панели живут не в разметке, а в каталогах — тем же приёмом, что и темы
оформления: новый язык это новый файл, править сервер и панель для этого не нужно.
Каталогов два вида, и оба проверяются здесь:

* ядро — `cockpit/i18n/<язык>.json`: шапка, меню, консоль, общие надписи;
* модуль — `cockpit/modules/<раздел>/i18n/<язык>.json`: надписи одного раздела.

Раздел несёт свои строки сам: он и переезжает целиком, и выключается целиком. Ключи
модуля обязаны начинаться с его имени (`reports.*`) — иначе два раздела однажды заведут
одинаковый ключ и начнут перекрашивать надписи друг другу.

Русский — язык по умолчанию и одновременно эталон полноты: ключа нет в переводе —
панель берёт русский. Это честнее пустого места и имени ключа на экране, но означает,
что неполный перевод выглядит рабочим. Поэтому полнота проверяется отдельно и числом.

  python3 scripts/kit_i18n.py --check          # чего не хватает в каждом языке
  python3 scripts/kit_i18n.py --check --lang en
  python3 scripts/kit_i18n.py --new en "English"   # завести каталоги из русского

Панель: `kit:i18n`
"""
from __future__ import annotations
import aurora_common  # noqa: F401 — защита версии Python: на старом — понятный текст, а не traceback

import argparse
import json
import os
import re
import sys
for _s in (sys.stdin, sys.stdout, sys.stderr):
    # Windows: консоль и труба в cp1251/cp866 падают на эмодзи и «—» (UnicodeEncodeError)
    # и портят протокол MCP; движок говорит по-русски и пишет UTF-8 везде.
    try:
        _s.reconfigure(encoding="utf-8", errors="replace")
    except (AttributeError, ValueError, OSError):
        pass

KIT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
I18N = os.path.join(KIT, "cockpit", "i18n")
MODULES = os.path.join(KIT, "cockpit", "modules")
UI = os.path.join(KIT, "cockpit", "ui", "index.html")
BASE = "ru"


# Манифесты расширений, которые загрузчик не принял (BL-ARC-44): кривой `module.json` или
# `connector.json` пропускается, а причина попадает сюда и в отчёт проверки, а не в traceback.
SKIPPED: list = []


def read_manifest(path: str, kind: str):
    """Манифест через общий загрузчик (`aurora_common.load_manifest`, мягкий режим) → словарь или None.

    Отказ не роняет скрипт: строка причины копится в `SKIPPED`, и `--check` называет её среди
    того, что не сходится. Пропущенное расширение каталогом не проверяется — молча считать его
    «в порядке» нельзя, поэтому и красная строка.
    """
    m, rep = aurora_common.load_manifest(path, kind, lenient=True)
    if m is None:
        SKIPPED.extend(r for r in rep if r not in SKIPPED)
    return m


def module_ids() -> list:
    """Разделы-папки: у каждого свой каталог строк."""
    if not os.path.isdir(MODULES):
        return []
    return sorted(d for d in os.listdir(MODULES)
                  if os.path.isfile(os.path.join(MODULES, d, "module.json"))
                  and read_manifest(os.path.join(MODULES, d, "module.json"), "module") is not None)


def path_of(lang: str, module: str = "") -> str:
    return (os.path.join(MODULES, module, "i18n", lang + ".json") if module
            else os.path.join(I18N, lang + ".json"))


def load(lang: str, module: str = "") -> dict:
    path = path_of(lang, module)
    if not os.path.isfile(path):
        return {}
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except ValueError as e:
        where = f"{module}/{lang}.json" if module else f"{lang}.json"
        print(f"kit_i18n: {where} не разобран: {e}", file=sys.stderr)
        return {}


def langs() -> list:
    """Языки ядра. Модуль без нужного файла показывает русский — это не новый язык."""
    if not os.path.isdir(I18N):
        return []
    return sorted(f[:-5] for f in os.listdir(I18N) if f.endswith(".json"))


def used_in(module: str = "") -> set:
    """Ключи, которые действительно спрашивают: `data-i18n` и `t("…")`.

    Нужно обе стороны: ключ в каталоге без употребления — мусор, который переводят зря;
    употребление без ключа — надпись, которая на экране покажется именем ключа.
    """
    if module:
        # Все файлы раздела, а не только `view.*`: у раздела бывает общий с близнецом
        # кусок («Быстрый старт» и «Продуктивность» рисуют один список маршрутов).
        base = os.path.join(MODULES, module)
        files = [os.path.join(r, f) for r, _d, fs in os.walk(base) for f in fs
                 if f.endswith((".js", ".html"))]
        # Серверная часть раздела (`cockpit/cron.py` у расписания) пишет свои строки —
        # сообщение коммита, например, — тем же каталогом раздела.
        server = os.path.join(os.path.dirname(MODULES), module + ".py")
        if os.path.isfile(server):
            files.append(server)
    else:
        ui_dir = os.path.dirname(UI)
        files = [os.path.join(ui_dir, f) for f in sorted(os.listdir(ui_dir))
                 if f.endswith((".html", ".js"))] if os.path.isdir(ui_dir) else [UI]
        # Маршрут ведёт сервер панели: строки хода маршрута (шаг, оборот, коммит, итог)
        # пишет `cockpit/route_runner.py` тем же каталогом ядра, что и страница.
        runner = os.path.join(os.path.dirname(MODULES), "route_runner.py")
        if os.path.isfile(runner):
            files.append(runner)
        # Сервер панели сам пишет в консоль задания строки каталога ядра («прогон прерван»):
        # ключи в нём названы целиком, как `t("…")`.
        server = os.path.join(os.path.dirname(MODULES), "aurora_cockpit.py")
        if os.path.isfile(server):
            files.append(server)
    keys = set()
    for path in files:
        if not os.path.isfile(path):
            continue
        text = open(path, encoding="utf-8", errors="ignore").read()
        keys |= set(re.findall(r'data-i18n(?:-ph|-title|-aria|-html)?="([^"]+)"', text))
        keys |= set(re.findall(r'\bt\("([a-z][\w.]+)"', text))
        # `t(условие ? "ключ.а" : "ключ.б")` — оба ключа спрашиваются, один из них на экране.
        for a, b in re.findall(r'\bt\([^()?]*\?\s*"([a-z][\w.]+)"\s*:\s*"([a-z][\w.]+)"', text):
            keys |= {a, b}
        # Ключ бывает не написан целиком: имя документа лежит в таблице раздела
        # (`["docs/…", "reference.doc.start"]`), а имя группы собирается из куска
        # (`t("commands.ns." + ns)`). И то, и другое — употребление, а не мусор.
        if module:
            keys |= set(re.findall(r'"(%s\.[\w.]+)"' % re.escape(module), text))
        else:
            # Слова движка на экране: таблица `ENGINE_WORDS` держит ключи строками.
            keys |= set(re.findall(r'"(word\.[\w.]+)"', text))
        # Справка у кнопки: `data-help="ключ"` просит три строки — `ключ.what`, `.how`,
        # `.result` (так их собирает панель). Сам «ключ» в каталоге не живёт, и без этого
        # правила проверка ругалась на сорок ключей, которые на экране работают.
        # Имя, дописываемое в коде (`"help.files.filter_" + name`), даёт начало ключа.
        helps = set()
        for h, tail in re.findall(r'data-help"?\s*[:=]\s*"([\w.]+)"(\s*\+)?', text):
            helps.add(h)
            if tail:
                keys.add(h)                 # начало, покрывает все ключи с ним (`covers`)
            else:
                keys |= {h + ".what", h + ".how", h + ".result"}
        keys -= {h for h in helps if h + ".what" in keys}
    return keys


def covers(used: set, key: str) -> bool:
    """Ключ спрошен целиком или покрыт началом, собранным в коде (`commands.ns.`, `help.files.filter_`)."""
    return key in used or any(u.endswith((".", "_")) and key.startswith(u) for u in used)


def keys_of(data: dict) -> set:
    return {k for k in data if not k.startswith("_")}


# Данные, которые панели отдаёт сам сервер: описания команд, названия скинов, маршруты.
# Их перевод — `cockpit/i18n/data/<язык>.json`, и полнота у него та же, что у каталога строк:
# ключа нет — человек видит русский оригинал посреди английского экрана.
# Сообщения сервера панели («error», «why» …) переводятся по самому русскому тексту, и каждая
# подстановка в нём — `{}`. Что считать сообщением, решает этот перечень: ключи ответа, текст
# `raise` и возврат функций, которые отдают причину отказа. Сервер знает те же ключи
# (`MESSAGE_KEYS`) — их совпадение сверяет проверка.
MESSAGE_KEYS = ("error", "why", "note", "warning", "hint", "wait", "python_error", "readonly")
REASON_FUNCS = ("why_readonly", "why_service", "why_no_create", "graph_state", "mcp_unmask",
                "writable_target", "version_gap", "build", "models_key_note",
                "_python_refusal", "doctor_start_failure", "restart_probe_failure",
                "attachment_answers_error")


# Причины отказа, которые панель берёт у движка как есть: проверка серверов MCP кита живёт в
# `aurora_common` и `agent_core`, а не в сервере панели. Читаются только эти функции — остальной
# `agent_core` в каталог сообщений не входит.
ENGINE_REASONS = {"aurora_common.py": ("mcp_check",),
                  "agent_core.py": ("mcp_probe", "mcp_no_kit"),
                  # настоящий запуск graphify для страницы «Установка» (поле `why` ответа о доступности)
                  "aurora_extras.py": ("run_probe",),
                  # причина отказа одного сервера проверки (`servers.<имя>.error`) рождается в адаптере
                  os.path.join("agents", "pydantic_ai_adapter.py"): ("mcp_probe",)}


# Функции сервера панели, чьи `.append(...)` — предупреждения раздела или профиля: их показывают человеку.
PANEL_WARN_FUNCS = ("modules", "profiles", "active_profile", "_text_lists", "profiles_state",
                    "_unknown_module_ids", "_unknown_scenario_ids")


def _skeleton(node):
    """Русский текст сообщения с `{}` на месте подстановок; не текст — None."""
    import ast
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    if isinstance(node, ast.JoinedStr):
        return "".join(v.value if isinstance(v, ast.Constant) else "{}" for v in node.values)
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
        left, right = _skeleton(node.left), _skeleton(node.right)
        if left is None and right is None:
            return None
        return (left if left is not None else "{}") + (right if right is not None else "{}")
    if (isinstance(node, ast.BinOp) and isinstance(node.op, ast.Mod)
            and isinstance(node.left, ast.Constant) and isinstance(node.left.value, str)):
        # `"текст %d.%s" % (...)` — подстановки в стиле printf тоже `{}`
        return re.sub(r"%[sdr]", "{}", node.left.value.replace("%%", "%"))
    return None


def message_skeletons() -> set:
    """Русские сообщения сервера панели и доктора в том виде, в каком их ищет перевод."""
    import ast
    out = set()
    # Причины runtime приходят из `aurora_runtime` и `agent_core`, которые сканер сервера
    # не читает целиком: это строки, которые видит английская панель без конфигурации
    # и при отказе установки/пересоздания окружения.
    out.update({"runtime ещё не выбран",
                "Pydantic AI не установлен или не запускается",
                "другая операция с Python уже выполняется; подождите её окончания",
                "PEP 668: этот Python управляется системой. Переключите runtime в venv и повторите.",
                "в этом окружении нет pip, и восстановить его не удалось: {}",
                "выбран venv, но не найден его корень (pyvenv.cfg): путь не похож на окружение",
                "Pydantic AI не установлен или не импортируется: {}",
                "venv создан, но не запускается: {}",
                "venv не создан: {}: {}",
                "не удалось сохранить существующее окружение {}: {}: {}",
                "старое окружение сохранено: {}",
                "нет валидного Python"})
    # /api/paths отдаёт причины из path_budget через incomplete и refused.
    # Сообщения полного CLI-обхода в интерактивную панель не попадают.
    out.update({"{}: папка не обходится (путь вне проверяемого проекта)",
                "корень проекта недоступен или заменён при проверке",
                "не определён состав ресурсов: {}"})

    def add(node):
        if isinstance(node, ast.BoolOp):         # `что-то or "нет сети"` — запасной текст тоже сообщение
            for v in node.values:
                add(v)
            return
        s = _skeleton(node)
        if s and re.search("[а-яА-ЯёЁ]", s):
            out.add(s.strip())

    # Сервер панели и движковые модули, чьи ответы панель отдаёт как есть: отказ установки
    # модуля Git или проверки сертификата приходит из `git_sync` в том же поле `error`.
    servers = [os.path.join(KIT, "cockpit", "aurora_cockpit.py"),
               os.path.join(KIT, "scripts", "git_sync.py"),
               os.path.join(KIT, "scripts", "bots.py")]
    for server in [x for x in servers if os.path.isfile(x)]:
        for node in ast.walk(ast.parse(open(server, encoding="utf-8").read())):
            if isinstance(node, ast.Dict):
                for k, v in zip(node.keys, node.values):
                    if isinstance(k, ast.Constant) and k.value in MESSAGE_KEYS:
                        add(v)
            elif isinstance(node, ast.Assign):
                # `st["error"] = "…"` — то же сообщение, записанное в ответ присваиванием
                for tgt in node.targets:
                    if (isinstance(tgt, ast.Subscript) and isinstance(tgt.slice, ast.Constant)
                            and tgt.slice.value in MESSAGE_KEYS):
                        add(node.value)
            elif isinstance(node, ast.Raise) and isinstance(node.exc, ast.Call):
                for a in node.exc.args:
                    add(a)
            elif isinstance(node, ast.FunctionDef) and node.name in REASON_FUNCS:
                for sub in ast.walk(node):
                    if isinstance(sub, ast.Return) and sub.value is not None:
                        add(sub.value)
    for fname, funcs in ENGINE_REASONS.items():
        path = os.path.join(KIT, "scripts", fname)
        if not os.path.isfile(path):
            continue
        for node in ast.walk(ast.parse(open(path, encoding="utf-8").read())):
            if not (isinstance(node, ast.FunctionDef) and node.name in funcs):
                continue
            for sub in ast.walk(node):
                if isinstance(sub, ast.Return) and sub.value is not None:
                    add(sub.value)
                elif isinstance(sub, ast.Dict):
                    for k, v in zip(sub.keys, sub.values):
                        if isinstance(k, ast.Constant) and k.value in MESSAGE_KEYS:
                            add(v)
                elif isinstance(sub, ast.Assign):
                    for tgt in sub.targets:
                        if (isinstance(tgt, ast.Subscript) and isinstance(tgt.slice, ast.Constant)
                                and tgt.slice.value in MESSAGE_KEYS):
                            add(sub.value)
    # Находки доктора — строки `ERROR:` и `WARN:`, которые панель показывает на «Здоровье»:
    # их рождает `.append(...)` в самом скрипте.
    doctor = os.path.join(KIT, "scripts", "aurora_doctor.py")
    if os.path.isfile(doctor):
        for node in ast.walk(ast.parse(open(doctor, encoding="utf-8").read())):
            if (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
                    and node.func.attr == "append" and node.args):
                add(node.args[0])
            # «Почему это блокер» — строки `WHY:`, панель показывает их в отчёте «Блокеры».
            elif (isinstance(node, ast.Assign) and isinstance(node.value, ast.Dict)
                    and any(isinstance(t, ast.Name) and t.id == "BLOCKER_WHY"
                            for t in node.targets)):
                for v in node.value.values:
                    add(v)
            # Запасная причина непроверенных правил: реестр не назвал свою, и доктор
            # говорит этой строкой. Она видна в английской панели так же, как находки.
            elif (isinstance(node, ast.Assign)
                    and any(isinstance(t, ast.Name) and t.id == "UNKNOWN_REASON"
                            for t in node.targets)):
                add(node.value)
    # Текст о версии Python (предупреждение и ошибка доктора, подсказка установки) собирает
    # `aurora_common` через `%s`, а не f-строкой: в доктор он попадает уже готовой строкой,
    # и панель переводит её по тем же образцам, где каждая подстановка — `{}`.
    common = os.path.join(KIT, "scripts", "aurora_common.py")
    if os.path.isfile(common):
        import ast as _ast
        for node in _ast.walk(_ast.parse(open(common, encoding="utf-8").read())):
            if isinstance(node, _ast.FunctionDef) and node.name in ("python_message", "python_install_hint"):
                for sub in _ast.walk(node):
                    if (isinstance(sub, _ast.Return) and isinstance(sub.value, _ast.BinOp)
                            and isinstance(sub.value.op, _ast.Mod)
                            and isinstance(sub.value.left, _ast.Constant)
                            and isinstance(sub.value.left.value, str)):
                        s = sub.value.left.value.replace("%s", "{}")
                        if re.search("[а-яА-ЯёЁ]", s):
                            out.add(s.strip())
    # Манифесты расширений: причины отказа и предупреждения общего загрузчика (`load_manifest`,
    # названия типов — `_ext_type_name`) собираются через `%s`, а строки `warn` раздела панели
    # рождает `modules()`: панель показывает их человеку, и переводятся они по тем же образцам.
    if os.path.isfile(common):
        for node in ast.walk(ast.parse(open(common, encoding="utf-8").read())):
            if isinstance(node, ast.FunctionDef) and node.name in ("load_manifest", "ext_api_problem"):
                for sub in ast.walk(node):
                    if (isinstance(sub, ast.BinOp) and isinstance(sub.op, ast.Mod)
                            and isinstance(sub.left, ast.Constant) and isinstance(sub.left.value, str)
                            and sub.left.value.startswith("%s: ")):
                        add(sub)
            elif isinstance(node, ast.FunctionDef) and node.name == "_ext_type_name":
                for sub in ast.walk(node):
                    if (isinstance(sub, ast.Constant) and isinstance(sub.value, str)
                            and re.search("[а-яА-ЯёЁ]", sub.value) and sub.value.strip() != "или"):
                        out.add(sub.value.strip())
    cockpit = servers[0]
    if os.path.isfile(cockpit):
        for node in ast.walk(ast.parse(open(cockpit, encoding="utf-8").read())):
            if isinstance(node, ast.FunctionDef) and node.name in PANEL_WARN_FUNCS:
                for sub in ast.walk(node):
                    if (isinstance(sub, ast.Call) and isinstance(sub.func, ast.Attribute)
                            and sub.func.attr == "append" and sub.args):
                        add(sub.args[0])
    # Реестр видов артефактов: причины, по которым вид не годится, рождает `make_kinds.py` —
    # `check` кладёт их вторым элементом пары, `out_problem` возвращает. Там же — причина серой
    # кнопки «Опубликовать» при подстановке без значения (`missing_why`).
    kinds = os.path.join(KIT, "scripts", "make_kinds.py")
    if os.path.isfile(kinds):
        for node in ast.walk(ast.parse(open(kinds, encoding="utf-8").read())):
            if (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
                    and node.func.attr == "append" and node.args
                    and isinstance(node.args[0], ast.Tuple) and len(node.args[0].elts) == 2):
                add(node.args[0].elts[1])
            elif isinstance(node, ast.FunctionDef) and node.name in ("out_problem", "missing_why"):
                for sub in ast.walk(node):
                    if isinstance(sub, ast.Return) and sub.value is not None:
                        add(sub.value)
    # Причины, по которым реестр локальных путей не выполнил проверку (0003): доктор
    # подставляет их в предупреждение, и английская панель переводит вложенную причину
    # по каталогу. Таблица — единственный источник текста, поэтому образцы берём из неё,
    # а не повторяем строки здесь.
    registry = os.path.join(KIT, "scripts", "local_paths.py")
    if os.path.isfile(registry):
        for node in ast.walk(ast.parse(open(registry, encoding="utf-8").read())):
            if (isinstance(node, ast.Assign) and isinstance(node.value, ast.Dict)
                    and any(isinstance(t, ast.Name) and t.id == "REASONS" for t in node.targets)):
                for v in node.value.values:
                    add(v)
    return out


def connector_ids() -> set:
    folder = os.path.join(KIT, "connectors")
    return {d for d in os.listdir(folder)
            if os.path.isfile(os.path.join(folder, d, "connector.json"))} if os.path.isdir(folder) else set()


def connector_texts() -> set:
    """Пояснения из манифестов коннекторов, которые видит человек: поля настройки, вход, роль в базе."""
    out = set()
    folder = os.path.join(KIT, "connectors")
    for d in sorted(os.listdir(folder)) if os.path.isdir(folder) else []:
        path = os.path.join(folder, d, "connector.json")
        if not os.path.isfile(path):
            continue
        m = read_manifest(path, "connector")
        if m is None:
            continue
        out |= {m.get("role_what") or "", (m.get("auth") or {}).get("what") or ""}
        out |= {s.get("what") or "" for s in m.get("settings") or [] if isinstance(s, dict)}
    return {t for t in out if re.search("[а-яА-ЯёЁ]", t)}


def kind_ids() -> set:
    """Виды артефактов, названия которых дал движок (`make_kinds.KNOWN`)."""
    sys.path.insert(0, os.path.join(KIT, "scripts"))
    try:
        import make_kinds as MK
    except ImportError:
        return set()
    return set(MK.KNOWN)


def scenario_texts() -> set:
    """Тексты маршрутов, которые видит человек: заголовок, «когда», пояснения шагов.

    Читается тем же правилом, что и `cockpit/aurora_cockpit.scenarios()` (их сверяет проверка):
    переводить нужно то, что панель покажет, — команды и флаги остаются как есть.
    """
    path = os.path.join(KIT, "cockpit", "scenarios.txt")
    out = set()
    if not os.path.isfile(path):
        return out
    for line in open(path, encoding="utf-8"):
        line = line.rstrip()
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        m = re.match(r"\[([\w-]+)\]\s*([^|]+?)\s*(?:\|\s*(.*))?$", line.strip())
        if m:
            tail = [x.strip() for x in (m.group(3) or "").split("|")]
            out |= {m.group(2).strip(), tail[0] if tail else ""}
            continue
        parts = [x.strip() for x in line.split("|")]
        if parts[0].startswith("-"):
            out.add(parts[0].lstrip("- ").strip())
        if len(parts) > 1:
            out.add(parts[1])
    return {t for t in out if re.search("[а-яА-ЯёЁ]", t)}


def skin_ids() -> set:
    folder = os.path.join(KIT, "cockpit", "skins")
    return {f[:-4] for f in os.listdir(folder) if f.endswith(".css")} if os.path.isdir(folder) else set()


def flag_texts() -> tuple:
    """(пояснения флагов, метапеременные) всех команд реестра — из `--help` самих скриптов.

    Пояснение флага пишется один раз, в скрипте, и по-русски; панель показывает его в окне
    запуска. Метапеременная — слово в `--out ПУТЬ`: тоже русское, если автор так написал.
    """
    sys.path.insert(0, os.path.join(KIT, "scripts"))
    try:
        import kit_commands as KC
    except ImportError:
        return set(), set()
    cwd = os.getcwd()
    os.chdir(KIT)                         # `dev:` команды видны только из кита
    try:
        helps, metas = set(), set()
        for row in KC.read_registry():
            for text in KC.flag_help(row["impl"]).values():
                if re.search("[а-яА-ЯёЁ]", text):
                    helps.add(text)
            for meta in KC.flag_args(row["impl"]).values():
                if re.search("[а-яА-ЯёЁ]", meta):
                    metas.add(meta)
            args = KC.args_of(row["impl"])
            for token in args.split():
                if re.search("[а-яА-ЯёЁ]", token):
                    metas.add(token)
    finally:
        os.chdir(cwd)
    return helps, metas


def cause_problems() -> list:
    """Строки таблицы причин (`agent_core.CAUSES`) без английского текста, без названия вида или с
    расходящимися подстановками."""
    sys.path.insert(0, os.path.join(KIT, "scripts"))
    try:
        import agent_core
    except ImportError:
        return []
    out = []
    tables = [("agent_core", agent_core.CAUSES)]
    # Таблицы того же вида у операций коннекторов и задачи документа: панель переводит их сообщения по ним же.
    for name in ("connector_ops", "task_doc"):
        try:
            tables.append((name, getattr(__import__(name), "CAUSES", {})))
        except ImportError:
            continue
    for module, causes in tables:
        for cid, row in sorted(causes.items()):
            holes = lambda t: sorted(re.findall(r"\{(\w+)\}", t))          # noqa: E731
            if not str(row.get("en") or "").strip():
                out.append(f"причина `{cid}`: нет английского текста (`en`) в {module}.CAUSES")
            elif holes(row["ru"]) != holes(row["en"]):
                out.append(f"причина `{cid}` ({module}): подстановки в `ru` и `en` разные")
            if row.get("label") and not str(row.get("label_en") or "").strip():
                out.append(f"причина `{cid}` ({module}): нет английского названия (`label_en`)")
    return out


_EXPECTED = None


def data_expected() -> dict:
    """{раздел: набор ключей, которые обязан покрыть перевод} — по самим реестрам."""
    global _EXPECTED
    if _EXPECTED is not None:
        return _EXPECTED
    helps, metas = flag_texts()
    out = {"scenarios": scenario_texts(), "skins": skin_ids(), "messages": message_skeletons(),
           "profiles": {"all"}, "connectors": connector_ids(), "connector_texts": connector_texts(), "kinds": kind_ids(),
           "flags": helps, "flag_args": metas}
    reg = os.path.join(KIT, "commands.txt")
    if os.path.isfile(reg):
        names = set()
        for line in open(reg, encoding="utf-8"):
            parts = [p.strip() for p in line.split("|")]
            if line.strip() and not line.startswith("#") and len(parts) == 7:
                names.add(parts[1])
        out["commands"] = names
    _EXPECTED = out
    return out


def data_rows(code: str) -> list:
    """[(раздел, есть, нужно, чего нет, лишнее)] для одного языка."""
    path = os.path.join(I18N, "data", code + ".json")
    data = {}
    if os.path.isfile(path):
        try:
            with open(path, encoding="utf-8") as f:
                data = json.load(f)
        except ValueError as e:
            print(f"kit_i18n: data/{code}.json не разобран: {e}", file=sys.stderr)
    rows = []
    for section, need in sorted(data_expected().items()):
        have = {k for k, v in (data.get(section) or {}).items() if str(v).strip()}
        rows.append((section, len(have & need), len(need), sorted(need - have),
                     sorted(set(data.get(section) or {}) - need)))
    return rows


def main() -> int:
    ap = argparse.ArgumentParser(description="Языки интерфейса панели")
    ap.add_argument("--check", action="store_true", help="полнота каждого каталога")
    ap.add_argument("--lang", default="", help="только этот язык")
    ap.add_argument("--new", nargs=2, metavar=("КОД", "НАЗВАНИЕ"),
                    help="завести каталоги: ключи из русского, значения пустые")
    a = ap.parse_args()

    catalogues = [("", "ядро")] + [(m, f"модуль `{m}`") for m in module_ids()]

    base = load(BASE)
    if not base:
        print(f"kit_i18n: нет эталонного каталога {BASE}.json — без него сравнивать не с чем",
              file=sys.stderr)
        return 1

    if a.new:
        code, name = a.new
        made, skipped = [], []
        for mod, title in catalogues:
            src = keys_of(load(BASE, mod))
            if not src:
                continue
            path = path_of(code, mod)
            if os.path.exists(path):
                skipped.append(title)
                continue
            data = {"_name": name} if not mod else {}
            data["_about"] = "Перевод. Пустое значение — покажется по-русски."
            data.update({k: "" for k in sorted(src)})
            os.makedirs(os.path.dirname(path), exist_ok=True)
            with open(path, "w", encoding="utf-8") as f:
                json.dump(data, f, ensure_ascii=False, indent=2)
            made.append(f"{title} — ключей {len(src)}")
        if not made:
            print(f"kit_i18n: каталоги «{code}» уже есть — правьте их, а не заводите заново",
                  file=sys.stderr)
            return 1
        print(f"# Заведён язык «{code}»\n")
        for line in made:
            print(f"- {line}, все пустые")
        for title in skipped:
            print(f"- {title} — уже был, не тронут")
        print("\nЗаполняйте по одному: пустое значение показывается по-русски, и это не "
              "поломка,\nа честное состояние. Полнота — `kit:i18n --check`.")
        return 0

    rows = [a.lang] if a.lang else langs()
    print(f"# Языки интерфейса — {len(langs())}, каталогов — {len(catalogues)}\n")
    print("| Каталог | Язык | Переведено | Не хватает |")
    print("|---|---|---|---|")
    bad = False
    troubles = []

    for mod, title in catalogues:
        ru = load(BASE, mod)
        base_keys = keys_of(ru)
        used = used_in(mod)
        if mod and not base_keys:
            troubles.append(f"{title}: нет каталога `i18n/{BASE}.json` — "
                            "надписи раздела остались в коде")
            bad = True
        # Ключ модуля обязан начинаться с имени модуля: иначе два раздела перекрасят
        # надписи друг другу, и виноватого будет не найти.
        alien = sorted(k for k in base_keys if mod and not k.startswith(mod + "."))
        if alien:
            bad = True
            troubles.append(f"{title}: ключи не своего имени — " + ", ".join(f"`{k}`" for k in alien[:6]))
        # Начало ключа — не ключ: «commands.ns.» покрывает весь набор имён групп.
        # Ключ ядра в разделе — не пропажа: общие надписи («Отмена», итог запуска,
        # список маршрутов) живут в каталоге ядра и переводятся один раз.
        core_keys = keys_of(load(BASE)) if mod else set()
        lost = sorted(u for u in used
                      if not u.endswith((".", "_")) and u not in base_keys and u not in core_keys)
        if lost:
            bad = True
            troubles.append(f"{title}: спрашивает ключи, которых нет в `{BASE}` — "
                            + ", ".join(f"`{k}`" for k in lost[:6]))
        # Ключ ядра могут спрашивать разделы (общие надписи вроде списка маршрутов):
        # «лишним» он считается, только если его не спрашивает никто.
        asked = used if mod else set().union(used, *(used_in(m) for m in module_ids()))
        stray = sorted(k for k in base_keys if not covers(asked, k)) if used else []
        if stray:
            troubles.append(f"{title}: в каталоге есть, а раздел не спрашивает — "
                            + ", ".join(f"`{k}`" for k in stray[:6]))
        for code in rows:
            data = load(code, mod)
            have = {k for k in keys_of(data) if str(data[k]).strip()}
            lack = base_keys - have
            if code != BASE and lack:
                bad = True
            mark = f"{len(have)} из {len(base_keys)}"
            print(f"| {title} | `{code}` | {mark} | {len(lack)} |")

    for code in rows:
        if code == BASE:
            continue
        for section, have, need, lack, extra in data_rows(code):
            print(f"| данные: {section} | `{code}` | {have} из {need} | {len(lack)} |")
            if lack:
                bad = True
                troubles.append(f"данные `{section}` на `{code}`: нет перевода у "
                                + ", ".join(f"`{k}`" for k in lack[:6])
                                + (f" и ещё {len(lack) - 6}" if len(lack) > 6 else ""))
            if extra:
                bad = True
                troubles.append(f"данные `{section}` на `{code}`: перевод того, чего в реестре уже нет — "
                                + ", ".join(f"`{k}`" for k in extra[:6]))

    # Тексты причин сбоя вызова модели (`agent_core.CAUSES`): русский и английский рядом в таблице,
    # панель переводит по ним сообщения движка. Строка без перевода или с другими подстановками —
    # английский экран показал бы русский оригинал или потерял бы бэкенд из текста.
    for line in cause_problems():
        bad = True
        troubles.append(line)

    # манифесты, которые загрузчик пропустил, — тоже «не сходится»: их каталог не проверен
    for line in SKIPPED:
        bad = True
        troubles.append("манифест расширения не принят, его надписи не проверены — " + line)
    if troubles:
        print("\n## Что не сходится\n")
        for line in troubles:
            print(f"- {line}")
    else:
        print("\nКаталоги и панель сходятся: лишнего нет, недостающего нет.")
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main())

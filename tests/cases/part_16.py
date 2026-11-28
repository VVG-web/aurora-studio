"""Проверки движка Aurora, часть 16: английский режим панели — обход живого сервера.

Каркас и помощники — tests/harness.py. Здесь сервер панели поднимается по-настоящему, его
страницы данных обходятся с `?lang=en`, и всё, что осталось русским, должно быть названо в
перечне исключений с причиной: остальное — пропущенный перевод.
"""
from __future__ import annotations

from pathlib import Path
import http.client
import importlib
import json
import re
import sys
import threading

from harness import KIT, SCRIPTS, make_project, set_home, test  # noqa: F401
from urllib.parse import quote

CYR = re.compile("[а-яА-ЯёЁ]")

# Исключения: (страница, путь в ответе) → причина. Русское слово здесь — не текст, который
# забыли перевести, а код, имя или данные, и причина записана рядом: исключение без причины
# перестаёт быть исключением.
EXCUSES = {
    ("/api/state", ".commands[].kind"): "код «скрипт» / «модель»: страница показывает его своим словом (kindChip)",
    ("/api/state", ".commands[].alias"): "русские псевдонимы команд — имена, которые вводят руками",
    ("/api/scenarios", ".scenarios[].group"): "ключ группы маршрутов («база», «продуктивность»), а не подпись",
    ("/api/scenarios", ".scenarios[].steps[].cycle"): "метки разметки маршрута («цикл:», «конец цикла»)",
    ("/api/cron", ".routes[].group"): "тот же ключ группы маршрутов, по нему раздел заготавливает цепочку",
    ("/api/kit/status", ".notes[]"): "журнал изменений пишется по-русски: это документ, граница описана в CHANGELOG 1.149.0",
    ("/api/about", ".releases[]"): "то же: записи CHANGELOG",
    ("/api/config", ".text"): "сам файл конфигурации проекта",
    ("/api/cron", ".tasks[].bot_last.summary"): "начало ответа бота — текст модели на языке проекта",
    ("/api/i18n", ".strings.arg.ops_impact"): "пример имени карточки на языке проекта",
    ("/api/i18n", ".strings.proj.f_trust_statuses_ph"): "значения по умолчанию — названия статусов Jira как есть",
    ("/api/i18n", ".strings.proj.f_assumption_statuses_ph"): "то же",
    ("/api/i18n", ".strings.proj.f_trusted_branches_ph"): "значения по умолчанию — названия веток Confluence как есть",
    ("/api/i18n", ".strings.lang.russian"): "язык называют на нём самом",
    ("/api/i18n", ".languages[].name"): "то же",
    ("/api/cards", ".guide.text"): "текст инструкции «Как определить тип карточки» — файл проекта или кита, он русский, как и сами промпты",
    ("/api/cards", ".problems[]"): "замечания реестра типов — вывод `kb:cards`, он остаётся русским, как вывод линтера",
    ("/api/kinds", ".mcp[].about"): "описание MCP-сервера машины — слова человека из настройки сервера",
    ("/api/task/options", ".detail"): "текст отказа от скрипта коннектора — его вывод, как вывод движка; причина ядра рядом (`error`) переведена",
    # Пояснения флагов берутся из `--help` скриптов (по-русски) и переводятся каталогом
    # `cockpit/i18n/data/<lang>.json` → `flags` по самому тексту. Новые флаги `ship:release`
    # в каталог ещё не попали: по контракту `localized_commands` неполный перевод не прячет
    # текст, а оставляет русский оригинал. Это вывод движка, как `.kind` и `.alias`; гэп
    # перевода предшествует 17-CARD и закрывается каталогом строк, а не тестом.
    ("/api/state", ".commands[].flag_help.*"): "справка по флагам команд — вывод `--help` движка, переводит каталог `flags`",
}


def _scrub(text: str) -> str:
    """Без того, что остаётся как есть и в английской фразе: «кавычки-ёлочки» и пути к файлам."""
    text = re.sub(r"«[^»]*»", "", text)
    return " ".join(tok for tok in text.split() if "/" not in tok and not tok.endswith(".md"))


def _walk(obj, path=""):
    if isinstance(obj, str):
        yield path, obj
    elif isinstance(obj, dict):
        for k, v in obj.items():
            yield from _walk(v, f"{path}.{k}")
    elif isinstance(obj, list):
        for v in obj:
            yield from _walk(v, f"{path}[]")


# Страницы данных панели, которые отвечают без сети и без записи. Остальные GET-пути названы
# ниже с причиной: новый путь обязан попасть в один из двух списков — проверка это требует.
CRAWLED = (
    "/api/state", "/api/health", "/api/config", "/api/extras", "/api/mcp/kit", "/api/roots", "/api/hidden",
    "/api/kinds", "/api/kinds/example", "/api/artifacts", "/api/about", "/api/agent", "/api/kit/status", "/api/git",
    "/api/git/head", "/api/activity", "/api/jobs", "/api/scenarios", "/api/skins", "/api/modules", "/api/profiles",
    "/api/files/tree", "/api/graph", "/api/ask/threads", "/api/i18n", "/api/route/state",
    "/api/runlog", "/api/agent/pydantic", "/api/context/suggest", "/api/skin", "/api/cron",
    "/api/history", "/api/routes", "/api/bots", "/api/env", "/api/adapter/alarm", "/api/cards",
    "/api/net/state", "/api/net/brief", "/api/net/access", "/api/net/commands",
    "/api/paths", "/api/ingest/settings", "/api/threads", "/api/code", "/api/connectors/roles",
    "/api/task/options", "/api/task/doc", "/api/publish/tree", "/api/runtime",
)
NOT_CRAWLED = {
    "/api/storage/migration": "состояние переноса локальных путей: фазы, причины и пути на языке движка",
    "/api/ping": "ответ — слово «ok», не текст",
    "/api/ask/state": "состояние вопроса: план, шаги и модели на языке движка; "
                      "данные проекта, а не страница панели",
    "/api/make/runs": "список запусков артефактов: заголовки и состояния на языке движка",
    "/api/make/state": "состояние артефакта: план, попытки и отчёт на языке движка",
    "/api/code/index": "состояние индекса: имена репозиториев и причины на языке движка",
    "/api/code/find": "результаты поиска по коду проекта: имена и строки проекта",
    "/api/code/artifacts": "виды артефактов: сообщения проверки на языке движка",
    "/api/code/pack": "пакет требований: тексты источников и пробелы на языке проекта",
    "/api/mcp/probe": "запускает чужой сервер MCP",
    "/api/agent/ping": "ходит в сеть к шлюзу модели",
    "/api/gitmods": "ходит в сеть на GitHub за версиями модулей Git-провайдеров",
    "/api/gitsync": "нужен проект; ответ — состояние git и настройка, сообщения — коды раздела",
    "/api/agent/models": "ходит в сеть к шлюзу модели",
    "/api/run/logs": "вывод запуска — вывод движка, он остаётся русским",
    "/api/run/file": "содержимое файла проекта",
    "/api/run/steps": "вывод запуска — вывод движка, он остаётся русским",
    "/api/report": "отчёт — вывод движка, он остаётся русским",
    "/api/metrics": "замеры: команды, задачи, роли и модели на языке движка — данные прогонов, "
                    "а не надписи раздела; подписи карточек переводит каталог metrics",
    "/api/usage": "локальный дашборд «Замеры»: маршрут не входит в REMOTE_READ_PATHS и удалённо недоступен",
    "/api/report/file": "содержимое файла проекта",
    "/api/card": "содержимое карточки проекта",
    "/api/ask/thread": "разговор — данные проекта",
    "/api/files/read": "содержимое файла проекта",
    "/api/files/lifecycle": "модель жизненного цикла: коды проблем, пути и версии проекта",
    "/api/files/download": "двоичный файл проекта, не страница панели",
    "/api/files/clean": "перечень временных файлов проекта",
    "/api/doc": "документация проекта и кита — тексты документов",
    "/api/job": "вывод запуска — вывод движка, он остаётся русским",
    "/api/cron/run": "журнал прогона цепочки — вывод шагов движка, он остаётся русским",
    "/api/cron/live": "поток идущей цепочки для Консоли — вывод шагов движка, он остаётся русским",
    "/api/live": "что идёт на машине — названия маршрутов и проектов, данные человека",
    "/api/tasks": "состояние задач: команды, ресурсы и причины ожидания на языке движка",
    "/api/history/run": "журнал запуска — вывод движка, он остаётся русским",
    "/api/route/live": "журнал идущего маршрута — вывод движка, он остаётся русским",
    "/api/models": "настройка моделей — данные человека: имена провайдеров и ролей",
    "/api/bots/file": "файл бота проекта — промпт и шапка, написанные человеком",
    "/api/bots/coach": "разговор с моделью о промпте бота — слова человека и ответы модели",
    "/api/llm/calls": "тексты промптов движка — они русские, как и сами промпты; надписи каталога — на языке запроса",
    "/api/raptor": "сводка обзора: пояснение порога и причина замера на языке движка",
    "/api/harness": "спрашивает версии у команд ассистентов машины; пояснения — в каталоге строк раздела",
    "/api/install/access": "запускает адаптер Pydantic AI и graphify из их venv — настоящий запуск, как в прогоне",
    "/api/fs/list": "окно выбора пути: имена папок и файлов проекта и машины — данные человека; отказы переводит "
                    "общий каталог сообщений (проверка — tests/cases/part_165.py)",
    "/api/mcp/tokens": "реестр токенов доступен только локальной сессии панели; список не содержит секретов "
                       "и не является страницей английского режима",
    "/api/mcp/confirmations": "очередь подтверждений MCP: имена серверов, инструментов и аргументы вызова — "
                              "данные клиента; очередь доступна только локальной сессии панели",
    "/api/run/errors": "очищенные ошибки прогона — тексты движка, они остаются русскими, как вывод линтера",
}
# POST /api/ship/plan — read-only план выпуска (ничего не пишет); в GET-обход не входит,
# проверяется tests/cases/part_262.py («план не трогает дерево и git»).


class _Panel:
    """Настоящий сервер панели на свободном порту, один проект и язык en."""

    def __init__(self, roots):
        sys.path.insert(0, str(KIT / "cockpit"))
        sys.path.insert(0, str(SCRIPTS))
        from http.server import ThreadingHTTPServer
        self.ck = importlib.import_module("aurora_cockpit")
        self.srv = ThreadingHTTPServer(("127.0.0.1", 0), self.ck.Handler)
        self.srv.roots = [str(r) for r in roots]
        # Расписание без `main()` ищет проекты в папке рядом с китом, то есть на машине
        # разработчика — в его настоящих проектах: обход видел ответ живого бота. Здесь
        # планировщик смотрит только в корни проверки.
        self.ck.SCHED = self.ck.CRON.Scheduler(self.ck, lambda: self.ck.find_projects(self.srv.roots))
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()

    def get(self, path: str):
        c = http.client.HTTPConnection("127.0.0.1", self.srv.server_address[1], timeout=120)
        c.request("GET", path + ("&" if "?" in path else "?") + "lang=en",
                  headers={"X-Aurora-Token": self.ck.TOKEN})
        r = c.getresponse()
        body = r.read().decode("utf-8", "replace")
        try:
            return json.loads(body)
        except ValueError:
            return body

    def close(self):
        self.srv.shutdown()
        self.ck.SCHED = None


def _excused(ep: str, path: str) -> bool:
    """Причина исключения или пусто. Ключ с `*` на конце — весь подраздел (`flag_help.*`: у полей имена флагов)."""
    if (ep, path) in EXCUSES:
        return True
    return any(e == ep and p.endswith("*") and path.startswith(p[:-1]) for (e, p) in EXCUSES)


def _leftovers(panel: _Panel, project: Path, tag: str) -> list:
    found = []
    for ep in CRAWLED:
        data = panel.get(f"{ep}?project={project}&q=test")
        if isinstance(data, str):
            data = {"": data}
        for path, text in _walk(data):
            if not CYR.search(text) or path.endswith(".ru"):
                continue
            if _excused(ep, path):
                continue
            if CYR.search(_scrub(text)):
                found.append(f"{tag} {ep} {path or '(строка)'}: {text[:90]!r}")
    return found


@test
def test_lifecycle_field_of_file_read_stays_machine_readable(tmp: Path):
    """Новое поле `lifecycle` в `/api/files/read` — машинные коды, а не русский текст."""
    set_home(tmp / "home")
    (tmp / "one").mkdir()
    root = make_project(tmp / "one")
    cfg = root / "aurora.config.yaml"
    cfg.write_text(cfg.read_text(encoding="utf-8") + "\nartifacts:\n  us:\n    out: Artifacts/us\n", encoding="utf-8")
    doc = root / "Artifacts" / "us" / "US-1.md"
    doc.parent.mkdir(parents=True, exist_ok=True)
    doc.write_text('---\ntitle: "US-1"\ntype: us\nstatus: ready\n---\n\n# US-1\n', encoding="utf-8")
    panel = _Panel([tmp])
    try:
        data = panel.get("/api/files/read?project=" + quote(str(root), safe="") + "&path=" + quote("Artifacts/us/US-1.md", safe=""))
    finally:
        panel.close()
    assert "/api/files/read" in NOT_CRAWLED, "страница файла снова поехала в английский обход"
    life = data["lifecycle"]
    assert life["applicable"] is True and life["stage"] == "created" and life["current"] == "frozen", life
    for key in ("stage", "current", "next_version"):
        assert not CYR.search(str(life[key])), f"машинное поле {key} на русском: {life[key]!r}"
    assert not [p for p in life["problems"] if CYR.search(str(p.get("code", "")))], life["problems"]
    for key in ("created", "frozen", "released_versions"):
        assert key in life, f"в модели нет {key}"


@test
def test_the_english_panel_server_sends_no_russian_outside_the_documented_exceptions(tmp: Path):
    """Обход живого сервера в английском режиме: русского не остаётся, кроме названных исключений.

    Глазами русский текст ищет человек, а регрессию — тот, кто перебирает страницы данных
    сервера. Обход идёт по двум проектам: чистому и сломанному (нет `AGENTS.md`, вид
    артефакта без шаблона и с недопустимой папкой, лишняя папка верхнего уровня) — найденное
    доктором и реестром видов появляется только в таком проекте. Названия, пути, значения
    по умолчанию, журнал изменений и коды перечислены в `EXCUSES` с причиной;
    всё остальное — текст, которому не хватает перевода в `cockpit/i18n/data/en.json`.
    """
    set_home(tmp / "home")
    (tmp / "clean_parent").mkdir()
    (tmp / "messy_parent").mkdir()
    clean = make_project(tmp / "clean_parent")
    messy = make_project(tmp / "messy_parent")
    (messy / "AGENTS.md").unlink(missing_ok=True)
    cfg = messy / "aurora.config.yaml"
    cfg.write_text(cfg.read_text(encoding="utf-8")
                   + "\nartifacts:\n  us:\n    template: Templates/missing.md\n    out: ../outside\n"
                     "  custom:\n    title: My kind\n", encoding="utf-8")
    (messy / "stray-folder").mkdir()

    panel = _Panel([tmp])
    # Список идущих заданий кита лежит в `cockpit/.running.json` рабочей панели разработчика:
    # идущее у него расписание («cron: Все проекты: …») попадало в `/api/kit/status .busy[]`
    # и валило обход чужим русским названием. Обход смотрит на свой пустой список.
    real_running = panel.ck.RUNNING
    panel.ck.RUNNING = str(tmp / "running.json")
    try:
        left = _leftovers(panel, clean, "чистый") + _leftovers(panel, messy, "сломанный")
    finally:
        panel.ck.RUNNING = real_running
        panel.close()
    assert not left, "в английском режиме остался русский текст (нет перевода?):\n" + "\n".join(left)


@test
def test_kit_status_asks_git_in_the_c_locale(tmp: Path):
    """Вопросы панели к git кита идут в нейтральной локали: русское «fatal: …» не попадает в ответ английского режима
    (в гейте на русской машине без сети этот тест обхода краснел на `/api/kit/status .error`)."""
    set_home(tmp / "home")
    panel = _Panel([tmp])
    seen = {}
    real = panel.ck.subprocess.run

    def spy(cmd, **kw):
        seen.update(kw.get("env") or {})
        return panel.ck.subprocess.CompletedProcess(cmd, 0, "", "")
    panel.ck.subprocess.run = spy
    try:
        panel.ck._kit_git("branch", "--show-current")
    finally:
        panel.ck.subprocess.run = real
        panel.close()
    assert seen.get("LC_ALL") == "C" and seen.get("LANGUAGE") == "C", seen


@test
def test_every_get_route_of_the_panel_is_either_crawled_or_excused(tmp: Path):
    """Новый GET-путь панели обязан попасть в обход английского режима или в список исключений.

    Обход ловит только те страницы данных, о которых знает. Путь, добавленный завтра, иначе
    молча уйдёт в английский режим русским — пока кто-нибудь не заметит глазами.
    """
    src = (KIT / "cockpit" / "aurora_cockpit.py").read_text(encoding="utf-8")
    get = src[src.index("    def do_GET(self):"):src.index("    def do_POST(self):")]
    routes = set(re.findall(r'u\.path == "(/api/[\w/]+)"', get))
    assert len(routes) > 30, f"GET-пути не найдены: {sorted(routes)}"
    unknown = sorted(routes - set(CRAWLED) - set(NOT_CRAWLED))
    assert not unknown, ("GET-путь не назван ни в обходе, ни среди исключений с причиной "
                         f"(tests/cases/part_16.py): {unknown}")
    gone = sorted((set(CRAWLED) | set(NOT_CRAWLED)) - routes)
    assert not gone, f"в списках путь, которого в сервере больше нет: {gone}"


@test
def test_engine_words_shown_in_the_panel_have_an_english_label(tmp: Path):
    """Слова линтера и статистики на экране — через таблицу `ENGINE_WORDS`, а не как есть.

    Названия видов ошибок («битые ссылки»), причины недоверия («задачи ещё в работе») и
    заглушки («(нет status)») печатает движок по-русски. Панель ищет по ним числа, поэтому
    ключами остаются они, а подпись человеку берётся из каталога строк. Новый вид ошибки в
    `kb_lint.py` без строки в таблице показывался бы в английском режиме русским.
    """
    import ast
    lint = ast.parse((SCRIPTS / "kb_lint.py").read_text(encoding="utf-8"))
    titles = set()
    for node in ast.walk(lint):
        # таблица видов — модульная `KINDS` (подстрока, код вида, название, лечение); прежняя `kinds` из трёх полей тоже читается
        if isinstance(node, ast.Assign) and any(getattr(t, "id", "") in ("KINDS", "kinds") for t in node.targets) \
                and isinstance(node.value, ast.List):
            for tup in node.value.elts:
                if isinstance(tup, ast.Tuple) and len(tup.elts) in (3, 4):
                    title = tup.elts[len(tup.elts) - 2]
                    if isinstance(title, ast.Constant):
                        titles.add(title.value)
    assert len(titles) >= 10, f"виды ошибок линтера не найдены: {titles}"
    stats = (SCRIPTS / "aurora_stats.py").read_text(encoding="utf-8")
    words = set(titles) | {"прочее"} | set(re.findall(r'trust_why\["([^"]+)"\]', stats)) \
        | {"(нет status)", "(нет kind)"}
    panel = (KIT / "cockpit" / "ui" / "panel.js").read_text(encoding="utf-8")
    table = dict(re.findall(r'^\s*"([^"]+)": "(word\.[\w.]+)",', panel, re.M))
    lacking = sorted(w for w in words if w not in table)
    assert not lacking, f"слова движка без подписи в ENGINE_WORDS (panel.js): {lacking}"
    ru = json.loads((KIT / "cockpit/i18n/ru.json").read_text(encoding="utf-8"))
    en = json.loads((KIT / "cockpit/i18n/en.json").read_text(encoding="utf-8"))
    for ru_word, key in table.items():
        assert ru.get(key) == ru_word, f"{key}: русская подпись должна совпадать со словом движка"
        assert en.get(key) and not CYR.search(en[key].replace("(", "")), f"{key}: нет английской подписи"


@test
def test_reference_opens_english_documents_in_the_english_panel(tmp: Path):
    """«Справка» на английском читает издания из `docs/en/`, а не русский текст под английским заголовком.

    Английские издания есть у документов `docs/readme/`, справочника команд, плана и
    требований к панели. У остальных (скиллы для агента, журнал изменений) перевода нет,
    и страница говорит об этом строкой, а не молчит.
    """
    view = (KIT / "cockpit/modules/reference/view.js").read_text(encoding="utf-8")
    docs = re.findall(r'\["((?:docs|skills)/[^"]+|CHANGELOG\.md)", "reference\.doc\.\w+"\]', view)
    assert len(docs) >= 15, f"оглавление справки не найдено: {docs}"
    mapped = dict(re.findall(r'"(docs/[\w./-]+\.md)": "(docs/en/[\w./-]+\.md)"', view))
    for path in docs:
        if path.startswith("docs/readme/"):
            mapped[path] = "docs/en/" + path[len("docs/"):]
    assert len(mapped) >= 9, mapped
    for ru_path, en_path in mapped.items():
        assert (KIT / ru_path).is_file(), f"{ru_path}: нет русского оригинала"
        assert (KIT / en_path).is_file(), f"{ru_path} → {en_path}: нет английского издания"
    for key in ("reference.ru_only",):
        for lang in ("ru", "en"):
            cat = json.loads((KIT / f"cockpit/modules/reference/i18n/{lang}.json").read_text(encoding="utf-8"))
            assert cat.get(key), f"{lang}: нет строки {key}"


@test
def test_route_summary_reads_in_english_for_the_english_panel(tmp: Path):
    """Итог маршрута в консоли английской панели — по-английски; русский вид не меняется.

    Итог составляет `run_summary`, и панель просит его с `lang=en`. Вывод агента в терминале
    (`render` без языка) остаётся русским, как весь вывод движка.
    """
    sys.path.insert(0, str(SCRIPTS))
    RS = importlib.import_module("run_summary")
    s = RS.empty()
    s.update(seconds=75, model_calls=3, tokens_in=1000, tokens_out=500, gen_seconds=10,
             docs_done=2, cards_known=True, cards_created=4)
    ru = "\n".join(RS.render(s))
    en = "\n".join(RS.render(s, "Run summary", "en"))
    assert "Модель: токенов" in ru and "1 мин 15 с" in ru, ru
    assert not CYR.search(en), en
    assert "1 min 15 s" in en and "created 4" in en, en
    steps = [{"cmd": "sync:confluence", "rc": 2}]
    out = RS.route(str(tmp), "", 5, steps, lang="en")
    assert not CYR.search("\n".join(out["lines"])), out["lines"]
    assert "step sync:confluence failed (code 2)" in "\n".join(out["lines"])

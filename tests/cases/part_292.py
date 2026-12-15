"""Проверки движка Aurora, часть 292: web-настройки готовы к 100 000 страниц (RFC 0020, AC-1).

Каркас и помощники — tests/harness.py. Три границы, которые держит пакет U (Frontend):

* панель рисует список web-страниц ОКНОМ: 10 000 строк данных не могут превратиться
  в 10 000 строк DOM (AC-1: ≤100 строк в DOM). Проверка node-подзапуском разбирает
  участок `drawWeb` с настоящими `webRow`/`webSlugPlan` и считает строк в окне;
* сохранение формы — РОВНО ОДИН POST `/api/setup` на всё тело, включая 10 000 строк:
  дробление на порции или POST на строку запрещено (§3.1/§4.1 RFC 0020). Проверка
  настоящим HTTP-сервером панели: тело на границе `MAX_BODY` проходит входной лимит,
  больше — 413 `too_large`, а конфиг записан одним разом и перечитывается целиком;
* интерактивная проверка путей ограничена (`SCAN_FILES_MAX`, `SCAN_SECONDS`,
  глубина): потолки дают `interactive_paths_complete=false`, и «находок нет» по
  неполному обходу не говорится (§4.1 «Актуальность»).
"""
from __future__ import annotations

from contextlib import contextmanager
from pathlib import Path
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys

from harness import KIT, SCRIPTS, make_project, set_home, test  # noqa: F401

PANEL = KIT / "cockpit" / "ui" / "panel.js"


def _cut(src: str, start: str, end: str) -> str:
    a = src.index(start)
    return src[a:src.index(end, a) + len(end)]


def _ck():
    for p in (str(SCRIPTS), str(KIT / "cockpit")):
        if p not in sys.path:
            sys.path.insert(0, p)
    import importlib
    return importlib.import_module("aurora_cockpit")


def _pb():
    if str(SCRIPTS) not in sys.path:
        sys.path.insert(0, str(SCRIPTS))
    import importlib
    return importlib.import_module("path_budget")


# --------------------------------------------------------------- DOM: виртуальный список
def _node_harness() -> str:
    """Каркас node-подзапуска: псевдо-DOM, `el`, `t`, каталог строк и помощники обхода.

    Один каркас на все проверки web-формы: окно, поиск и решение о снимке собираются
    поверх него, а не переписываются в каждой проверке заново.
    """
    return r"""
class FakeNode {
  constructor(tag){ this.tag = tag; this.attrs = {}; this.kids = []; this.className = ""; this.nodeType = 1; this._text = ""; }
  setAttribute(k, v){ this.attrs[k] = String(v); if (k === "class") this.className = String(v); }
  addEventListener(name, fn){ (this._handlers = this._handlers || {})[name] = fn; }
  append(...k){ for (const x of k) if (x !== null && x !== undefined) this.kids.push(x); }
  set innerHTML(v){ this.kids = []; this._text = ""; }
  get innerHTML(){ return ""; }
  set textContent(v){ this._text = String(v); this.kids = []; }
  get textContent(){ return this._text + this.kids.map(k => k.text !== undefined ? k.text : k.textContent).join(""); }
}
const document = {createElement: tag => new FakeNode(tag), createTextNode: s => ({nodeType: 3, text: s})};
@EL@
const S = {lang: "ru"};
const CAT = @CAT@;
const RU = CAT;
let I18N = CAT;
@T@
@WEB@
function noteBox(){ return el("div", {class: "notes"}); }
function watch(node){ return node; }

const walk = function*(n){ yield n; for (const k of n.kids || []) if (k && k.tag) yield* walk(k); };
const rowsOf = box => [...walk(box)].filter(n => n.className === "webpage").length;
const urlsOf = box => [...walk(box)]
  .filter(n => n.attrs && n.attrs["data-field"] === "web-url").map(n => n.attrs.value);
const click = node => {
  const h = node._handlers && node._handlers.click;
  if (h) h({target: node});
};
const type = (node, value) => {
  node.value = value;
  const h = node._handlers && node._handlers.input;
  if (h) h({target: node});
};

// Те же `drawWeb`, что в панели: подставляем сюда только окружение формы.
const A = {web_pages: [], web_globals: {}};
const webCfg = {legacy: false};
const webBox = el("div", {});
const webNotes = [];
let webEdited = false;
const webCmd = null;
const supportsProxy = true;
const setDirty = () => {};
@DRAWWEB@
@EXTRA@
@BODY@
"""


def _web_script(panel: str, body: str, extra: str = "") -> str:
    """Собрать node-скрипт: каркас + участок `drawWeb` из панели + тело проверки.

    `drawWeb` и обработчики поиска/перехода берутся из самой панели, поэтому проверка
    идёт по настоящему коду формы, а не по её пересказу.
    """
    ru = json.loads((KIT / "cockpit/i18n/ru.json").read_text(encoding="utf-8"))
    a = panel.index("const webRowsBox = ")
    b = panel.index("  webJump.addEventListener(\"change\"", a)
    # До обработчика перехода по номеру: хвост `};` определения drawWeb включается,
    # а первый `drawWeb();` после определения — уже вызов, его в участок не берём.
    draw_web = panel[a:b].rstrip()
    assert draw_web.endswith("};"), draw_web[-40:]
    # Обработчики перехода и поиска лежат после определения drawWeb: без них проверка
    # видела бы окно без строки поиска. Якорь — вызов отдельной строкой: `drawWeb();`
    # встречается и внутри обработчиков, и с бо́льшим отступом.
    c = panel.index("\n  drawWeb();\n", b)
    handlers = panel[b:c].rstrip()
    code = _node_harness().replace("@DRAWWEB@", draw_web + "\n" + handlers)
    return (code.replace("@BODY@", body)
            .replace("@EXTRA@", extra)
            .replace("@EL@", _cut(panel, "const el = (tag, attrs={}, ...kids)=>{", "\n};\n"))
            .replace("@T@", _cut(panel, "function t(key, vars){", "\n}\n"))
            .replace("@WEB@", _cut(panel, "const WEB_PAGE_KEYS = ",
                                   "/* ======================= /web-настройки ======================= */"))
            .replace("@CAT@", json.dumps(ru, ensure_ascii=False)))


def _node_json(node: str, tmp: Path, name: str, script: str) -> dict:
    """Запустить node-скрипт и разобрать последнюю строку stdout как JSON."""
    src = tmp / name
    src.write_text(script, encoding="utf-8")
    cp = subprocess.run([node, str(src)], capture_output=True, text=True, encoding="utf-8",
                        errors="replace", timeout=120)
    assert cp.returncode == 0 and cp.stdout.strip(), (cp.stderr or cp.stdout)[:2000]
    return json.loads(cp.stdout.strip().splitlines()[-1])


@test
def test_the_web_list_draws_a_window_not_ten_thousand_rows(tmp: Path):
    """10 000 строк в данных — окно в DOM: строк на экран не больше WEB_WINDOW, список хранит их все."""
    panel = PANEL.read_text(encoding="utf-8")
    node = shutil.which("node")
    assert node, "нет node — DOM окна панели проверить нечем"
    assert "const WEB_WINDOW = 40;" in panel, "окно web-списка задано одной константой"
    assert "A.web_pages.forEach((w, i) => webBox.append(webRow" not in panel, \
        "рисовать все строки сразу нельзя: 10 000 строк — это 10 000 строк DOM (AC-1 RFC 0020)"
    body = r"""
// 10 000 строк данных — окно, а не весь список
for (let i = 0; i < 10000; i++)
  A.web_pages.push({url: "https://a.test/s" + String(i).padStart(4, "0"), trusted: false,
                    depth: "2", width: "3", domain: "registrable", feed: false});
drawWeb();
const firstDraw = {rows: rowsOf(webBox), dom: [...walk(webBox)].length};

// листать вперёд: DOM по-прежнему окно, данные — все
webFrom = 9960;
drawWeb();
const lastDraw = {rows: rowsOf(webBox), first: urlsOf(webBox)[0]};

// удалить строку из середины окна: ✕ убирает именно её, окно остаётся окном
webFrom = 20;
drawWeb();
const drops = [...walk(webBox)].filter(n => n._handlers && n._handlers.click && n.attrs.title);
click(drops[5]);
const afterDrop = {n: A.web_pages.length, gone: !A.web_pages.some(w => w.url === "https://a.test/s0025"),
                   kept: A.web_pages.some(w => w.url === "https://a.test/s0024")};

// счётчик показывает окно из общего числа
webFrom = 0;
drawWeb();
const counter = webCountBox.textContent;

console.log(JSON.stringify({firstDraw, lastDraw, afterDrop, counter,
  window: WEB_WINDOW, pages: A.web_pages.length,
  firstUrl: A.web_pages[0].url}));
"""
    out = _node_json(node, tmp, "web-window.js", _web_script(panel, body))
    # AC-1: ≤100 строк в DOM на 10 000 страниц
    assert out["window"] == 40 and out["pages"] == 9999, out
    assert out["firstDraw"]["rows"] <= 100 and out["firstDraw"]["rows"] == 40, out["firstDraw"]
    assert out["lastDraw"]["rows"] <= 100, out["lastDraw"]
    assert out["lastDraw"]["first"] == "https://a.test/s9960", out["lastDraw"]
    assert out["afterDrop"]["n"] == 9999, out["afterDrop"]
    assert out["afterDrop"]["gone"] and out["afterDrop"]["kept"], out["afterDrop"]
    assert "9999" in out["counter"], out["counter"]


@test
def test_the_web_search_filters_all_rows_not_the_window(tmp: Path):
    """Поиск идёт по всем 10 000 строк, а окно рисуется по найденному (AC-1, B05).

    Проверка настоящая: вводит текст в поле поиска формы и смотрит, какие адреса
    оказались в DOM. Листать по 40 строк — не поиск: без фильтра адрес из конца
    списка в окне не появляется никогда.
    """
    panel = PANEL.read_text(encoding="utf-8")
    node = shutil.which("node")
    assert node, "нет node — поиск web-формы проверить нечем"
    body = r"""
for (let i = 0; i < 10000; i++)
  A.web_pages.push({url: "https://a.test/s" + String(i).padStart(5, "0"), trusted: false,
                    depth: "2", width: "3", domain: "registrable", feed: false});
// одна строка на другом домене — её ищем
A.web_pages[7777].url = "https://rare-host.example/deep-page";
drawWeb();
const before = {rows: rowsOf(webBox), urls: urlsOf(webBox)};

// ищем адрес, которого в текущем окне нет: фильтр обязан довести до него
type(webSearch, "rare-host");
const found = {rows: rowsOf(webBox), urls: urlsOf(webBox), counter: webCountBox.textContent};

// окно по-прежнему окно: найденное не превращается в 10 000 узлов DOM
type(webSearch, "s0");
const wide = {rows: rowsOf(webBox), counter: webCountBox.textContent};

// ничего не найдено: пустой результат назван, а не молчание про «находок нет»
type(webSearch, "нет-такого-адреса");
const none = {rows: rowsOf(webBox), urls: urlsOf(webBox), counter: webCountBox.textContent};

// очистить — окно вернулось к полному списку
type(webSearch, "");
const cleared = {rows: rowsOf(webBox), first: urlsOf(webBox)[0], counter: webCountBox.textContent};

// удалить строку из найденного: ✕ убирает именно её из ДАННЫХ, а не из окна
type(webSearch, "rare-host");
const drops = [...walk(webBox)].filter(n => n._handlers && n._handlers.click && n.attrs.title);
click(drops[0]);
const afterDrop = {n: A.web_pages.length,
                   gone: !A.web_pages.some(w => w.url === "https://rare-host.example/deep-page")};

console.log(JSON.stringify({before, found, wide, none, cleared, afterDrop}));
"""
    out = _node_json(node, tmp, "web-search.js", _web_script(panel, body))
    assert out["before"]["rows"] == 40 and len(out["before"]["urls"]) == 40, out["before"]
    assert "rare-host" not in " ".join(out["before"]["urls"]), out["before"]
    # нашлась ровно одна строка — и она в DOM
    assert out["found"]["urls"] == ["https://rare-host.example/deep-page"], out["found"]
    assert out["found"]["rows"] == 1, out["found"]
    assert "1" in out["found"]["counter"] and "10000" in out["found"]["counter"], out["found"]
    # широкий запрос: окно остаётся окном, счётчик называет найденное из общего числа
    assert out["wide"]["rows"] == 40, out["wide"]
    assert "9999" in out["wide"]["counter"], out["wide"]
    # пустой результат назван пустым
    assert out["none"]["rows"] == 0 and out["none"]["urls"] == [], out["none"]
    assert "0" in out["none"]["counter"], out["none"]
    # очистка возвращает полный список
    assert out["cleared"]["rows"] == 40 and out["cleared"]["first"] == "https://a.test/s00000", out["cleared"]
    # удаление из найденного правит данные
    assert out["afterDrop"]["n"] == 9999 and out["afterDrop"]["gone"], out["afterDrop"]


@test
def test_the_window_redraw_does_not_recompute_the_slug_plan(tmp: Path):
    """Листок окна не пересчитывает план slug'ов по всем 10 000 строк (AC-1, B05).

    Коллизии считаются по всем адресам, но пересинхронно на каждую отрисовку окна
    это ~60 мс на кадр при 10 000 строк: счётчик вызовов `webSlugPlan` показывает,
    что план считается один раз и только правка строк обязана его сбросить.
    """
    panel = PANEL.read_text(encoding="utf-8")
    node = shutil.which("node")
    assert node, "нет node — пересчёт плана проверить нечем"
    body = r"""
let planCalls = 0;
const realPlan = webSlugPlan;
webSlugPlan = pages => { planCalls++; return realPlan(pages); };
for (let i = 0; i < 10000; i++)
  A.web_pages.push({url: "https://a.test/s" + String(i).padStart(5, "0"), trusted: false,
                    depth: "2", width: "3", domain: "registrable", feed: false});
drawWeb();
const afterFirst = planCalls;
for (const at of [40, 80, 4000, 9960, 0]) { webFrom = at; drawWeb(); }
const afterScroll = planCalls;

// правка строки обязана сбросить план: коллизия появляется вместе с новым адресом
const drops = [...walk(webBox)].filter(n => n._handlers && n._handlers.click && n.attrs.title);
click(drops[0]);
const afterDrop = planCalls;
drawWeb();
const afterRedraw = planCalls;

console.log(JSON.stringify({afterFirst, afterScroll, afterDrop, afterRedraw}));
"""
    out = _node_json(node, tmp, "web-plan.js", _web_script(panel, body))
    assert out["afterFirst"] == 1, out
    # пять перерисовок окна — ни одного нового пересчёта
    assert out["afterScroll"] == 1, out
    # удаление строки план сбрасывает, и следующая отрисовка считает его заново
    assert out["afterDrop"] == 2 and out["afterRedraw"] == 2, out


@test
def test_paths_answer_applies_only_to_its_own_snapshot(tmp: Path):
    """AC-1 «Актуальность» поведением: ответ о путях применяется своему проекту и снимку.

    Проверка вызывает `pathsAnswerOk` из панели на настоящих ответах и состояниях
    кадра, а не ищет `PROJECT_GEN` рядом с `await`: строку можно поставить и соврать.
    Отказ обязан следовать из несовпадения проекта, поколения, номера ответа или
    хеша конфига; ответ без снимка отвергается (fail-closed).
    """
    panel = PANEL.read_text(encoding="utf-8")
    node = shutil.which("node")
    assert node, "нет node — решение о снимке проверить нечем"
    body = r"""
const ok = {findings: [], snapshot: {project: "/p/A", config_sha256: "a".repeat(64)}};
const frame = {gen: 7, cur: 7, asked: "/p/A", project: {path: "/p/A"}, seq: 3, mine: 3,
               snap: {project: "/p/A", config_sha256: "a".repeat(64)}, connected: true};
const cases = {
  own: pathsAnswerOk(ok, frame),
  late_generation: pathsAnswerOk(ok, {...frame, cur: 8}),
  other_project: pathsAnswerOk(ok, {...frame, project: {path: "/p/B"}}),
  no_project: pathsAnswerOk(ok, {...frame, project: null}),
  newer_save_answer: pathsAnswerOk(ok, {...frame, seq: 4}),
  detached_box: pathsAnswerOk(ok, {...frame, connected: false}),
  other_config: pathsAnswerOk(ok, {...frame, snap: {project: "/p/A", config_sha256: "b".repeat(64)}}),
  answer_without_snapshot: pathsAnswerOk({findings: []}, frame),
  frame_without_snapshot: pathsAnswerOk(ok, {...frame, snap: null}),
  not_an_answer: pathsAnswerOk(null, frame),
  findings_not_array: pathsAnswerOk({findings: {}}, frame),
};
console.log(JSON.stringify(cases));
"""
    extra = _cut(panel, "function pathsAnswerOk(d, ctx){", "\n}")
    out = _node_json(node, tmp, "paths-answer.js", _web_script(panel, body, extra=extra))
    assert out["own"] is True, out
    for name, value in out.items():
        if name != "own":
            assert value is False, f"{name} обязан отказать: {out}"


@contextmanager
def _deny_read(path):
    """Временно закрыть чтение файла или перечисление каталога тестового проекта."""
    if os.name == "nt":
        # chmod на Windows меняет только атрибут «только чтение».
        sid = "*S-1-1-0"
        # Запрещаем чтение данных и атрибутов, но не READ_CONTROL:
        # иначе icacls не сможет прочитать DACL для снятия запрета.
        subprocess.run(["icacls", str(path), "/deny", sid + ":(RD,REA,RA)"], check=True)
        try:
            yield
        finally:
            subprocess.run(["icacls", str(path), "/remove:d", sid], check=True)
    else:
        mode = path.stat().st_mode & 0o7777
        path.chmod(0)
        try:
            yield
        finally:
            path.chmod(mode)


@test
def test_paths_answers_carry_the_snapshot_they_measured(tmp: Path):
    """Сервер называет снимок: `/api/paths`, `/api/config` и ответ записи — один и тот же проект и конфиг.

    Иначе панель не чем отличить ответ A от ответа B и не чем проверить, что обход
    считался по тем байтам конфига, из которых собрана форма (B05).
    """
    restore = set_home(tmp / "home")
    try:
        ck = _ck()
        root = make_project(tmp)
        snap = ck.path_findings(str(root))["snapshot"]
        assert snap["project"] == os.path.abspath(str(root)), snap
        assert len(snap["config_sha256"]) == 64, snap

        # Хеш — именно байты конфига, а не его пересказ после красной ленты.
        raw = (root / "aurora.config.yaml").read_bytes()
        assert snap["config_sha256"] == hashlib.sha256(raw).hexdigest(), snap

        # Правка конфига меняет снимок: прежний ответ к новой редакции не относится.
        (root / "aurora.config.yaml").write_bytes(raw + "\n# правка\n".encode("utf-8"))
        later = ck.path_findings(str(root))["snapshot"]
        assert later["config_sha256"] != snap["config_sha256"], "снимок не следит за конфигом"

        # Нечитаемый конфиг: пустой хеш, а не выдуманный — совпасть он ни с чем не может.
        with _deny_read(root / "aurora.config.yaml"):
            broken = ck.path_findings(str(root))["snapshot"]
        assert broken["config_sha256"] == "", broken
    finally:
        restore()


# --------------------------------------------------------------- HTTP: один POST и MAX_BODY
@test
def test_the_whole_web_form_saves_with_one_post_and_the_body_limit_holds(tmp: Path):
    """10 000 строк уходят одним POST; тело на границе MAX_BODY проходит, больше — 413 без записи."""
    restore = set_home(tmp / "home")
    try:
        ck = _ck()
        root = make_project(tmp)
        from http.server import ThreadingHTTPServer
        import http.client
        import threading
        srv = ThreadingHTTPServer(("127.0.0.1", 0), ck.Handler)
        srv.roots = [str(tmp)]
        threading.Thread(target=srv.serve_forever, daemon=True).start()

        def post(path: str, data: bytes, headers: dict):
            conn = http.client.HTTPConnection("127.0.0.1", srv.server_address[1], timeout=120)
            conn.request("POST", path, body=data, headers=headers)
            res = conn.getresponse()
            raw = res.read().decode("utf-8", "replace")
            return res.status, raw

        try:
            auth = {"X-Aurora-Token": ck.TOKEN, "Content-Type": "application/json"}
            # 10 000 страниц в теле одной формы (AC-1: фикстура ≤3 МиБ JSON)
            pages = [{"url": f"https://a.test/s{i:04d}", "trusted": i % 7 == 0,
                      "seed_query_sha256": None} for i in range(10000)]
            options = {f"https://a.test/s{i:04d}": {"depth": 2, "width": 3,
                       "domain": "registrable", "feed": False, "max_pages": 200,
                       "max_assets": 2000, "max_total_mb": 512, "max_disk_mb": 16384,
                       "max_minutes": 60} for i in range(10000)}
            body = json.dumps({"project": str(root), "web_pages": pages,
                               "web_page_options": options, "web_schema": "2"},
                              ensure_ascii=False).encode("utf-8")
            assert len(body) <= 3 * 1024 * 1024, len(body)
            st, raw = post("/api/setup", body, auth)
            assert st == 200, (st, raw[:300])
            got = json.loads(raw)
            assert got.get("ok"), str(got.get("path_findings"))[:200]
            text = (root / "aurora.config.yaml").read_text(encoding="utf-8")
            assert text.count("- url: https://a.test/s") == 10000, text.count("- url: https://a.test/s")
            # Перечитать всю форму: конфиг отдаёт те же 10 000 строк с опциями.
            web = ck.AS.read_config(root / "aurora.config.yaml")
            rows = web.get("web_page_rows", [])
            assert len(rows) == 10000, len(rows)
            assert {r["url"] for r in rows} == {f"https://a.test/s{i:04d}" for i in range(10000)}, \
                f"строк {len(rows)}, первых {sorted(r['url'] for r in rows)[:3]}"
            assert rows[7]["depth"] == 2 and rows[9999]["width"] == 3, str(rows[7])[:200]

            # Тело ровно на границе MAX_BODY проходит входной лимит (дальше — разбор, не 413),
            # больше границы — 413 `too_large` до чтения; конфиг при отказе не меняется.
            # Добиваем пробелами: JSON-пробелы законны, тело не режется.
            at_limit = body + b" " * (ck.MAX_BODY - len(body))
            assert len(at_limit) == ck.MAX_BODY, f"длина тела на границе: {len(at_limit)} != {ck.MAX_BODY}"
            st, raw = post("/api/setup", at_limit, auth)
            assert st != 413, f"тело на границе предела отклонено: {st} {raw[:200]}"
            # Сверх предела сервер отвечает 413 и закрывает соединение, не прочитав тело:
            # клиент в этот момент ещё пишет и ловит обрыв — он и есть отказ по длине.
            over = body + b" " * (ck.MAX_BODY - len(body) + 1)
            try:
                st, raw = post("/api/setup", over, auth)
            except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
                st, raw = 413, "обрыв соединения: сервер отказал по длине до чтения"
            assert st == 413, f"тело сверх предела принято: {st} {raw[:300]}"
            if raw.startswith("{"):
                assert json.loads(raw).get("code") == "too_large", raw[:200]
            # отказ по длине — до чтения: конфиг записан одним прошлым POST и не менялся
            assert (root / "aurora.config.yaml").read_text(encoding="utf-8").count(
                "- url: https://a.test/s") == 10000, "после отказа конфиг изменился"
        finally:
            srv.shutdown()
    finally:
        restore()


# --------------------------------------------------------------- потолки интерактивной проверки
@test
def test_path_check_ceilings_never_claim_a_complete_walk(tmp: Path):
    """Потолок глубины, файлов и срока: обход частичный, `interactive_paths_complete` ложен."""
    pb = _pb()
    root = make_project(tmp)
    deep = root / "Sources" / "Confluence"
    path = deep
    for i in range(pb.SCAN_MAX_DEPTH + 3):
        path = path / ("d%d" % i)
    path.mkdir(parents=True)
    (path / "лист.md").write_text("x", encoding="utf-8")
    rep = pb.assess(str(root), current="macos")
    api = rep.api()
    assert rep.partial, "обход глубже SCAN_MAX_DEPTH обязан быть частичным"
    assert api["interactive_paths_complete"] is False, api
    assert api["partial"] is True and api["unreadable"] is False, api
    # Потолок файлов: те же потолки, что и раньше, на месте
    assert pb.SCAN_FILES_MAX == 60000 and pb.SCAN_SECONDS == 8.0
    assert pb.SCAN_MAX_DEPTH == 64
    # Панельный путь не получает полного обхода: `/api/paths` вызывает только `path_findings`
    src = (KIT / "cockpit" / "aurora_cockpit.py").read_text(encoding="utf-8")
    assert "PB.assess(project).api()" in src
    assert "--full-site" not in src, "полный обход не открывается через панель (RFC 0020 §4.1)"


@test
def test_the_setup_body_is_read_whole_and_rejected_by_size_before_reading(tmp: Path):
    """`read_json_body`: Content-Length сверх MAX_BODY — 413 до чтения тела; само тело целиком не режется."""
    ck = _ck()

    class FakeStream:
        def __init__(self, data: bytes):
            self.data = data
            self.read_calls = 0

        def read(self, n=-1):
            self.read_calls += 1
            return self.data if n < 0 else self.data[:n]

    class FakeHandler:
        headers = {"Content-Type": "application/json"}
        sent = None

        def send_json(self, payload, status=200):
            FakeHandler.sent = (status, payload)

        read_json_body = ck.Handler.read_json_body

    h = FakeHandler()
    h.headers = {"Content-Type": "application/json"}
    h.rfile = FakeStream(b"{}")
    h.headers["Content-Length"] = str(ck.MAX_BODY + 1)
    assert h.read_json_body() is None
    assert FakeHandler.sent[0] == 413 and FakeHandler.sent[1]["code"] == "too_large", FakeHandler.sent
    assert h.rfile.read_calls == 0, "отказ по длине обязан быть до чтения тела"
    # Тело ровно на границе читается целиком: усечения нет
    payload = {"x": "я" * 1000}
    data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    h2 = FakeHandler()
    h2.headers = {"Content-Type": "application/json", "Content-Length": str(len(data))}
    h2.rfile = FakeStream(data)
    assert h2.read_json_body() == payload
    assert h2.rfile.read_calls == 1

def _function_body(src: str, name: str) -> str:
    """Тело функции по имени: от `{` заголовка до парной `}` (строки не парсим — в панели они без `\\``)."""
    a = src.index(f"async function {name}(){{")
    i, depth = a, 0
    while True:
        if src[i] == "{":
            depth += 1
        elif src[i] == "}":
            depth -= 1
            if depth == 0:
                return src[a:i + 1]
        i += 1


@test
def test_late_project_answers_never_paint_the_previous_project(tmp: Path):
    """AC-1 «Актуальность»: каждый ответ внутри `renderProject` проверен до дорисовки.

    Панель ловит поздние ответы счётчиком поколений `PROJECT_GEN`: переключение A→B
    делает прежний ответ чужим. Проверка структурная и злонамеренная — стоит убрать
    любой `if (gen !== PROJECT_GEN) return` после `await api(...)`, проверка падает.
    Иначе ответ A дорисовывается в экран B: там остаются корни, находки и заголовки
    прежнего проекта.
    """
    panel = PANEL.read_text(encoding="utf-8")
    body = _function_body(panel, "renderProject")
    assert "const gen = ++PROJECT_GEN;" in body, "поколение отрисовки не берётся из счётчика"
    awaits = list(re.finditer(r"await api\(", body))
    assert len(awaits) >= 5, f"слишком мало запросов — разбор тела сломался: {len(awaits)}"
    lines = body.splitlines()
    starts = sorted({body[:m.start()].count("\n") for m in awaits})
    unguarded = []
    for ln in starts:
        window = "\n".join(lines[ln:ln + 8])
        if "PROJECT_GEN" not in window:
            unguarded.append((ln + 1, lines[ln].strip()[:90]))
    assert not unguarded, f"ответ ждёт без проверки поколения: {unguarded}"
    # присвоение проекта после чтения состояния — только после проверки поколения
    for m in re.finditer(r"S\.project = S\.state\.projects\.find", body):
        before = body[:m.start()].rsplit("\n", 4)[-4:]
        assert any("PROJECT_GEN" in line for line in before), \
            f"проект присвоен без проверки поколения: {before[-1].strip()[:90]}"


@test
def test_unreadable_config_or_folder_is_never_reported_as_a_clean_walk(tmp: Path):
    """AC-5: нечитаемый конфиг или каталог — явно «не проверено», а не «находок нет».

    Пустой список находок сам по себе неотличим от чистого обхода, поэтому полнота
    считается по двум флагам: `partial` (потолок глубины, файлов или срока) и
    `unreadable` (что-то не открылось). Любой из них делает
    `interactive_paths_complete` ложным, и панель обязана сказать «проверено
    частично» или «не проверено». Проверка меняет права доступа в тестовом проекте.
    """
    pb = _pb()
    root = make_project(tmp)
    cfg = root / "aurora.config.yaml"
    locked = root / "Sources" / "Confluence" / "locked"
    locked.mkdir(parents=True)
    (locked / "лист.md").write_text("x", encoding="utf-8")

    clean = pb.assess(str(root)).api()
    assert clean["interactive_paths_complete"] is True, clean

    with _deny_read(locked):
        api = pb.assess(str(root)).api()
        assert api["unreadable"] is True, api
        assert api["interactive_paths_complete"] is False, \
            "нечитаемый каталог не должен выглядеть полным обходом"

    with _deny_read(cfg):
        rep = pb.assess(str(root))
        api = rep.api()
        assert api["unreadable"] is True, api
        assert api["interactive_paths_complete"] is False, \
            "нечитаемый конфиг не должен давать «находок нет»"
        assert api["findings"] == [], \
            "на нечитаемом конфиге находок не ищем: пустой список здесь — следствие отказа, а не чистый результат"

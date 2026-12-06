"""Проверки движка Aurora, часть 98: форма «Настройки проекта» показывает длинные пути.

Каркас и помощники — tests/harness.py. Находки сервера (`path_findings`) стоят красной строкой у
строки формы — корня Confluence или адреса сайта, — а под кнопкой «Сохранить» собрана сводка:
«Длинные пути: N строк — запуск возможен, но не всё будет загружено». Запись не блокируется; слова
берутся из каталогов ru и en, а не из ответа сервера. Узлы собираются под node с настоящими
каталогами и настоящими функциями панели; без node остаётся проверка по тексту.
"""
from __future__ import annotations

from pathlib import Path
import json
import shutil
import subprocess
import re

from harness import KIT, test  # noqa: F401

PANEL = KIT / "cockpit" / "ui" / "panel.js"

FINDINGS = {
    "partial": True, "lines": 3, "models": {"windows": "C:\\Users\\username\\Documents\\Projects\\PRJ-A"},
    "findings": [
        {"key": "root:111", "where": ["atlassian", "confluence", "sync_roots", 0], "system": "windows", "kind": "path",
         "level": "fail", "length": 281, "limit": 259, "count": 14, "sample": "Sources/Confluence/Страница/x.md",
         "root": "C:\\Users\\username\\Documents\\Projects\\PRJ-A", "root_len": 42,
         "extra": {"effect": "files", "assumed": True}},
        {"key": "web:https://example.org/zakon", "where": ["web", "pages", 1], "system": "windows", "kind": "path",
         "level": "risk", "length": 262, "limit": 259, "count": 0, "sample": "", "root": "C:\\p", "root_len": 3,
         "extra": {"effect": "page", "assumed": True}},
        {"key": "sources:Confluence", "where": ["sources", "Confluence", "path"], "system": "linux",
         "kind": "name", "level": "fail", "length": 256, "limit": 255, "count": 0, "sample": "<img src=x onerror=alert(1)>" + "я" * 128,
         "root": "/p", "root_len": 2, "extra": {"effect": "files"}},
    ],
}


def _cut(src: str, start: str, end: str) -> str:
    a = src.index(start)
    return src[a:src.index(end, a) + len(end)]


@test
def test_the_project_form_marks_the_long_path_lines_in_both_languages(tmp: Path):
    """Красная строка у корня и адреса, сводка с числом строк; русский и английский каталоги; ничего не блокируется."""
    panel = PANEL.read_text(encoding="utf-8")
    proj = panel[panel.index("async function renderProject(){"):]
    assert 'noteBox(rootNotes, () => "root:" + (r.page_id || "").trim())' in proj \
        and 'noteBox(opts.notes || [], () => "web:" + (w.url || "").trim())' in panel \
        and "notes: webNotes" in proj, "красные строки наполняются на месте"
    assert "pathsSet(null);" in proj and proj.index("pathsSet(null);") < proj.index("const drawRoots = () => {"), \
        "первый кадр не рисует находки прежнего проекта"
    assert proj.count("showPaths(r.path_findings)") == 2 and '"/api/paths?project="' in proj, "запись формы и текста обновляют строки"
    assert proj.index("pathBox));") > proj.index('t("proj.slug_note")'), "сводка стоит под кнопкой «Сохранить»"
    node = shutil.which("node")
    if not node:
        return
    ru = json.loads((KIT / "cockpit/i18n/ru.json").read_text(encoding="utf-8"))
    en = json.loads((KIT / "cockpit/i18n/en.json").read_text(encoding="utf-8"))
    code = r"""
class FakeNode {
  constructor(tag){ this.tag = tag; this.attrs = {}; this.kids = []; this.className = ""; this.nodeType = 1; }
  setAttribute(k, v){ this.attrs[k] = v; }
  addEventListener(){}
  append(...k){ for (const x of k) this.kids.push(x); }
  set innerHTML(v){ this.kids = []; }
  get textContent(){ return this.kids.map(k => k.text !== undefined ? k.text : k.textContent).join(""); }
}
const document = {createElement: tag => new FakeNode(tag), createTextNode: s => ({nodeType: 3, text: s})};
@EL@
const S = {lang: "@LANG@"};
const CAT = @CAT@, RU = @RU@;
let I18N = CAT;
@T@
@PATHS@
const walk = function*(n){ yield n; for (const k of n.kids || []) if (k && k.tag) yield* walk(k); };
const made = [];
const mk = document.createElement;
document.createElement = tag => { made.push(tag); return mk(tag); };
pathsSet(@DATA@);
const rootLines = pathLines("root:111").map(n => n.textContent);
const none = pathLines("root:999").length;
const webLines = pathLines("web:https://example.org/zakon").map(n => [n.className, n.textContent]);
const box = new FakeNode("div");
pathBoxFill(box);
const text = box.textContent;
const klass = [...walk(box)].map(n => n.className).filter(Boolean);
pathsSet({findings: []});
const empty = new FakeNode("div");
pathBoxFill(empty);
console.log(JSON.stringify({rootLines, none, webLines, text, klass, emptyKids: empty.kids.length, made,
  where: pathWhere({where: ["atlassian", "confluence", "sync_roots", 1]})}));
"""
    for lang, cat in (("ru", ru), ("en", en)):
        script = (code.replace("@EL@", _cut(panel, "const el = (tag, attrs={}, ...kids)=>{", "\n};\n"))
                  .replace("@LANG@", lang).replace("@CAT@", json.dumps(cat)).replace("@RU@", json.dumps(ru))
                  .replace("@T@", _cut(panel, "function t(key, vars){", "\n}\n"))
                  .replace("@PATHS@", _cut(panel, "const PATHS = ", "PATHS.partial ? el(\"div\", {class: \"muted\", style: \"font-size:12px;margin-top:4px\"}, t(\"pathlen.partial\")) : null));\n}\n"))
                  .replace("@DATA@", json.dumps(FINDINGS)))
        src = tmp / f"paths-{lang}.js"
        src.write_text(script, encoding="utf-8")
        cp = subprocess.run([node, str(src)], capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=60)
        assert cp.returncode == 0 and cp.stdout.strip(), (cp.stderr or cp.stdout)[:1500]
        out = json.loads(cp.stdout.strip().splitlines()[-1])
        # Пустой ответ без `interactive_paths_complete` — «не проверено», а не «находок нет» (RFC 0020 §4.1)
        assert out["none"] == 0 and out["emptyKids"] == 1, out
        assert "img" not in out["made"] and set(out["made"]) <= {"div", "ul", "li", "b"}, out["made"]
        assert "<img src=x onerror=alert(1)>" in out["text"], "разметка из данных остаётся текстом, а не узлом"
        assert out["webLines"][0][0] == "pathline", out["webLines"]
        assert len(out["rootLines"]) == 1 and "281" in out["rootLines"][0] and "14" in out["rootLines"][0], out
        assert "pathbox" in " ".join(out["klass"]) and "dangerbox" in " ".join(out["klass"]), out["klass"]
        assert "atlassian → confluence → sync_roots → " + ("строка 1" if lang == "ru" else "line 1") in out["text"], out["text"]
        assert "web → pages → " + ("строка 2" if lang == "ru" else "line 2") in out["text"], out["text"]
        assert "sources → Confluence → path" in out["text"] and "я" * 128 in out["text"], out["text"]
        assert out["where"].endswith("строка 2" if lang == "ru" else "line 2"), out["where"]
        if lang == "ru":
            for need in ("Длинные пути: 3 строки — запуск возможен, но не всё будет загружено", "не поместится 14 файлов",
                         "281 при пределе 259 знаков на Windows", "(если длинные пути Windows не включены)",
                         "Корень проекта для Windows — допущение", "256 при пределе 255 байт на Linux",
                         "Проверено частично", "LongPathsEnabled", "Сократите имя."):
                assert need in out["text"], (need, out["text"])
        else:
            for need in ("Long paths: 3 lines — you can run, but not everything will be loaded", "14 files will not fit",
                         "281 against the limit of 259 characters on Windows", "if Windows long paths are not enabled",
                         "is an assumption", "256 against the limit of 255 bytes on Linux", "Checked partially", "Shorten the name."):
                assert need in out["text"], (need, out["text"])
            assert not re.search("[А-Яа-я]", out["text"].replace("я" * 128, "").replace("Страница", "")), out["text"]


@test
def test_panel_web_depth_width(tmp: Path):
    """Поля глубины/ширины и лимитов, проверка до записи и payload §4.7: старый конфиг
    не получает schema 2 и не переписывается без правки; при правке seed с query
    уходит в API полным, а на экране остаётся scheme://host/path; неизвестный ключ
    строки сохраняется."""
    panel = PANEL.read_text(encoding="utf-8")
    node = shutil.which("node")
    assert node, "нет node — DOM-поля панели проверить нечем"
    ru = json.loads((KIT / "cockpit/i18n/ru.json").read_text(encoding="utf-8"))
    code = r"""
class FakeNode {
  constructor(tag){ this.tag = tag; this.attrs = {}; this.kids = []; this.className = ""; this.nodeType = 1; this._text = ""; }
  setAttribute(k, v){ this.attrs[k] = String(v); if (k === "class") this.className = String(v); }
  addEventListener(){}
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

const OLD = `web:
  depth: 3
  max_pages: 60
  other_domains: false
  pages:
    - url: https://example.org/root?token=SECRET
      trusted: true
      feed: true
      custom_key: keep-me
`;
const old = webParseConfig(OLD);
const p = old.pages[0];
const plain = webParseConfig(`web:
  depth: 3
  max_pages: 60
  pages:
    - url: https://example.org/plain
      trusted: true
`);
const NEW = `web:
  schema: 2
  max_pages: 900
  max_assets: 4000
  max_total_mb: 1000
  max_minutes: 90
  max_requests: 400
  max_disk_mb: 8000
  source_max_disk_mb: 7000
  max_memory_mb: 512
  allow_proxy: true
  pages:
    - url: https://example.org/a
      trusted: false
      depth: 1
      width: 5
      domain: any
      feed: true
      max_pages: 10
      max_assets: 20
      max_total_mb: 30
      max_disk_mb: 40
      max_minutes: 50
      custom_key: keep-me-2
`;
const fresh = webParseConfig(NEW);
const fp = fresh.pages[0];
const payload = webSetupPayload(old.pages, old.globals, {schema: true});
const payload2 = webSetupPayload(fresh.pages, fresh.globals, {schema: true});
const bad = webNewPage();
Object.assign(bad, {url: "https://example.org/x", depth: "-1", width: "1000",
  domain: "nope", max_pages: "abc", max_memory_mb: "2048"});
const dupA = webNewPage(), dupB = webNewPage();
dupA.url = "https://example.org/same?x=1";
dupB.url = "https://example.org/same?y=2";
const empty = webNewPage();
const emptySlugs = webSlugPlan([webNewPage(), webNewPage()]);
const noUser = webNewPage();
noUser.url = "https://example.org/x";
noUser._urlError = "url";
const invalid = webValidate([bad], {max_pages: "1000", max_assets: "5000",
  max_total_mb: "2048", max_minutes: "120", max_requests: "5000",
  max_disk_mb: "16384", source_max_disk_mb: "16384",
  max_memory_mb: "2048", allow_proxy: false});
const dup = webValidate([dupA, dupB], old.globals);
const row = webRow(Object.assign(webNewPage(), {url: "https://example.org/wiki/page.html",
  depth: "2", width: "3"}), 0, {collision: true, notes: []});
const rowBad = webRow(Object.assign(webNewPage(), {url: "https://example.org/x", width: "1000"}), 1, {notes: []});
const globals = webGlobalsRow(old.globals, {hasProxy: true});
const globalsOff = webGlobalsRow(old.globals, {hasProxy: false});
const walk = function*(n){ yield n; for (const k of n.kids || []) if (k && k.tag) yield* walk(k); };
function fieldsOf(root){
  const out = {};
  for (const n of walk(root)) if (n.attrs && n.attrs["data-field"]){
    out[n.attrs["data-field"]] = {value: n.attrs.value, checked: n.attrs.checked,
      disabled: n.attrs.disabled, options: (n.kids || []).filter(k => k.tag === "option").map(k => k.attrs.value)};
  }
  return out;
}
const selected = [...walk(row)].filter(n => n.tag === "option" && n.attrs.selected !== undefined).map(n => n.attrs.value);
console.log(JSON.stringify({
  old: {legacy: old.legacy, depth: p.depth, width: p.width, domain: p.domain, feed: p.feed,
        url: p.url, full: !!p.full, max_pages: p.max_pages, unknown: p._unknown.custom_key,
        globals: old.globals, options: webOptionsRow(p)},
  fresh: {legacy: fresh.legacy, depth: fp.depth, width: fp.width, domain: fp.domain, feed: fp.feed,
          unknown: fp._unknown.custom_key, globals: fresh.globals},
  payload: payload, payload2: payload2,
  need: {plain: webNeedsSchema(plain, plain.pages),
         changed: webNeedsSchema(plain, [{...plain.pages[0], _touched: true}]),
         secret: webNeedsSchema(old, old.pages), fresh: webNeedsSchema(fresh, fresh.pages)},
  empty: {ok: webValidate([empty], old.globals).ok,
          fields: webValidate([empty], old.globals).rows[0].errors.map(e => e.field),
          collision: emptySlugs.some(s => s.collision),
          noUser: webValidate([noUser], old.globals).rows[0].errors.map(e => e.field)},
  redact: webRedact("https://user:pass@Example.org:443/a/b?x=1#f"),
  full: webFullUrl("https://example.org/a?x=1#frag"),
  urlErr: webUrlError("https://user:pass@example.org/a"),
  slug: [webSlug("https://example.org/Foo.html"), webSlug("https://example.org/_files"),
         webSlug("https://example.org/a/CONIN$")],
  tree: webTree("2", "3"),
  invalid: {ok: invalid.ok, fields: invalid.rows[0].errors.map(e => e.field),
            globals: invalid.globals.map(e => e.field)},
  dup: {ok: dup.ok, codes: dup.rows.flatMap(r => r.errors.map(e => e.code))},
  row: {text: row.textContent, fields: fieldsOf(row), selected,
        globals: fieldsOf(globals), globalsOff: fieldsOf(globalsOff), badText: rowBad.textContent}
}));
"""
    script = (code.replace("@EL@", _cut(panel, "const el = (tag, attrs={}, ...kids)=>{", "\n};\n"))
              .replace("@T@", _cut(panel, "function t(key, vars){", "\n}\n"))
              .replace("@WEB@", _cut(panel, "const WEB_PAGE_KEYS = ",
                                     "/* ======================= /web-настройки ======================= */"))
              .replace("@CAT@", json.dumps(ru, ensure_ascii=False)))
    src = tmp / "web-depth.js"
    src.write_text(script, encoding="utf-8")
    cp = subprocess.run([node, str(src)], capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=60)
    assert cp.returncode == 0 and cp.stdout.strip(), (cp.stderr or cp.stdout)[:2000]
    out = json.loads(cp.stdout.strip().splitlines()[-1])

    old = out["old"]
    assert old["legacy"] is True and old["depth"] == "2" and old["width"] == "60", old
    assert old["domain"] == "same_origin" and old["feed"] is True and old["max_pages"] == "60", old
    assert old["url"] == "https://example.org/root" and old["full"] is True, old
    assert old["unknown"] == "keep-me" and old["options"]["custom_key"] == "keep-me", old
    assert out["payload"]["web_pages"][0]["url"].endswith("?token=SECRET"), out["payload"]
    assert out["payload"]["web_page_options"]["https://example.org/root"]["depth"] == 2, out["payload"]
    assert out["payload"]["web_page_options"]["https://example.org/root"]["max_pages"] == 60, out["payload"]
    assert out["payload"]["web_schema"] == "2" and out["payload"]["web_max_pages"] == "1000", out["payload"]
    assert out["payload"]["web_max_disk_mb"] == "16384" and out["payload"]["web_source_max_disk_mb"] == "16384", out
    assert out["need"] == {"plain": False, "changed": True, "secret": False, "fresh": False}, out["need"]
    assert out["empty"] == {"ok": False, "fields": ["url"], "collision": False,
                            "noUser": ["url"]}, out["empty"]

    fresh = out["fresh"]
    assert fresh["legacy"] is False and fresh["depth"] == "1" and fresh["width"] == "5", fresh
    assert fresh["domain"] == "any" and fresh["feed"] is True and fresh["unknown"] == "keep-me-2", fresh
    assert fresh["globals"]["max_pages"] == "900" and fresh["globals"]["allow_proxy"] is True, fresh
    assert out["payload2"]["web_page_options"]["https://example.org/a"]["custom_key"] == "keep-me-2", out["payload2"]
    assert out["redact"] == "https://example.org/a/b" and out["urlErr"] == "url", out
    assert out["full"] == "https://example.org/a?x=1", out["full"]
    assert out["slug"] == ["Foo", "p-_files", "CONIN$_"], out["slug"]
    assert out["tree"] == 7, out["tree"]
    assert out["invalid"]["ok"] is False, out["invalid"]
    assert {"depth", "width", "domain", "max_pages"}.issubset(set(out["invalid"]["fields"])), out["invalid"]
    assert out["invalid"]["globals"] == ["max_memory_mb"], out["invalid"]
    assert out["dup"]["ok"] is False and out["dup"]["codes"] == ["dup", "dup"], out["dup"]

    row = out["row"]
    for field in ("web-url", "web-trusted", "web-depth", "web-width", "web-domain", "web-feed",
                  "web-max_pages", "web-max_assets", "web-max_total_mb", "web-max_disk_mb", "web-max_minutes"):
        assert field in row["fields"], (field, row["fields"])
    assert row["fields"]["web-domain"]["options"] == ["same_origin", "registrable", "any"], row["fields"]
    assert row["selected"] == ["registrable"], row["selected"]
    assert "1 + 3 × 2" in row["text"] or "1 + 3 × 2" in row["text"].replace("7 страниц: ", ""), row["text"]
    assert "папка: page" in row["text"] and "имя занято" in row["text"], row["text"]
    for field in ("web-max_pages", "web-max_assets", "web-max_total_mb", "web-max_minutes",
                  "web-max_requests", "web-max_disk_mb", "web-source_max_disk_mb", "web-max_memory_mb",
                  "web-allow-proxy"):
        assert field in row["globals"], (field, row["globals"])
    assert row["globals"]["web-max_memory_mb"]["value"] == "512", row["globals"]
    assert row["globals"]["web-max_memory_mb"].get("disabled") == "", row["globals"]
    assert row["globals"]["web-allow-proxy"].get("disabled") is None, row["globals"]
    assert row["globalsOff"]["web-allow-proxy"].get("disabled") == "", row["globalsOff"]
    assert "от 0 до 999" in row["badText"], row["badText"]

"""Проверки движка Aurora, часть 288: глубина web по RFC 0019 (ядро B1).

Здесь дерево `site`, ширина на уровень, PSL-границы, имена из URL, вложения и
общие `_files`, роботы, редакция URL и FOREIGN. Сеть не нужна: транспорт
подменяется, но проходит через тот же `_fetch_page`/`_call_get`, что и прогон.
"""
from __future__ import annotations

import contextlib
import importlib
import io
import json
import os
import sys
from pathlib import Path
from urllib.parse import urlsplit

from harness import SCRIPTS, test  # noqa: F401


def _w():
    if str(SCRIPTS) not in sys.path:
        sys.path.insert(0, str(SCRIPTS))
    return importlib.import_module("web_export")


def _html(title: str, body: str) -> bytes:
    return (f"<html><head><title>{title}</title></head><body><main>{body}</main>"
            "</body></html>").encode("utf-8")


def _page_links(*hrefs: str, text: str = "Текст страницы достаточно длинный.") -> bytes:
    return _html("Страница", f"<p>{text}</p>" + "".join(
        f'<a href="{h}">Ссылка {i}</a>' for i, h in enumerate(hrefs)))


def _run(tmp: Path, cfg: str, routes, argv=("--apply",)):
    """Прогон `web_export.main()` с подменённым транспортом; возвращает (rc, out, stdout)."""
    W = _w()
    proj = tmp / "p"
    (proj / ".aurora").mkdir(parents=True, exist_ok=True)
    (proj / "aurora.config.yaml").write_text(cfg, encoding="utf-8")
    out = proj / "Sources" / "Web"

    def fake_get(url, token="", timeout=0, headers=None, meta=None, **kw):
        if meta is not None:
            meta.update(final_url=url, _bytes=0, _status="ok", _http_status=200,
                        content_type="text/html; charset=utf-8")
        if url.endswith("/robots.txt"):
            return b"User-agent: *\nAllow: /\n", "", ""
        route = routes.get(url)
        if route is None:
            if meta is not None:
                meta.update(_status="error", _reason="http_404", _http_status=404)
            return b"", "", "HTTP 404"
        etag = ""
        if isinstance(route, tuple):
            route, etag = route
        if etag and headers and headers.get("If-None-Match") == etag:
            if meta is not None:
                meta.update(_status="ok", _http_status=304)
            return b"", "", W.NOT_MODIFIED
        data = route if isinstance(route, bytes) else route.encode("utf-8")
        if meta is not None:
            meta["_bytes"] = len(data)
            if etag:
                meta["etag"] = etag
            if url.lower().endswith((".pdf", ".docx", ".txt")):
                meta["content_type"] = "application/pdf" if url.endswith(".pdf") else \
                    "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
        return data, "utf-8", ""

    old_get, old_private, old_cwd, old_argv = W._get, W.ALLOW_PRIVATE, os.getcwd(), sys.argv
    W._get, W.ALLOW_PRIVATE = fake_get, ["site.example"]
    sys.argv = ["web_export.py", "--out", str(out), *argv]
    os.chdir(proj)
    buf = io.StringIO()
    try:
        with contextlib.redirect_stdout(buf):
            rc = W.main()
    finally:
        os.chdir(old_cwd)
        W._get, W.ALLOW_PRIVATE, sys.argv = old_get, old_private, old_argv
    return rc, out, buf.getvalue()


def _cfg(depth: int, width: int, *, url: str = "https://site.example/",
         domain: str = "same_origin", extra: str = "") -> str:
    return ("web:\n  schema: 2\n  pages:\n"
            f"    - url: {url}\n      trusted: true\n      depth: {depth}\n"
            f"      width: {width}\n      domain: {domain}\n{extra}")


def _indexes(out: Path) -> list:
    return sorted(p for p in out.rglob("index.md") if "_files" not in p.parts)


@test
def test_web_depth_zero_one_n(tmp: Path):
    """AC-1: глубина 0/1/2 и ширина 3 дают 1/4/7 страниц; 999 упирается в max_pages."""
    routes = {"https://site.example/": _page_links("/a1", "/a2", "/a3")}
    for i in range(1, 4):
        routes[f"https://site.example/a{i}"] = _page_links(
            f"/b{i}1", f"/b{i}2", f"/b{i}3")
        for j in range(1, 4):
            routes[f"https://site.example/b{i}{j}"] = _page_links(
                f"/c{i}{j}1", f"/c{i}{j}2", f"/c{i}{j}3")
            for k in range(1, 4):
                routes[f"https://site.example/c{i}{j}{k}"] = _page_links()
    for depth, expect in ((0, 1), (1, 4), (2, 7)):
        rc, out, text = _run(tmp / f"d{depth}", _cfg(depth, 3), routes)
        assert rc == 0, text
        assert len(_indexes(out)) == expect, (depth, len(_indexes(out)), text)
    # 999 при трёх ссылках на уровень не бесконечен: уровней всего три в фикстуре
    rc, out, text = _run(tmp / "d999", _cfg(999, 3), routes)
    assert rc in (0, 1) and len(_indexes(out)) == 10, (len(_indexes(out)), text)


@test
def test_web_width_per_level(tmp: Path):
    """AC-2: ширина 0/1/3 и 404 не занимает место успешно записанной страницы."""
    routes = {"https://site.example/": _page_links("/bad", "/ok1", "/ok2", "/ok3")}
    routes["https://site.example/ok1"] = _page_links("/ok1/a", "/ok1/b")
    routes["https://site.example/ok2"] = _page_links("/ok2/a")
    routes["https://site.example/ok3"] = _page_links("/ok3/a")
    for path in ("/ok1/a", "/ok1/b", "/ok2/a", "/ok3/a"):
        routes["https://site.example" + path] = _page_links()
    for w, expect in ((0, 1), (1, 3), (3, 7)):
        rc, out, text = _run(tmp / f"w{w}", _cfg(2, w), routes)
        assert rc in (0, 1), text
        n = len(_indexes(out))
        assert n == expect, (w, n, expect, text)


@test
def test_web_domain_boundary(tmp: Path):
    """AC-3: PSL знает обе секции, публичный суффикс не наследует доверие вниз."""
    W = _w()
    AC = importlib.import_module("aurora_common")
    assert AC.registrable_domain("a.co.uk") == "a.co.uk"
    assert AC.registrable_domain("b.a.co.uk") == "a.co.uk"
    assert AC.registrable_domain("a.github.io") == "a.github.io"
    assert AC.registrable_domain("b.github.io") == "b.github.io"
    assert AC.is_public_suffix("github.io") and not AC.is_public_suffix("a.github.io")
    policy = W._domain_policy("https://a.github.io/", "registrable")
    assert policy("a.github.io", 443) and not policy("b.github.io", 443)
    same = W._domain_policy("https://site.example/", "same_origin")
    assert same("site.example", 443) and not same("other.example", 443)


@test
def test_web_tree_layout(tmp: Path):
    """AC-4: вложения лежат в `_files` страницы, общие — в корневом; CSS/HTML не качаются."""
    routes = {
        "https://site.example/": _html(
            "Главная",
            '<p>Текст.</p><a href="/a">A</a>'
            '<a href="/shared.pdf">Общий документ</a>'
            '<link rel="stylesheet" href="/style.css">'
            '<img src="/pic.png" alt="Картинка">'),
        "https://site.example/a": _html(
            "Вторая", '<p>Ещё текст.</p><a href="/shared.pdf">Тот же документ</a>'
                      '<a href="/page.html">HTML</a>'),
        "https://site.example/shared.pdf": b"%PDF-1.4 clean",
        "https://site.example/pic.png": b"\x89PNG\r\n",
    }
    rc, out, text = _run(tmp, _cfg(1, 3), routes)
    assert rc == 0, text
    pages = _indexes(out)
    assert len(pages) == 2, text
    man = json.loads((out / "_files" / "manifest.json").read_text())
    assert man["shared"] is True and any(v.get("stored") == "shared"
                                         for v in man["assets"].values()), man
    root_page = (out / "site.example" / "index.md").read_text(encoding="utf-8")
    assert "../../_files/" in root_page or "../_files/" in root_page, root_page
    assert "style.css" not in text and "page.html" not in text
    assert not list(out.rglob("*.css")) and not list(out.rglob("*.html"))


@test
def test_web_slug_names(tmp: Path):
    """AC-6: слаг из пути, без query/фрагмента, NFC, Cf, 80 знаков и безопасные имена."""
    W = _w()
    assert W.slug_from_url("https://e.example/docs/prikaz.html?x=1#f") == "prikaz"
    assert W.slug_from_url("https://e.example/") == "e.example"
    assert W.slug_from_url("https://e.example/_files") == "p-_files"
    assert W.slug_from_url("https://e.example/CON") == "CON_"
    assert W.slug_from_url("https://e.example/CONIN$") == "CONIN$_"
    long = W.slug_from_url("https://e.example/" + "я" * 200)
    assert len(long) <= 80, len(long)
    nfd = "https://e.example/Cafe\u0301"
    assert W.slug_from_url(nfd) == W.slug_from_url("https://e.example/Café")
    assert "\u200b" not in W.slug_from_url("https://e.example/a\u200bb")
    a = W.slug_from_url("https://e.example/Foo")
    assert a and a != W.slug_from_url("https://e.example/foo")


@test
def test_web_robots(tmp: Path):
    """AC-12: longest match, Allow на равенстве, `*`/`$`, Crawl-delay, UA и пустой файл."""
    W = _w()
    groups = W.parse_robots(
        "User-agent: *\nDisallow: /private\nAllow: /private/open$\nCrawl-delay: 7\n")
    assert W.robots_allows(groups, "/private/x")[0] is False
    assert W.robots_allows(groups, "/private/open")[0] is True
    assert W.robots_allows(groups, "/other")[0] is True
    assert W.robots_allows(groups, "/private/open")[1] == 7
    own = W.parse_robots("User-agent: AuroraStudio\nDisallow: /\n")
    assert W.robots_allows(own, "/x")[0] is False
    assert W.robots_allows(W.parse_robots(""), "/x")[0] is True


@test
def test_web_url_and_seed(tmp: Path):
    """AC-17: query живёт только хешем; полный адрес берётся из кэша seed, иначе отказ."""
    W = _w()
    assert W.normalize_url("https://e.example/a?x=1#f") == "https://e.example/a?x=1"
    assert W.redact_url("https://e.example/a?x=1") == "https://e.example/a"
    assert "TOPSECRET" not in W.redact_url("https://e.example/a?token=TOPSECRET")
    key = b"k" * 32
    assert len(W.query_sha256("https://e.example/a?x=1", key)) == 64
    assert W.query_sha256("https://e.example/a?x=1", key) != \
        W.query_sha256("https://e.example/a?x=2", key)
    W.SEEDS_CACHE = str(tmp / "seeds.json")
    W.QUERY_KEY = str(tmp / "key")
    (tmp / "key").write_bytes(key)
    assert W.resolve_seed("https://e.example/a", "", key, {}) == "https://e.example/a"
    assert W.resolve_seed("https://e.example/a", "abc", key, {}) == ""


@test
def test_web_foreign_and_read_paths(tmp: Path):
    """AC-18: FOREIGN в папке страницы блокирует prune и называется в отчёте."""
    routes = {"https://site.example/": _page_links("/child")}
    routes["https://site.example/child"] = _page_links()
    rc, out, text = _run(tmp, _cfg(1, 1), routes)
    assert rc == 0, text
    foreign = out / "site.example" / "чужое.txt"
    foreign.write_text("не трогать", encoding="utf-8")
    rc2, _out, text2 = _run(tmp, _cfg(1, 1), routes, argv=("--apply", "--prune"))
    assert rc2 == 1 and "FOREIGN" in text2 and foreign.exists(), text2

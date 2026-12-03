"""Проверки движка Aurora, часть 288: глубина web по RFC 0019 (ядро B1).

Здесь дерево `site`, ширина на уровень, PSL-границы, имена из URL, вложения и
общие `_files`, роботы, редакция URL и FOREIGN. Сеть не нужна: транспорт
подменяется, но проходит через тот же `_fetch_page`/`_call_get`, что и прогон.
"""
from __future__ import annotations

import contextlib
import errno
from email.message import Message
import importlib
import io
import json
import os
import subprocess
import sys
from pathlib import Path
from unittest.mock import patch

from harness import SCRIPTS, test


def _w():
    if str(SCRIPTS) not in sys.path:
        sys.path.insert(0, str(SCRIPTS))
    return importlib.import_module("web_export")


def _html(title: str, body: str) -> bytes:
    return (f"<html><head><title>{title}</title></head><body><main>{body}</main>"
            "</body></html>").encode()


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


def _disk_fixture(tmp):
    seed = "https://site.example/"
    cfg = _cfg(0, 0)
    rc, out, text = _run(tmp, cfg, {seed: _page_links("/old.jpg"), seed + "old.jpg": b"old"})
    assert rc == 0, text
    index, = _indexes(out)
    (index.parent / "foreign.txt").write_bytes(b"foreign")
    return seed, cfg, index.parent


def _bundle(folder):
    return {p.relative_to(folder): p.read_bytes() for p in folder.rglob("*") if p.is_file()}


def _check_web_disk_stop(tmp, *, source):
    W = _w()
    seed, _, folder = _disk_fixture(tmp / "measure")
    before = _bundle(folder)
    initial = sum(len(data) for name, data in before.items() if name.name != "foreign.txt")
    page = _page_links("/new.jpg")
    huge = b"a" * (1024**2 + 1)
    rc, _, text = _run(tmp / "measure", _cfg(0, 0), {seed: page, seed + "new.jpg": huge})
    assert rc == 0 and "Stop:" not in text, text
    after = _bundle(folder)
    title, body, _, _ = W.to_markdown(page.decode(), seed)
    head, _ = W.file_head(str(folder / "index.md"))
    # Incomplete uses the same header but a pending hash and the page before local links.
    rec = {"id": W.page_id(seed), "url": seed, "requested_url": seed, "seed": seed,
           "title": title, "trusted": True, "feed": False,
           "status": "incomplete", "content_sha256": "pending"}
    assert W.head_scalar(head, "status") == "complete", head
    overhead = initial + len(after[Path("index.md")]) + len(after[Path("_files/manifest.json")])
    overhead += len(W.page_text(rec, body, []).encode())
    # The serialized decimal size is part of the manifest, and has the same width here.
    exact = 1024**2 - overhead
    assert len(str(exact)) == len(str(len(huge))), (exact, overhead)
    extra = "      max_disk_mb: 1\n  max_disk_mb: 0\n" if source else (
        "      max_disk_mb: 0\n  max_disk_mb: 1\n")
    cfg = _cfg(0, 0, url="https://SITE.example:443/" if source else seed, extra=extra)
    opts = W.web_config(cfg)
    assert opts["pages"][0]["limits"]["max_disk_mb"] == int(source)
    assert opts["run"]["max_disk_mb"] == int(not source)
    for more in (1, 0):
        project = tmp / str(more)
        _, _, target = _disk_fixture(project)
        _disk_unknown_length(project, cfg, target, page, exact + more, stop=bool(more))


def _disk_unknown_length(tmp, cfg, target, page, size, *, stop):
    W = _w()
    before = _bundle(target)
    origin = "https://site.example/"
    asset = origin + "new.jpg"
    calls = []
    original = W._call_get
    replace = os.replace
    mutations = []

    class Stream(io.BytesIO):
        headers = Message()

    def response(url, *args, **kwargs):
        if url != asset:
            return original(url, *args, **kwargs)
        calls.append(url)
        raw = W._read_body(Stream(b"a" * size), kwargs["max_bytes"], W._now() + 10)
        kwargs["meta"].update(_bytes=len(raw), content_type="text/html; charset=utf-8")
        return raw, "", ""

    def observe(src, dst):
        if target.resolve() in Path(dst).parents:
            mutations.append(dst)
        return replace(src, dst)

    with patch.object(W, "_call_get", response), patch.object(os, "replace", observe):
        rc, out, text = _run(tmp, cfg, {origin: page})
    assert rc == 0 and calls == [asset], (calls, text)
    assert text.count("Stop: disk-budget") == int(stop), text
    report = (out / "update_log.md").read_text(encoding="utf-8")
    assert report.count("**Stop:** disk-budget") == int(stop), report
    after = _bundle(target)
    assert after[Path("foreign.txt")] == b"foreign"
    if stop:
        assert before == after and not mutations
    else:
        assert mutations and any(len(data) == size for data in after.values()), after.keys()
    assert not list(out.rglob("*.part")) and not list(out.glob(".web-stage-*"))


@test
def test_web_disk_source_stop(tmp):
    _check_web_disk_stop(tmp, source=True)


@test
def test_web_disk_run_stop(tmp):
    _check_web_disk_stop(tmp, source=False)


@test
def test_web_disk_publication_order(tmp):
    W = _w()
    seed, cfg, folder = _disk_fixture(tmp)
    limits = W.web_config(cfg)
    assert limits["run"]["max_disk_mb"] == limits["pages"][0]["limits"]["max_disk_mb"] == 16384
    folder = folder.resolve()
    replace, installed, reserved = os.replace, [], set()
    link = os.link

    def reserve(src, dst):
        result = link(src, dst)
        if folder in Path(src).parents:
            assert os.path.samefile(src, dst) and Path(dst).stat().st_dev == folder.stat().st_dev
            reserved.add(Path(src).name)
        return result

    def observe(src, dst):
        target = Path(dst)
        if folder in target.parents:
            assert reserved == {"index.md", "manifest.json"}
            installed.append(next((ln for ln in Path(src).read_text().splitlines()
                                   if ln.startswith("status: ")), "index.md")
                             if target.name == "index.md" else target.suffix)
        return replace(src, dst)

    with patch.object(os, "replace", observe), patch.object(os, "link", reserve):
        rc, _, text = _run(tmp, cfg, {seed: _page_links("/new.jpg"), seed + "new.jpg": b"new"})
    assert rc == 0 and installed == ["status: incomplete", ".jpg", ".json", "status: complete"], (text, installed)
    assert (folder / "foreign.txt").read_bytes() == b"foreign"


def _disk_fault(tmp, fault, *, after_replace, final=False):
    W = _w()
    seed, cfg, folder = _disk_fixture(tmp)
    names = ("one.jpg", "two.jpg", "three.jpg")
    routes = {seed: _page_links(*(f"/{name}" for name in names)),
              **{seed + name: name.encode() for name in names}}
    before = _bundle(folder)
    log = folder.parent / "update_log.md"
    prev_log = log.read_bytes()
    replace, installed = os.replace, []

    def refuse(src, dst):
        hit = False
        if Path(dst).suffix == ".jpg" and Path(src).name.startswith("asset-"):
            installed.append(dst)
            hit = not final and len(installed) == 2
        if hit or (final and Path(src).name == "complete.md"):
            if after_replace:
                replace(src, dst)
            raise fault
        return replace(src, dst)

    with patch.object(os, "replace", refuse), patch.object(W, "share_assets", wraps=W.share_assets) as share:
        rc, out, text = _run(tmp, cfg, routes, argv=("--apply", "--prune"))
    assert len(installed) == (3 if final else 2) and not share.called, (installed, text)
    assert _bundle(folder) == before, (rc, text)
    assert log.read_bytes() == prev_log
    assert not list(out.rglob("*.part")) and not list(out.glob(".web-stage-*"))
    cursor = tmp / "p" / ".aurora/state/web_cursor.json"
    if isinstance(fault, KeyboardInterrupt):
        assert json.loads(cursor.read_text()) == {"next_seed": 0, "interrupted": True}
    retry_rc, _, retry_text = _run(tmp, cfg, routes)
    assert retry_rc == 0, retry_text
    if isinstance(fault, KeyboardInterrupt):
        assert "повтор незавершённого прогона" in retry_text
        assert "interrupted" not in json.loads(cursor.read_text())
    assets = json.loads((folder / "_files/manifest.json").read_text())["assets"]
    assert {row["url"] for row in assets.values()} == {seed + name for name in names}
    for name, row in assets.items():
        data = (folder / "_files" / name).read_bytes()
        assert row["bytes"] == len(data) and row["sha256"] == W._sha256_bytes(data)
    assert (folder / "foreign.txt").read_bytes() == before[Path("foreign.txt")]
    assert not list(out.rglob("*.part")) and not list(out.glob(".web-stage-*"))
    return rc, text


@test
def test_web_disk_enospc(tmp):
    rc, text = _disk_fault(tmp, OSError(errno.ENOSPC, "synthetic ENOSPC"), after_replace=False)
    assert rc == 2 and "Stop: disk-budget" not in text, text


@test
def test_web_disk_sigint_after_replace(tmp):
    rc, text = _disk_fault(tmp, KeyboardInterrupt(), after_replace=True)
    assert rc == 130 and "Stop:" not in text, text


@test
def test_web_disk_sigint_after_complete(tmp):
    rc, text = _disk_fault(tmp, KeyboardInterrupt(), after_replace=True, final=True)
    assert rc == 130 and "Stop:" not in text, text


@test
def test_web_disk_sigint_does_not_return_stop_code(tmp):
    W = _w()
    seed, cfg, folder = _disk_fixture(tmp)
    before = _bundle(folder.parent)

    def interrupted(run):
        run.stop = "run-requests"
        return 130

    with patch.object(W.TreeRun, "run", interrupted):
        rc, _, text = _run(tmp, cfg, {seed: _page_links()}, argv=("--apply", "--prune"))
    assert rc == 130 and "Stop:" not in text, text
    assert _bundle(folder.parent) == before


@test
def test_web_disk_failed_rollback_never_restores_complete(tmp):
    W = _w()
    seed, cfg, folder = _disk_fixture(tmp)
    old = _bundle(folder)
    replace, installed = os.replace, []
    routes = {seed: _page_links("/first.jpg", "/second.jpg"),
              seed + "first.jpg": b"first", seed + "second.jpg": b"second"}
    unlink = os.unlink

    def refuse_install(src, dst):
        if Path(src).name.startswith("asset-"):
            installed.append(str(dst))
            if len(installed) == 2:
                raise OSError(errno.ENOSPC, "synthetic ENOSPC")
        return replace(src, dst)

    def refuse_rollback(path, *args, **kwargs):
        if installed and str(path) == installed[0]:
            raise PermissionError("synthetic rollback refusal")
        return unlink(path, *args, **kwargs)

    with patch.object(os, "replace", refuse_install), patch.object(os, "unlink", refuse_rollback):
        rc, out, text = _run(tmp, cfg, routes)
    assert rc == 2 and len(installed) == 2, text
    head, _ = W.file_head(str(folder / "index.md"))
    assert W.head_scalar(head, "status") == "incomplete", head
    assert (folder / "foreign.txt").read_bytes() == old[Path("foreign.txt")]
    assert list(out.glob(".web-stage-*/backup-*"))
    retry_rc, _, retry_text = _run(tmp, cfg, routes)
    assert retry_rc == 2 and "требуется восстановление резерва" in retry_text, retry_text


@test
def test_web_disk_rejects_unignored_staging(tmp):
    seed, cfg, folder = _disk_fixture(tmp)
    project = tmp / "p"
    subprocess.run(["git", "init", "-q", str(project)], check=True)
    before = _bundle(folder)
    routes = {seed: _page_links("/new.jpg"), seed + "new.jpg": b"new"}
    rc, out, text = _run(tmp, cfg, routes)
    assert rc != 0 and _bundle(folder) == before, text
    assert not list(out.glob(".web-stage-*"))
    (project / ".gitignore").write_text("Sources/Web/.web-stage-*/\n", encoding="utf-8")
    rc, _, text = _run(tmp, cfg, routes)
    assert rc == 0 and _bundle(folder) != before, text
    assert not list(out.glob(".web-stage-*"))


@test
def test_web_disk_refuses_unverified_recovery(tmp):
    W = _w()
    seed, cfg, folder = _disk_fixture(tmp)
    root = folder.parent
    stage = root / ".web-stage-synthetic"
    stage.mkdir()
    (stage / "backup-0").write_bytes(b"reserve")
    before = _bundle(root)
    with patch.object(W, "load_query_key", side_effect=AssertionError("state accessed before reserve check")):
        rc, _, text = _run(tmp, cfg, {seed: _page_links()})
    assert rc == 2 and "требуется восстановление резерва" in text, text
    assert _bundle(root) == before


@test
def test_web_disk_shared_manifest_does_not_own_local_foreign(tmp):
    seed = "https://site.example/"
    page = _page_links("/same.jpg", "/a")
    routes = {seed: page, seed + "a": _page_links("/same.jpg"), seed + "same.jpg": b"shared"}
    rc, out, text = _run(tmp, _cfg(1, 1), routes)
    assert rc == 0, text
    folder = out / "site.example"
    full = folder / "_files/manifest.json"
    name, = json.loads(full.read_text())["assets"]
    foreign = full.parent / name
    assert not foreign.exists()
    foreign.write_bytes(b"local FOREIGN")
    before = _bundle(folder)
    rc, _, text = _run(tmp, _cfg(0, 0), routes)
    assert rc != 0 and _bundle(folder) == before, text
    assert (out / "_files" / name).read_bytes() == b"shared"


@test
def test_web_disk_shared_rename_never_copies_unbudgeted_bytes(tmp):
    W = _w()
    seed = "https://site.example/"
    cfg = _cfg(1, 1)
    routes = {seed: _page_links("/same.jpg", "/a"), seed + "a": _page_links("/same.jpg"),
              seed + "same.jpg": b"shared"}
    rc, out, text = _run(tmp, cfg, routes)
    assert rc == 0, text
    root_files = (out / "_files").resolve()
    replace = os.replace

    def refuse(src, dst):
        if Path(dst).parent == root_files and Path(dst).suffix == ".jpg":
            raise OSError(errno.EXDEV, "synthetic cross-device rename")
        return replace(src, dst)

    with patch.object(os, "replace", refuse), patch.object(W.shutil, "copy2", wraps=W.shutil.copy2) as copy:
        rc, _, text = _run(tmp, cfg, routes)
    assert rc == 0 and not copy.called, text
    assert len(list(out.rglob("*.jpg"))) >= 2
    assert not list(root_files.glob("*.keep"))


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

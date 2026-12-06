"""Проверки движка Aurora, часть 289: границы web-обхода по времени и объёму (PERF).

Здесь то, что измеряется секундами и мегабайтами: `registrable_domain` на миллионе
вызовов (PERF-001) и размер кэша страниц (PERF-002). Сети нет.
"""
from __future__ import annotations

import contextlib
import importlib
import io
import json
import os
import sys
import time
from unittest.mock import patch

from harness import SCRIPTS, test


def _mod(name: str):
    if str(SCRIPTS) not in sys.path:
        sys.path.insert(0, str(SCRIPTS))
    return importlib.import_module(name)


@test
def test_web_psl_million_calls_under_5s(tmp):
    """PERF-001: 1e6 `registrable_domain` на 1000 хостах ≤ 5 с CPU, парсинг PSL внутри замера.

    До правки канонизация хоста (NFC, нижний регистр, IDNA по меткам) шла вне LRU на
    каждый вызов и стоила дороже самого разбора PSL: на этом же замере 9,8 с. Порог 5 с
    взят с запасом на медленный CI.
    """
    ac = _mod("aurora_common")
    # Ленивое состояние чистим: разбор PSL обязан попасть в замер, как на первом
    # вызове после старта процесса, а не достаться прогретым от соседней проверки.
    ac._PSL = None
    ac._psl_lookup.cache_clear()
    ac._registrable.cache_clear()
    canon = getattr(ac, "_canon_cached", None)
    if canon is not None:
        canon.cache_clear()

    hosts = [f"host{i}.example.com" for i in range(1000)]
    t0 = time.process_time()
    for i in range(1_000_000):
        ac.registrable_domain(hosts[i % 1000])
    spent = time.process_time() - t0

    assert ac.psl_available(), "PSL не прочитан: замер ничего не измеряет"
    assert spent <= 5.0, f"1e6 вызовов registrable_domain за {spent:.2f} с (лимит 5 с)"
    # Кэш канонизации не должен менять смысл: IPv6 и IDN разбираются как раньше.
    assert ac.registrable_domain("[::1]") == "::1", "IPv6 сломан"
    assert ac.registrable_domain("Хост.РФ") == "xn--n1agdj.xn--p1ai", "IDN сломан"


@test
def test_web_psl_fast_path_keeps_host_validation(tmp):
    """PERF-N2: быстрый путь канонизации не принимает пустые и длинные метки.

    До правки `_canon_cached` возвращал любой ASCII-хост в нижнем регистре, и
    `registrable_domain("a..example.com")` давал `example.com`: граница домена
    становилась шире, чем у `canon_domain`, который на таком имени отказывает.
    """
    ac = _mod("aurora_common")
    ac._canon_cached.cache_clear()
    ac._registrable.cache_clear()
    for host in ("a..example.com", "..example.com", "a" * 64 + ".example.com"):
        assert ac.registrable_domain(host) == "", f"{host!r} принят как домен"
        try:
            ac._canon_cached(host)
        except ValueError:
            pass
        else:
            raise AssertionError(f"{host!r} прошёл быстрый путь канонизации")
    # Законные хосты быстрый путь по-прежнему отдаёт сам, без IDNA.
    ac._canon_cached.cache_clear()
    assert ac.registrable_domain("example.com") == "example.com"
    assert ac.registrable_domain("xn--e1afmkfd.xn--p1ai") == "xn--e1afmkfd.xn--p1ai"


def _run(tmp, cfg, routes, argv=("--apply",)):
    """Прогон `web_export.main()` с подменённым транспортом; cwd — проект внутри tmp."""
    W = _mod("web_export")
    proj = tmp / "p"
    (proj / ".aurora").mkdir(parents=True, exist_ok=True)
    (proj / "aurora.config.yaml").write_text(cfg, encoding="utf-8")
    out = proj / "Sources" / "Web"

    def fake_get(url, token="", timeout=0, headers=None, meta=None, **kw):
        operation = kw.get("context")
        if operation is not None:
            operation.check_url(url)
            operation.admit_send()
        if meta is not None:
            meta.update(final_url=url, _bytes=0, _status="ok", _http_status=200,
                        content_type="text/html; charset=utf-8")
        if url.endswith("/robots.txt"):
            data = b"User-agent: *\nAllow: /\n"
            if operation is not None:
                operation.count(len(data), *operation.budget.byte_room())
            if meta is not None:
                meta["content_type"] = "text/plain"
            return data, "", ""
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
        if operation is not None:
            operation.count(len(data), *operation.budget.byte_room())
        if meta is not None:
            meta["_bytes"] = len(data)
            if etag:
                meta["etag"] = etag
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


def _cfg(depth: int, width: int) -> str:
    return ("web:\n  schema: 2\n  pages:\n"
            "    - url: https://site.example/\n      trusted: true\n"
            f"      depth: {depth}\n      width: {width}\n      domain: same_origin\n")


def _page_with_links(n: int) -> bytes:
    body = "".join(f'<a href="/x{i}">Ссылка {i}</a>' for i in range(n))
    return ("<html><head><title>Страница</title></head><body><main><p>Текст</p>"
            f"{body}</main></body></html>").encode("utf-8")


@test
def test_web_cache_links_capped_at_2000(tmp):
    """PERF-002 (AC-2): страница с 10 000 ссылок оставляет в кэше ≤ 2000 и флаг усечения.

    До правки в кэш писался полный список, а `links_truncated` был константой `False`.
    Кэш перечитывается каждым прогоном целиком, поэтому на живом списке он разрастался
    до десятков мегабайт и тормозил старт.
    """
    rc, out, text = _run(tmp, _cfg(0, 0),
                         {"https://site.example/": _page_with_links(10_000)})
    assert rc == 0, text
    cache_file = tmp / "p" / ".aurora" / "cache" / "web_pages.json"
    data = json.loads(cache_file.read_text(encoding="utf-8"))
    pages = data["pages"]
    assert len(pages) == 1, sorted(pages)
    entry = next(iter(pages.values()))
    assert len(entry["links"]) <= 2000, f"в кэше {len(entry['links'])} ссылок (лимит 2000)"
    assert entry["links_truncated"] is True, "список усечён, а флага нет"
    assert cache_file.stat().st_size <= 100 * 1024 ** 2, "файл кэша больше 100 МБ"


@test
def test_web_cache_trimmed_to_byte_limit(tmp):
    """PERF-002 (AC-2): сверх байтового лимита кэш ужат, самые давние страницы сняты, вывод есть.

    Лимит подменён на 10 000 байт: гнать настоящие 100 МБ через диск проверка не
    обязана, а правило снятия проверяется то же самое.
    """
    W = _mod("web_export")
    proj = tmp / "proj"
    proj.mkdir()
    cwd = os.getcwd()
    os.chdir(proj)
    try:
        cache = {"version": 3, "seeds": {}, "pages": {}}
        for i in range(5):
            cache["pages"][f"https://site.example/p{i}"] = {
                "id": f"id{i}", "path": f"p{i}/index.md", "status": "complete",
                "at": f"2026-12-0{i + 1}", "links": [f"https://site.example/x{j}"
                                                    for j in range(100)],
                "links_truncated": False}
        with patch.object(W, "CACHE_MAX_BYTES", 10_000, create=True):
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                W.save_cache(cache)
            note = buf.getvalue()
        on_disk = json.loads((proj / ".aurora" / "cache" / "web_pages.json")
                             .read_text(encoding="utf-8"))
        size = (proj / ".aurora" / "cache" / "web_pages.json").stat().st_size
    finally:
        os.chdir(cwd)

    assert size <= 10_000, f"файл кэша {size} байт, лимит 10 000"
    assert len(on_disk["pages"]) < 5, "ни одна страница не снята"
    # Снимаются именно давние: самая свежая запись обязана пережить ужатие.
    assert "https://site.example/p4" in on_disk["pages"], "снята самая свежая страница"
    assert "снято" in note, f"нет предупреждения об ужатии: {note!r}"


@test
def test_web_cache_trim_is_linear(tmp):
    """PERF-N1: ужатие кэша не сериализует весь кэш на каждую снятую запись.

    До правки 2000 страниц по 50 ссылок и лимит 1 МБ ужимались 46.85 с и 1321
    полным `json.dumps`: каждая снятая запись заново сериализовала весь кэш.
    Проверка считает полные сериализации, их суммарные байты, время и сохранение
    порядка снятия (самые давние — первыми).
    """
    W = _mod("web_export")
    pages = {}
    for i in range(2000):
        pages[f"https://site.example/p{i:04d}"] = {
            "at": f"2026-01-{i:04d}",
            "links": [f"https://site.example/x{j}" + "y" * 60 for j in range(50)]}
    data = {"version": 3, "seeds": {}, "pages": pages}
    calls, dumped = [0], [0]
    real = json.dumps
    original = len(real(data, ensure_ascii=False))

    def counting(*args, **kwargs):
        text = real(*args, **kwargs)
        calls[0] += 1
        dumped[0] += len(text)
        return text

    started = time.perf_counter()
    with patch.object(W, "CACHE_MAX_BYTES", 1024 * 1024), \
            patch.object(json, "dumps", counting):
        dropped = W._clamp_cache(data)
    spent = time.perf_counter() - started
    size = len(real(data, ensure_ascii=False))
    assert dropped > 0, "кэш не ужат"
    assert size <= 1_048_576, f"кэш {size} байт, лимит 1 МБ"
    assert spent <= 5.0, f"ужатие {spent:.2f} с (лимит 5 с)"
    assert dumped[0] <= original * 2, (
        f"суммарно сериализовано {dumped[0]} байт при кэше {original} байт")
    assert "https://site.example/p1999" in pages, "снята самая свежая запись"
    assert "https://site.example/p0000" not in pages, "не снята самая давняя запись"


@test
def test_web_query_page_hits_its_cache_entry(tmp):
    """PERF-006: страница с query находит запись кэша по полному URL и отвечает 304.

    Ключ кэша строился из редактированного URL без query, а искался по полному:
    `?x=1` каждый прогон скачивался телом, и 304 не было.
    """
    root = ('<html><head><title>Корень</title></head><body><main><p>Корень</p>'
            '<a href="/doc?x=1">Документ</a></main></body></html>')
    v1 = ('<html><head><title>Документ</title></head><body><main>'
          '<p>Версия 1</p></main></body></html>')
    routes = {"https://site.example/": (root, "etag-root"),
              "https://site.example/doc?x=1": (v1, "etag-doc")}
    rc, out, text = _run(tmp, _cfg(1, 1), routes)
    assert rc == 0, text
    cache_path = tmp / "p" / ".aurora" / "cache" / "web_pages.json"
    cache = json.loads(cache_path.read_text(encoding="utf-8"))
    assert "https://site.example/doc?x=1" in cache["pages"], sorted(cache["pages"])
    doc = next(p for p in (out / "site.example").rglob("index.md")
               if "Версия 1" in p.read_text(encoding="utf-8"))

    # Сервер отдаёт тот же ETag с другим телом: правильный кэш обязан ответить 304.
    routes["https://site.example/doc?x=1"] = (v1.replace("Версия 1", "Версия 2"), "etag-doc")
    rc, out, text = _run(tmp, _cfg(1, 1), routes)
    assert rc == 0, text
    assert text.count("не менялась") == 2, text
    assert "Версия 1" in doc.read_text(encoding="utf-8"), "query-страницу скачали заново"


@test
def test_web_same_slug_siblings_get_distinct_dirs(tmp):
    """PERF-008: две ссылки с одним слагом в одном прогоне получают разные папки.

    `_siblings` перебирал все `by_id` на каждую новую страницу, но новые страницы
    в `by_id` не попадали: вторая ссылка `/two/doc` получала папку первой
    `/one/doc`, и запись падала на чужом `index.md`. Индекс детей чинит оба.
    """
    def page(text):
        return (f"<html><head><title>{text}</title></head><body><main><p>{text}</p>"
                "</main></body></html>")
    root = ('<html><head><title>Корень</title></head><body><main>'
            '<a href="/one/doc">Первый</a>'
            '<a href="/two/doc">Второй</a></main></body></html>')
    routes = {"https://site.example/": root,
              "https://site.example/one/doc": page("Первый документ"),
              "https://site.example/two/doc": page("Второй документ")}
    rc, out, text = _run(tmp, _cfg(1, 2), routes)
    assert rc == 0, text
    indexes = sorted((out / "site.example").rglob("index.md"))
    assert len(indexes) == 3, [str(p.relative_to(out)) for p in indexes]
    bodies = {p.parent.name: p.read_text(encoding="utf-8") for p in indexes}
    assert "Первый документ" in bodies["doc"], bodies
    assert "Второй документ" in next(v for k, v in bodies.items() if k != "doc"), bodies


@test
def test_web_verify_sets_byte_and_time_budgets(tmp):
    """PERF-007 (§4.6, AC-15): `--verify` не оставляет байты и время без предела.

    Сами два прогона идут минутами и требуют сети; проверяются пределы, которые
    выставляет гейт: 25 страниц, вложения, `max_total_mb or 2048`, `max_minutes or 120`.
    """
    W = _mod("web_export")
    opt = {"run": {"max_pages": 1000, "max_assets": 9000,
                   "max_total_mb": 0, "max_minutes": 0}}
    W._verify_limits(opt)
    assert opt["run"]["max_pages"] == 25, opt
    assert opt["run"]["max_assets"] == 5000, opt
    assert opt["run"]["max_total_mb"] == 2048, opt
    assert opt["run"]["max_minutes"] == 120, opt
    opt = {"run": {"max_pages": 1000, "max_assets": 100,
                   "max_total_mb": 10, "max_minutes": 5}}
    W._verify_limits(opt)
    assert (opt["run"]["max_assets"], opt["run"]["max_total_mb"],
            opt["run"]["max_minutes"]) == (100, 10, 5), opt


@test
def test_web_convert_skips_unchanged_asset(tmp):
    """PERF-003: повторный apply не хэширует и не перезаписывает неизменённое вложение.

    До правки `convert_documents` на каждом apply считал `file_hash` для каждого
    вложения до сравнения с расшифровкой и не смотрел в манифест страницы, где
    `sha256` уже лежит.
    """
    import hashlib

    import aurora_common as AC

    W = _mod("web_export")
    out = tmp / "Web"
    files = out / W.ASSET_DIR
    files.mkdir(parents=True)
    body = "Текст приказа, пункт 1.\n" * 30
    (files / "prikaz.txt").write_text(body, encoding="utf-8")
    sha = hashlib.sha256(body.encode("utf-8")).hexdigest()
    (files / "manifest.json").write_text(json.dumps(
        {"version": 2, "shared": False,
         "assets": {"prikaz.txt": {"url": "https://site.example/prikaz.txt",
                                   "sha256": sha, "stored": "copy"}}}), encoding="utf-8")

    def store(rel, text, src):
        full = out / rel
        full.parent.mkdir(parents=True, exist_ok=True)
        full.write_text(text, encoding="utf-8")

    hashed = []
    real_hash = AC.file_hash

    def counting_hash(path):
        hashed.append(str(path))
        return real_hash(path)

    with patch.object(AC, "file_hash", counting_hash):
        first = W.convert_documents(str(out), True, store=store)
        after_first = len(hashed)
        transcript = files / "prikaz.md"
        before = transcript.read_bytes()
        mtime = transcript.stat().st_mtime_ns
        second = W.convert_documents(str(out), True, store=store)
        after_second = len(hashed)

    assert first == 1, "первый apply не перевёл документ"
    assert second == 0, "неизменённый документ переведён повторно"
    assert after_second == after_first, (
        f"повторный apply хэшировал неизменённое: {after_second - after_first} вызовов")
    assert transcript.read_bytes() == before, "повторный apply изменил расшифровку"
    assert transcript.stat().st_mtime_ns == mtime, "повторный apply перезаписал расшифровку"

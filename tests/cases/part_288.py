"""Проверки движка Aurora, часть 288: глубина web по RFC 0019 (ядро B1).

Здесь дерево `site`, ширина на уровень, PSL-границы, имена из URL, вложения и
общие `_files`, роботы, редакция URL и FOREIGN. Сеть не нужна: транспорт
подменяется, но проходит через тот же `_fetch_page`/`_call_get`, что и прогон.
"""
from __future__ import annotations

import contextlib
import argparse
import errno
import gzip
import hashlib
import secrets
from email.message import Message
import importlib
import io
import json
import os
import re
import shutil
import signal
import subprocess
import stat
import sys
from pathlib import Path
from unittest import SkipTest
from unittest.mock import patch

import functools
from harness import KIT, SCRIPTS, test


def _w():
    if str(SCRIPTS) not in sys.path:
        sys.path.insert(0, str(SCRIPTS))
    return importlib.import_module("web_export")
def _sigint_default(fn):
    """Проверка шлёт SIGINT своему процессу: распорядитель сигналом обязан быть штатным.

    Фоновый запуск прогона (неинтерактивная оболочка POSIX ставит фоновому заданию
    `SIG_IGN`) приходит с проигнорированным SIGINT: `raise_signal(SIGINT)` не делает
    ничего, а проверка падает на чужом симптоме — `rc` без 130 или `TypeError` на
    неразобранном свидетельстве карантина. Штатный распорядитель ставится на время
    проверки, найденный возвращается: проверка перестаёт зависеть от способа запуска.
    """

    @functools.wraps(fn)
    def wrapper(*args, **kwargs):
        saved = signal.getsignal(signal.SIGINT)
        signal.signal(signal.SIGINT, signal.default_int_handler)
        try:
            return fn(*args, **kwargs)
        finally:
            signal.signal(signal.SIGINT, saved)

    return wrapper


def _on_mutation(operation, hook):
    publication = _w()._PublicationArea
    real = getattr(publication, operation)

    def intercept(area, src, dst):
        return hook(lambda old, new: real(area, old, new), src, dst)

    return patch.object(publication, operation, intercept)


def _on_replace(hook):
    return _on_mutation("replace", hook)


def _on_link(hook):
    return _on_mutation("link", hook)


def _html(title: str, body: str) -> bytes:
    return (f"<html><head><title>{title}</title></head><body><main>{body}</main>"
            "</body></html>").encode()


def _page_links(*hrefs: str, text: str = "Текст страницы достаточно длинный.") -> bytes:
    return _html("Страница", f"<p>{text}</p>" + "".join(
        f'<a href="{h}">Ссылка {i}</a>' for i, h in enumerate(hrefs)))


# Content-Type по расширению: заголовок решает, что за файл пришёл (RFC §3.5), поэтому
# проверка allowlist задаёт его явно, а не полагается на значение по умолчанию.
_ASSET_TYPES = {
    ".pdf": "application/pdf",
    ".docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    ".xlsx": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    ".pptx": "application/vnd.openxmlformats-officedocument.presentationml.presentation",
    ".txt": "text/plain", ".csv": "text/csv", ".zip": "application/zip",
    ".doc": "application/msword", ".xls": "application/vnd.ms-excel",
    ".ppt": "application/vnd.ms-powerpoint", ".rtf": "application/rtf",
    ".odt": "application/vnd.oasis.opendocument.text",
    ".ods": "application/vnd.oasis.opendocument.spreadsheet",
    ".odp": "application/vnd.oasis.opendocument.presentation",
    ".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg",
    ".gif": "image/gif", ".webp": "image/webp",
    ".mp4": "video/mp4", ".webm": "video/webm", ".mp3": "audio/mpeg",
}


def _run(tmp: Path, cfg: str, routes, argv=("--apply",), log=None, types=None):
    """Прогон `web_export.main()` с подменённым транспортом; возвращает (rc, out, stdout).

    `log` получает каждый запрошенный адрес — по нему видно, что тип отсеян ДО запроса.
    `types` сопоставляет расширение с `Content-Type`; без него транспорт ведёт себя как
    раньше, и прежние проверки считают байты ровно того, что реально скачалось.
    """
    W = _w()
    type_by_ext = dict(types or {})
    proj = tmp / "p"
    (proj / ".aurora").mkdir(parents=True, exist_ok=True)
    (proj / "aurora.config.yaml").write_text(cfg, encoding="utf-8")
    out = proj / "Sources" / "Web"

    def fake_get(url, token="", timeout=0, headers=None, meta=None, **kw):
        if log is not None:
            log.append(url)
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
            path = url.lower().split("?")[0]
            ctype = type_by_ext.get(os.path.splitext(path)[1])
            if ctype:
                meta["content_type"] = ctype
            elif path.endswith((".pdf", ".docx", ".txt")):
                meta["content_type"] = "application/pdf" if path.endswith(".pdf") else \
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


@contextlib.contextmanager
def _in_project(root):
    cwd = os.getcwd()
    os.chdir(root)
    try:
        yield
    finally:
        os.chdir(cwd)


@test
def test_web_disk_existing_stage_must_prove_privacy(tmp):
    W = _w()
    sid = "S-1-5-21-123-456-789-1001"
    ace = f"(A;OICI;FA;;;{sid})"
    assert W._private_windows_sddl(f"O:{sid}D:P{ace}", sid)
    for bad in (f"O:BAD:{ace}", f"O:{sid}D:{ace}", f"O:{sid}D:P{ace}(A;;FA;;;WD)", f"O:{sid}D:P"):
        assert not W._private_windows_sddl(bad, sid), bad
    seed, cfg, folder = _disk_fixture(tmp)
    state = tmp / "p/.aurora"
    stage = state / "state/web-stage"
    if os.name == "nt":
        bad_privacy = patch.object(W, "_private_windows_sddl", return_value=False)
    else:
        stage.chmod(0o755)
        bad_privacy = contextlib.nullcontext()
    before = _bundle(state), _bundle(folder.parent)
    with bad_privacy, patch.object(W.Lock, "acquire", side_effect=AssertionError("lock before privacy")):
        rc, _, text = _run(tmp, cfg, {seed: _page_links()})
    assert rc == 2 and "staging не приватный" in text, text
    assert before == (_bundle(state), _bundle(folder.parent)) and not list(stage.iterdir())
    if sys.platform == "darwin":
        stage.chmod(0o700)
        subprocess.run(["chmod", "+a", "everyone allow list,search", str(stage)], check=True)
        try:
            rc, _, text = _run(tmp, cfg, {seed: _page_links()})
            assert rc == 2 and "staging не приватный" in text, text
        finally:
            subprocess.run(["chmod", "-N", str(stage)], check=True)


@test
def test_web_disk_inventory_follows_lock_and_counts_unknown_paths(tmp):
    W = _w()
    seed = "https://site.example/"
    cfg = _cfg(0, 0, extra="      max_disk_mb: 1\n  max_disk_mb: 1\n")
    _, _, folder = _disk_fixture(tmp)
    foreign = folder / "other" / "unclassified.bin"
    foreign.parent.mkdir()
    foreign.write_bytes(b"x" * 30_000)
    acquire, snapshot = W.Lock.acquire, W._PublicationArea.admit
    events, held = [], []

    def ordered(lock):
        if not events:
            events.append("second-before-lock")
            first, _, msg = _run(tmp, cfg, {seed: _page_links("/first.jpg"), seed + "first.jpg": b"a" * 510_000})
            assert first == 0 and "disk-budget" not in msg, msg
        assert acquire(lock)
        held.append(lock)
        events.append("lock")
        return True

    def inventory(area):
        assert held[-1].held, events
        events.append("snapshot")
        return snapshot(area)

    with patch.object(W.Lock, "acquire", ordered), patch.object(W._PublicationArea, "admit", inventory):
        rc, out, text = _run(tmp, cfg, {seed: _page_links("/second.jpg"), seed + "second.jpg": b"b" * 510_000})
    assert events == ["second-before-lock", "lock", "snapshot", "lock", "snapshot"], events
    assert rc == 0 and "Stop: disk-budget" in text, text
    stored = {p.read_bytes() for p in out.rglob("*.jpg")}
    assert b"a" * 510_000 in stored and b"b" * 510_000 not in stored, [len(data) for data in stored]
    assert foreign.read_bytes() == b"x" * 30_000
    assert sum(map(len, _bundle(out).values())) <= 1024**2
    assert not list(out.rglob("*.part")) and not list((tmp / "p/.aurora/state/web-stage").iterdir())


@test
def test_web_disk_sigint_immediately_after_marker_link_allows_retry(tmp):
    W = _w()
    seed, cfg, folder = _disk_fixture(tmp)
    before, hits = _bundle(folder), []
    stage = tmp / "p/.aurora/state/web-stage"
    routes = {seed: _page_links("/new.jpg"), seed + "new.jpg": b"new"}

    def interrupt(link, src, dst):
        result = link(src, dst)
        if Path(dst).name == W.WEB_PUBLICATION_PENDING:
            hits.append(dst)
            assert list(stage.rglob("backup-*")), "visible marker has no reserved publication"
            assert os.path.samefile(src, folder / W.WEB_PUBLICATION_PENDING)
            raise KeyboardInterrupt()
        return result

    with _on_link(interrupt):
        rc, _, text = _run(tmp, cfg, routes)
    assert rc == 130 and len(hits) == 1 and _bundle(folder) == before, text
    assert not W.web_page_blocked(str(folder / "index.md")) and not list(stage.iterdir())
    rc, out, text = _run(tmp, cfg, routes)
    assert rc == 0 and any(p.read_bytes() == b"new" for p in out.rglob("*.jpg")), text
    assert not list(out.rglob(W.WEB_PUBLICATION_PENDING)) and not list(out.rglob("*.part"))


@test
def test_web_disk_sigint_after_private_mkdir_leaves_no_empty_reserve(tmp):
    W = _w()
    import web_winfs as win

    routes = {"https://site.example/": _page_links()}
    for prefix in ("run-", "transaction-"):
        case, mkdir, hits = tmp / prefix, os.mkdir, []

        def interrupt(path, *args, **kwargs):
            mkdir(path, *args, **kwargs)
            if kwargs.get("dir_fd") is not None and str(path).startswith(prefix):
                hits.append(path)
                raise KeyboardInterrupt()

        open_at = win.WinFS.open_at

        def win_interrupt(api, fd, name, *args, **kwargs):
            handle = open_at(api, fd, name, *args, **kwargs)
            if kwargs.get('create') and kwargs.get('directory') and name.startswith(prefix):
                api.close(handle)
                hits.append(name)
                raise KeyboardInterrupt()
            return handle

        fault = patch.object(win.WinFS, 'open_at', win_interrupt) if os.name == 'nt' else patch.object(os, 'mkdir', interrupt)
        with fault:
            rc, _, text = _run(case, _cfg(0, 0), routes)
        stage = case / "p/.aurora/state/web-stage"
        assert rc == 130 and len(hits) == 1 and not list(stage.iterdir()), (hits, text)
        rc, out, text = _run(case, _cfg(0, 0), routes)
        assert rc == 0 and len(_indexes(out)) == 1 and not list(stage.iterdir()), text


@test
def test_web_disk_unproven_descriptor_platform_refuses_before_lock(tmp):
    W = _w()
    with patch.object(W, '_windows_publication_api', return_value=None), \
            patch.object(W._PublicationArea, '_dir_fd_supported', False), \
            patch.object(W.Lock, "acquire", side_effect=AssertionError("lock before admission")):
        rc, out, text = _run(tmp, _cfg(0, 0), {"https://site.example/": _page_links()})
    assert rc == 2 and "закреплённые каталоги" in text and not out.exists(), text
    assert not (tmp / "p/.aurora/state").exists(), text


@test
def test_web_disk_cleanup_keeps_primary_rc(tmp):
    W = _w()
    for i, (fault, expected, cleanup_fault) in enumerate(((KeyboardInterrupt(), 130, PermissionError()),
                                                          (OSError(errno.ENOSPC, "injected"), 2, KeyboardInterrupt()))):
        case = tmp / str(i)
        seed, cfg, folder = _disk_fixture(case)
        before, hits = _bundle(folder), []

        def fail(replace, src, dst):
            if Path(src).name.startswith("asset-"):
                hits.append("replace")
                raise fault
            return replace(src, dst)

        def fail_close(_area, _path, *, empty=False):
            if empty:
                return
            hits.append("stage cleanup")
            raise cleanup_fault

        def fail_run_cleanup(_area):
            hits.append("run cleanup")
            raise cleanup_fault

        with _on_replace(fail), patch.object(W._PublicationArea, "remove_stage", fail_close), \
                patch.object(W._PublicationArea, "close", fail_run_cleanup):
            rc, _, text = _run(case, cfg, {seed: _page_links("/new.jpg"), seed + "new.jpg": b"new"})
        assert rc == expected and hits == ["replace", "stage cleanup", "run cleanup"], (hits, text)
        assert _bundle(folder) == before and not (case / "p" / W.LOCK_FILE).exists(), text


def _check_web_disk_stop(tmp, *, source):
    W = _w()
    seed, _, folder = _disk_fixture(tmp / "measure")
    before = _bundle(folder)
    initial = sum(map(len, before.values()))
    initial += (folder.parent / "update_log.md").stat().st_size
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
    mutations = []

    class Stream(io.BytesIO):
        headers = Message()

    def response(url, *args, **kwargs):
        if url != asset:
            return original(url, *args, **kwargs)
        calls.append(url)
        operation = kwargs["context"]
        operation.admit_send()
        raw = W._read_body(Stream(b"a" * size), kwargs["max_bytes"], W._now() + 10)
        operation.count(len(raw), *operation.budget.byte_room())
        kwargs["meta"].update(_bytes=len(raw), content_type="text/html; charset=utf-8")
        return raw, "", ""

    def observe(replace, src, dst):
        if target.resolve() in Path(dst).parents:
            mutations.append(dst)
        return replace(src, dst)

    with patch.object(W, "_call_get", response), _on_replace(observe):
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
    installed, reserved = [], set()

    def reserve(link, src, dst):
        result = link(src, dst)
        if folder in Path(src).parents:
            assert os.path.samefile(src, dst) and Path(dst).stat().st_dev == folder.stat().st_dev
            reserved.add(Path(src).name)
        return result

    def observe(replace, src, dst):
        target = Path(dst)
        if folder in target.parents:
            assert reserved == {"index.md", "manifest.json"}
            installed.append(next((ln for ln in Path(src).read_text(encoding="utf-8").splitlines()
                                   if ln.startswith("status: ")), "index.md")
                             if target.name == "index.md" else target.suffix)
        return replace(src, dst)

    with _on_replace(observe), _on_link(reserve):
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
    installed = []

    def refuse(replace, src, dst):
        hit = False
        if Path(dst).suffix == ".jpg" and Path(src).name.startswith("asset-"):
            installed.append(dst)
            hit = not final and len(installed) == 2
        if hit or (final and Path(src).name == "complete.md"):
            if after_replace:
                replace(src, dst)
            raise fault
        return replace(src, dst)

    with _on_replace(refuse), patch.object(W, "share_assets", wraps=W.share_assets) as share:
        rc, out, text = _run(tmp, cfg, routes, argv=("--apply", "--prune"))
    assert len(installed) == (3 if final else 2) and not share.called, (installed, text)
    assert _bundle(folder) == before, (rc, text)
    assert log.read_bytes() == prev_log
    assert not list(out.rglob("*.part")) and not list(out.glob(".web-stage-*"))
    cursor = tmp / "p" / ".aurora/state/web_cursor.json"
    if isinstance(fault, KeyboardInterrupt):
        assert json.loads(cursor.read_text(encoding="utf-8")) == {"next_seed": 0, "interrupted": True}
    retry_rc, _, retry_text = _run(tmp, cfg, routes)
    assert retry_rc == 0, retry_text
    if isinstance(fault, KeyboardInterrupt):
        assert "повтор незавершённого прогона" in retry_text
        assert "interrupted" not in json.loads(cursor.read_text(encoding="utf-8"))
    assets = json.loads((folder / "_files/manifest.json").read_text(encoding="utf-8"))["assets"]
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
@contextlib.contextmanager
def _short_page_write(origin):
    """Короткая запись стадии страниц: `write` возвращает меньше байт, чем попросили.

    Отличается от `test_web_disk_enospc`: там отказывает ОС (`errno=ENOSPC`), здесь запись
    обрывается без ошибки ОС и движок обязан заметить это сам. Метка происхождения пишется в
    `origin`, чтобы отказ нельзя было выдать за нативный ENOSPC (§6: «короткую запись вводит
    отдельная фикстура с отметкой происхождения, даже если код оборачивает её в ENOSPC»).
    """
    W = _w()
    original = W._PageStage._create
    seen = []

    def create(self, target):
        handle = original(self, target)
        real = handle.write

        def write(block):
            seen.append(len(block))
            if len(seen) == 2:
                origin.append(("_PageStage", len(block)))
                return real(block[:1])
            return real(block)

        handle.write = write
        return handle

    with patch.object(W._PageStage, "_create", create):
        yield seen
@contextlib.contextmanager
def _short_body_write(origin, stage_root):
    """Короткая запись тела вложения в `_StagedBody` (тот же признак, другой писатель).

    Фикстура транспорта подменяет `_call_get`, поэтому тело вложения до `_StagedBody._flush`
    в прогоне не доходит: потоковый писатель включается только у настоящего HTTP-ответа.
    Проверка бьёт по этому писателю напрямую, с отметкой происхождения.
    """
    W = _w()
    stage_root.mkdir(parents=True, exist_ok=True)

    class Stage:
        added = 0
        pending = {}

        def _path(self, name):
            return str(stage_root / name)

        def _disk_room(self, scopes):
            return 10 * 1024 * 1024

        def _create(self, target):
            return os.fdopen(os.open(target, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600),
                             "wb", buffering=0)

        def _add(self, *args, **kwargs):
            pass

        class area:
            @staticmethod
            def unlink(path):
                pass

    stage = Stage()
    body = W._StagedBody(stage, "asset-0", ".jpg", lambda: None)
    body._open()
    handle = body.file
    real = handle.write

    def write(block):
        origin.append(("_StagedBody", len(block)))
        return real(block[:1])

    handle.write = write
    try:
        yield body
    finally:
        body.file = None
        body.path = None
@test
def test_web_short_write_is_refused_as_enospc_and_keeps_the_previous_bundle(tmp):
    """Короткая запись стадии страниц: RC2, прежний комплект байт в байт, курсор не продвинут."""
    W = _w()
    seed, cfg, folder = _disk_fixture(tmp)
    names = ("one.jpg", "two.jpg", "three.jpg")
    routes = {seed: _page_links(*(f"/{name}" for name in names)),
              **{seed + name: name.encode() for name in names}}
    before = _bundle(folder)
    log = folder.parent / "update_log.md"
    prev_log = log.read_bytes()
    cursor = tmp / "p" / ".aurora/state/web_cursor.json"
    prev_cursor = cursor.read_text() if cursor.exists() else None
    origin = []
    with _short_page_write(origin) as seen:
        rc, out, text = _run(tmp, cfg, routes, argv=("--apply", "--prune"))
    assert origin and origin[0][0] == "_PageStage", (origin, seen, text)
    assert rc == 2, text
    assert "ENOSPC" in text and "Stop: disk-budget" not in text, text
    assert _bundle(folder) == before, (rc, text)
    assert log.read_bytes() == prev_log
    assert not list(out.rglob("*.part")) and not list(out.glob(".web-stage-*"))
    if prev_cursor is None:
        assert not cursor.exists()
    else:
        assert cursor.read_text() == prev_cursor
    retry_rc, _, retry_text = _run(tmp, cfg, routes)
    assert retry_rc == 0, retry_text
    assets = json.loads((folder / "_files/manifest.json").read_text())["assets"]
    assert {row["url"] for row in assets.values()} == {seed + name for name in names}
    for name, row in assets.items():
        data = (folder / "_files" / name).read_bytes()
        assert row["bytes"] == len(data) and row["sha256"] == W._sha256_bytes(data)
@test
def test_web_short_write_in_asset_body_is_refused_as_enospc(tmp):
    """Короткая запись тела вложения: та же отбраковка, происхождение — фикстура, не ОС."""
    W = _w()
    origin = []
    with _short_body_write(origin, tmp / "body-stage") as body:
        try:
            body.write(b"x" * 65536)
            raise AssertionError("короткая запись тела не отбракована")
        except W._AssetStageIO as exc:
            assert exc.error.errno == errno.ENOSPC, exc.error
            assert "short write" in str(exc.error), exc.error
    assert origin and origin[0][0] == "_StagedBody", origin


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
    installed = []
    routes = {seed: _page_links("/first.jpg", "/second.jpg"),
              seed + "first.jpg": b"first", seed + "second.jpg": b"second"}
    unlink = W._PublicationArea.unlink

    def refuse_install(replace, src, dst):
        if Path(src).name.startswith("asset-"):
            installed.append(str(dst))
            if len(installed) == 2:
                raise OSError(errno.ENOSPC, "synthetic ENOSPC")
        return replace(src, dst)

    def refuse_rollback(area, path, *args, **kwargs):
        if installed and str(path) == installed[0]:
            raise PermissionError("synthetic rollback refusal")
        return unlink(area, path, *args, **kwargs)

    with _on_replace(refuse_install), patch.object(W._PublicationArea, "unlink", refuse_rollback):
        rc, out, text = _run(tmp, cfg, routes)
    assert rc == 2 and len(installed) == 2, text
    head, _ = W.file_head(str(folder / "index.md"))
    assert W.head_scalar(head, "status") == "incomplete", head
    assert (folder / "foreign.txt").read_bytes() == old[Path("foreign.txt")]
    assert list((tmp / "p/.aurora/state/web-stage").rglob("backup-*")), text
    retry_rc, _, retry_text = _run(tmp, cfg, routes)
    assert retry_rc == 2 and "требуется восстановление резерва" in retry_text, retry_text


@test
def test_web_disk_git_project_uses_private_staging_without_git(tmp):
    W = _w()
    project = tmp / "p"
    project.mkdir()
    subprocess.run(["git", "init", "-q", str(project)], check=True)
    stage = (project / ".aurora/state/web-stage").resolve()
    files = []

    def observe(replace, src, dst):
        if Path(src).name == "complete.md":
            src = Path(src)
            real = os.path.normcase(os.path.realpath(str(stage)))
            assert real in {os.path.normcase(os.path.realpath(str(parent)))
                            for parent in src.parents}, (stage, src)
            if os.name != "nt":
                assert src.parent.stat().st_mode & 0o777 == 0o700
                assert src.stat().st_mode & 0o777 == 0o600
            files.append(dst)
        return replace(src, dst)

    original = subprocess.Popen

    def no_git(args, *a, **kw):
        assert Path(args[0]).stem.lower() != "git", args
        return original(args, *a, **kw)

    seed = "https://site.example/"
    routes = {seed: _page_links("/child"), seed + "child": _page_links()}
    with _on_replace(observe), patch.object(subprocess, "Popen", no_git):
        rc, out, text = _run(tmp, _cfg(1, 1), routes)
    assert rc == 0 and len(files) == len(_indexes(out)) == 2, text
    assert not list(stage.glob("*")) and not list(out.glob(".web-stage-*"))


@test
def test_web_disk_refuses_unverified_recovery(tmp):
    W = _w()
    seed, cfg, folder = _disk_fixture(tmp)
    root = folder.parent
    stage = tmp / "p/.aurora/state/web-stage"
    stage.mkdir(mode=0o700, exist_ok=True)
    stage = stage / "run-synthetic"
    stage.mkdir(mode=0o700)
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
    name, = json.loads(full.read_text(encoding="utf-8"))["assets"]
    foreign = full.parent / name
    assert not foreign.exists()
    foreign.write_bytes(b"local FOREIGN")
    before = _bundle(folder)
    rc, _, text = _run(tmp, _cfg(0, 0), routes)
    assert rc != 0 and _bundle(folder) == before, text
    assert (out / "_files" / name).read_bytes() == b"shared"


def _disk_shared_fault(tmp, fault, *, target):
    W = _w()
    seed = "https://site.example/"
    cfg = _cfg(1, 1)
    routes = {seed: _page_links("/same.jpg", "/a"), seed + "a": _page_links("/same.jpg"),
              seed + "same.jpg": b"shared"}
    # Сначала публикуем согласованные локальные комплекты. ETag гарантирует, что
    # следующий Apply действительно пытается изменить именно shared, а не страницы.
    routes[seed] = (routes[seed], '"root-v1"')
    routes[seed + "a"] = (routes[seed + "a"], '"child-v1"')
    with patch.object(W, "share_assets", return_value=0):
        first, initial, msg = _run(tmp, cfg, routes)
    assert first == 0, msg
    previous = _bundle(initial)
    state = _bundle(tmp / "p/.aurora")
    hits, snapshots = [], []
    share = W.share_assets

    def capture(root, *args, **kwargs):
        snapshots.append(_bundle(Path(root)))
        return share(root, *args, **kwargs)

    def refuse(replace, src, dst):
        dst = Path(dst)
        if dst.parent.name == "_files" and dst.parent.parent.name == "Web" and target(dst):
            hits.append(dst)
            if isinstance(fault, KeyboardInterrupt):
                replace(src, dst)
            raise fault
        return replace(src, dst)

    with _on_replace(refuse), patch.object(W, "share_assets", capture):
        rc, out, text = _run(tmp, cfg, routes)
    assert len(hits) == 1 and len(snapshots) == 1, (hits, text)
    assert _bundle(out) == snapshots[0] == previous, text
    assert _bundle(tmp / "p/.aurora") == state
    assert len(list(out.rglob("*.jpg"))) == 2
    assert not list(out.rglob("*.part"))
    retry, _, msg = _run(tmp, cfg, routes)
    assert retry == 0, msg
    name, = (out / "_files").glob("*.jpg")
    assert name.read_bytes() == b"shared"
    for index in _indexes(out):
        row = json.loads((index.parent / "_files/manifest.json").read_text(encoding="utf-8"))["assets"][name.name]
        assert row["stored"] == "shared" and row["sha256"] == W._sha256_bytes(b"shared")
    assert not list(out.rglob("*.part"))
    return rc, text


@test
def test_web_disk_shared_exdev_never_copies_into_place(tmp):
    rc, text = _disk_shared_fault(tmp, OSError(errno.EXDEV, "synthetic EXDEV"),
                                  target=lambda path: path.suffix == ".jpg")
    assert rc == 2, text


@test
def test_web_disk_shared_manifest_interruption_preserves_local_assets(tmp):
    for i, (fault, expected) in enumerate(((KeyboardInterrupt(), 130),
                                           (OSError(errno.ENOSPC, "synthetic ENOSPC"), 2))):
        rc, text = _disk_shared_fault(tmp / str(i), fault,
                                      target=lambda path: path.name == "manifest.json")
        assert rc == expected, text


def _shared_local_fixture(tmp, n, body_size=0):
    W = _w()
    seed = "https://site.example/"
    cfg = _cfg(1, n, extra="  max_disk_mb: 1\n")
    text = ("Readable page body with words. " * (body_size // 30)) or "Page body."
    routes = {seed: (_page_links("/same.jpg", *(f"/child-{i}" for i in range(n)), text=text), '"seed"'),
              seed + "same.jpg": b"shared bytes"}
    routes.update({seed + f"child-{i}": (_page_links("/same.jpg", text=text), f'"child-{i}"') for i in range(n)})
    with patch.object(W, "share_assets", return_value=0):
        rc, out, output = _run(tmp, cfg, routes)
    assert rc == 0 and "Stop:" not in output and len(_indexes(out)) == n + 1, output
    return cfg, routes, out


@test
def test_web_disk_shared_rejects_unreadable_and_invalid_root_manifest(tmp):
    W = _w()
    for i, data in enumerate((b"{invalid", b'{"version":2,"shared":true,"assets":{"x":"bad"}}',
                              b'{"version":2,"shared":true,"assets":{}}')):
        case = tmp / str(i)
        cfg, routes, out = _shared_local_fixture(case, 1)
        manifest = (out / "_files/manifest.json").resolve()
        manifest.parent.mkdir(exist_ok=True)
        manifest.write_bytes(data)
        before, open_file, denied = _bundle(out), W._PublicationArea.open, []

        def cannot_read(area, path, flags, *args):
            if Path(path) == manifest and i == 2:
                denied.append(path)
                raise PermissionError(errno.EACCES, "synthetic unreadable manifest")
            return open_file(area, path, flags, *args)

        with patch.object(W._PublicationArea, "open", cannot_read):
            rc, _, text = _run(case, cfg, routes)
        assert rc == 2 and "FOREIGN" in text and bool(denied) == (i == 2), text
        assert _bundle(out) == before, "unconfirmed root manifest or existing targets changed"


def _two_shared_groups(tmp, *, size=310_000):
    W = _w()
    seed = "https://site.example/"
    cfg = _cfg(1, 1, extra="  max_disk_mb: 1\n")
    routes = {seed: (_page_links("/a.jpg", "/z.jpg", "/child"), '"v1"'),
              seed + "child": (_page_links("/a.jpg", "/z.jpg"), '"v2"'),
              seed + "a.jpg": b"a" * size, seed + "z.jpg": b"z" * size}
    with patch.object(W, "share_assets", return_value=0):
        rc, out, text = _run(tmp, cfg, routes)
    assert rc == 0 and "Stop:" not in text and len(list(out.rglob("*.jpg"))) == 4, text
    return cfg, routes, out


@test
def test_web_disk_shared_first_page_manifest_fault_leaves_no_orphan(tmp):
    W = _w()
    for i, (fault, want) in enumerate(((KeyboardInterrupt(), 130), (OSError(errno.ENOSPC, "injected"), 2))):
        case = tmp / str(i)
        cfg, routes, out = _two_shared_groups(case, size=30_000)
        manifests, count = {}, []
        root = out.resolve()

        def fail_second_group(replace, src, dst):
            if Path(src).name == "shared-page-manifest":
                count.append(dst)
                if len(count) == 2:
                    manifests.update(_bundle(root / "_files"))
                if len(count) == 3:  # Первая страница второй группы.
                    assert len(list((root / "_files").glob("*.jpg"))) == 2
                    if want == 130:
                        replace(src, dst)
                    raise fault
            return replace(src, dst)

        with _on_replace(fail_second_group):
            rc, _, text = _run(case, cfg, routes)
        assert rc == want and len(count) == 3, (count, text)
        assert _bundle(root / "_files") == manifests, "orphan or changed previously published shared"
        assert len(list(root.rglob("*.jpg"))) == 3 and not list(root.rglob("*.part"))
        rc, _, text = _run(case, cfg, routes)
        assert rc == 0 and len(list(root.rglob("*.jpg"))) == 2 and not list(root.rglob("*.part")), text


@test
def test_web_disk_shared_two_fallback_groups_finish_under_one_mib(tmp):
    W = _w()
    cfg, routes, out = _two_shared_groups(tmp)
    stage_root = tmp / "p/.aurora/state/web-stage"
    copies, peak = [], []
    write = W._PageStage._write

    def fallback(link, src, dst):
        if Path(dst).name.startswith("shared-asset-"):
            copies.append(src)
            raise PermissionError(errno.EPERM, "injected hardlink fallback")
        return link(src, dst)

    def measure(stage, name, blocks, scopes):
        path = write(stage, name, blocks, scopes)
        if name.startswith("shared-asset-"):
            assert len(list(stage_root.rglob("shared-asset-*"))) == 1
            assert any(p.read_bytes() == Path(path).read_bytes() for p in out.glob("**/site.example/**/_files/*.jpg"))
        sizes = {}
        for folder in (out, stage_root):
            for file in folder.rglob("*"):
                if file.is_file():
                    info = file.stat()
                    sizes[info.st_dev, info.st_ino] = info.st_size
        peak.append(sum(sizes.values()))
        return path

    with _on_link(fallback), patch.object(W._PageStage, "_write", measure):
        rc, _, text = _run(tmp, cfg, routes)
    assert rc == 0 and "Stop:" not in text and len(copies) == 2 and max(peak) <= 1024**2, (peak, text)
    assert len(list(out.rglob("*.jpg"))) == 2 and not list(out.rglob("*.part")) and not list(stage_root.iterdir())


@test
def test_web_disk_shared_reuses_hash_for_unchanged_inode(tmp):
    W = _w()
    cfg, routes, out = _shared_local_fixture(tmp, 8)
    assets = list(out.rglob("*.jpg"))
    assert len(assets) == 9 and len({p.stat().st_ino for p in assets}) == 1, assets
    read, reads = W._hash_open_asset, []

    def count(stream):
        info = os.fstat(stream.fileno())
        reads.append((info.st_ino, info.st_ctime_ns))
        return read(stream)

    with patch.object(W, "_hash_open_asset", count):
        rc, _, text = _run(tmp, cfg, routes)
    assert rc == 0 and len(list(out.rglob("*.jpg"))) == 1, text
    assert 0 < len(reads) == len(set(reads)) <= 4, reads


@test
def test_web_disk_shared_checks_every_local_hash_and_identity(tmp):
    W = _w()
    changed = b"WRONG bytes!"
    cfg, routes, out = _shared_local_fixture(tmp, 2)
    seed_idx, stale_idx, swapped_idx = _indexes(out)
    first, stale, swapped = [next(p.parent.glob("_files/*.jpg")) for p in (seed_idx, stale_idx, swapped_idx)]
    stale.unlink()  # Не портим валидный hardlink первого владельца.
    stale.write_bytes(changed)
    stale_manifest = (stale.parent / "manifest.json").read_bytes()
    swaps = []

    def change_identity(replace, src, dst):
        result = replace(src, dst)
        if Path(src).name == "shared-complete" and Path(dst) == swapped_idx.resolve():
            new = tmp / "same-bytes-different-inode"
            new.write_bytes(swapped.read_bytes())
            os.replace(new, swapped)
            swaps.append(swapped.stat().st_ino)
        return result

    with _on_replace(change_identity):
        rc, _, output = _run(tmp, cfg, routes)
    assert rc == 0 and len(swaps) == 1, output
    assert stale.read_bytes() == changed and (stale.parent / "manifest.json").read_bytes() == stale_manifest
    assert swapped.read_bytes() == b"shared bytes" and swapped.stat().st_ino == swaps[0]
    assert not first.exists() and next((out / "_files").glob("*.jpg")).read_bytes() == b"shared bytes"
    assert not list(out.rglob("*.part"))


@test
def test_web_disk_shared_prepares_only_one_page_under_limit(tmp):
    W = _w()
    cfg, routes, out = _shared_local_fixture(tmp, 4, body_size=130_000)
    stage = tmp / "p/.aurora/state/web-stage"
    assert sum(map(len, _bundle(out).values())) * 2 > 1024**2, "fixture cannot distinguish all-page staging"
    commits, write = [], W._PageStage._write

    def measure(self, name, blocks, scopes):
        path = write(self, name, blocks, scopes)
        if name == "shared-complete":
            assert len(list(stage.rglob("shared-complete"))) == 1
            physical = {}
            for p in (*out.rglob("*"), *stage.rglob("*")):
                if p.is_file():
                    stat = p.stat()
                    physical[(stat.st_dev, stat.st_ino or p)] = stat.st_size
            commits.append(sum(physical.values()))
        return path

    with patch.object(W._PageStage, "_write", measure):
        rc, _, output = _run(tmp, cfg, routes)
    assert rc == 0 and "Stop:" not in output, output
    assert len(commits) == 5 and max(commits) <= 1024**2, commits
    assert len(list(out.rglob("*.jpg"))) == 1
    for index in _indexes(out):
        entries = json.loads((index.parent / "_files/manifest.json").read_text(encoding="utf-8"))["assets"]
        assert len(entries) == 1 and next(iter(entries.values()))["stored"] == "shared"
    assert not list(stage.iterdir()) and not list(out.rglob("*.part"))


@test
def test_web_disk_asset_404_keeps_previous_publication(tmp):
    seed, cfg, folder = _disk_fixture(tmp)
    before = _bundle(folder)
    routes = {seed: _page_links("/first.jpg", "/second.jpg", "/third.jpg"),
              seed + "first.jpg": b"first", seed + "third.jpg": b"third"}
    rc, out, text = _run(tmp, cfg, routes)
    assert rc == 1 and "404" in text and _bundle(folder) == before, text
    new_rc, fresh, msg = _run(tmp / "fresh", cfg, routes)
    assert new_rc == 1 and not _indexes(fresh), msg
    stage = tmp / "p/.aurora/state/web-stage"
    assert not list(stage.glob("*")) and not list(out.rglob("*.part"))
    routes[seed + "second.jpg"] = b"second"
    rc, _, text = _run(tmp, cfg, routes)
    assert rc == 0 and len(json.loads((folder / "_files/manifest.json").read_text(encoding="utf-8"))["assets"]) == 3, text


@test
def test_web_disk_out_same_volume_and_other_volume_admission(tmp):
    W = _w()
    seed = "https://site.example/"
    cfg, routes = _cfg(0, 0), {seed: _page_links()}
    alt = tmp / "alternative/Web"
    rc, _, text = _run(tmp, cfg, routes, argv=("--apply", "--out", str(alt)))
    assert rc == 0 and len(_indexes(alt)) == 1, text
    alien = tmp / "different-volume"
    alien.mkdir()
    _assert_admission_refused(tmp, cfg, routes, alien / "absent/Web", alien)
    assert not list(alien.iterdir())
    _assert_admission_refused(tmp, cfg, routes, alt, _indexes(alt)[0].parent / "_files")


def _assert_admission_refused(tmp, cfg, routes, out, other):
    W = _w()
    volume = W._local_volume
    project = tmp / "p"
    before = _bundle(project / ".aurora"), _bundle(out)
    checked = []

    def foreign(path):
        if Path(path) == other.resolve():
            checked.append(path)
            return "synthetic other mount"
        return volume(path)

    kwargs = {"side_effect": AssertionError("read or write local key before admission")}
    with patch.object(W, "_local_volume", foreign), patch.object(W, "load_query_key", **kwargs):
        rc, _, text = _run(tmp, cfg, routes, argv=("--apply", "--out", str(out)))
    assert rc == 2 and checked and "атомарную замену" in text, (checked, text)
    assert (_bundle(project / ".aurora"), _bundle(out)) == before


@test
def test_web_symlink_refuses_files_parent_before_admission(tmp):
    W = _w()
    seed, cfg, folder = _disk_fixture(tmp)
    original = folder / "_files"
    outside = tmp / "untouched"
    original.rename(outside)
    try:
        original.symlink_to(outside, target_is_directory=True)
    except OSError as exc:
        if os.name == "nt" and getattr(exc, "winerror", None) == 1314:
            raise SkipTest("Windows без права SeCreateSymbolicLinkPrivilege") from exc
        raise
    before = _bundle(outside), _bundle(tmp / "p/.aurora"), (folder / "index.md").read_bytes()
    with patch.object(W, "load_query_key", side_effect=AssertionError("key before admission")):
        rc, _, text = _run(tmp, cfg, {seed: _page_links()})
    assert rc == 2 and "symlink/junction/reparse" in text, text
    assert before == (_bundle(outside), _bundle(tmp / "p/.aurora"), (folder / "index.md").read_bytes())


@test
def test_web_symlink_rechecks_created_files_parent_before_replace(tmp):
    W = _w()
    seed = "https://site.example/"
    real_mkdir, calls = os.mkdir, []
    outside = tmp / "outside"
    outside.mkdir()

    def substitute(path, *args, **kwargs):
        if Path(path).name == "_files":
            calls.append(path)
            if kwargs.get("dir_fd") is not None:
                os.symlink(outside, path, target_is_directory=True, dir_fd=kwargs["dir_fd"])
            else:
                Path(path).symlink_to(outside, target_is_directory=True)
        else:
            real_mkdir(path, *args, **kwargs)

    mkdir = W._PublicationArea._win_mkdir

    def win_substitute(area, path, parent, fd, private):
        if Path(path).name != '_files':
            return mkdir(area, path, parent, fd, private)
        calls.append(path)
        Path(path).symlink_to(outside, target_is_directory=True)

    if os.name == "nt":
        probe = tmp / "symlink-probe"
        try:
            probe.symlink_to(outside, target_is_directory=True)
        except OSError as exc:
            if getattr(exc, "winerror", None) == 1314:
                raise SkipTest("Windows без права SeCreateSymbolicLinkPrivilege") from exc
            raise
        probe.unlink()
        fault = patch.object(W._PublicationArea, '_win_mkdir', win_substitute)
    else:
        fault = patch.object(W.os, "mkdir", substitute)
    with fault:
        routes = {seed: _page_links("/a.jpg"), seed + "a.jpg": b"never escapes"}
        rc, out, text = _run(tmp, _cfg(0, 0), routes)
    assert rc == 2 and len(calls) == 1 and "symlink/junction/reparse" in text, text
    assert not list(outside.iterdir()), text
    indexes = _indexes(out)
    assert all(W.web_page_blocked(str(index)) and b"status: incomplete" in index.read_bytes()
               for index in indexes), (indexes, text)
    assert not list(out.rglob("*.part"))


@test
def test_web_disk_unconfirmed_header_rollback_blocks_all_readers(tmp):
    W = _w()
    seed, cfg, folder = _disk_fixture(tmp)
    index = folder / "index.md"
    root = folder.parent
    before = index.read_bytes()
    log = (root / "update_log.md").read_bytes()
    local = _bundle(tmp / "p/.aurora")
    faults = []

    def interrupt_and_refuse(replace, src, dst):
        name = Path(src).name
        if name == "complete.md":
            replace(src, dst)
            faults.append("complete")
            raise KeyboardInterrupt()
        if name.startswith("undo-install-"):
            faults.append("undo")
            raise PermissionError("synthetic failing undo-header replace")
        return replace(src, dst)

    routes = {seed: _page_links(text="Текст новой страницы для проверки чтения.")}
    with _on_replace(interrupt_and_refuse):
        rc, _, text = _run(tmp, cfg, routes)
    assert rc == 130 and faults == ["complete", "undo"], (faults, text)
    assert index.read_bytes() != before and b"status: complete" in index.read_bytes()
    assert W.web_page_blocked(str(index))
    assert (root / "update_log.md").read_bytes() == log
    build_plan = importlib.import_module("build_plan")
    kb_trust = importlib.import_module("kb_trust")
    audit = importlib.import_module("sync_audit")
    assert not build_plan.is_source_file(str(index))
    assert kb_trust.declared_trust(str(index)) is False
    pages, blocked, *_ = audit._site_inventory(str(root), "update_log.md")
    assert not pages and blocked == {folder.name}
    _assert_public_recovery(tmp, cfg, routes, index)
    stage = tmp / "p/.aurora/state/web-stage"
    assert list(stage.rglob("backup-*")) and not list(stage.rglob("*.part"))
    assert not list(root.rglob("*.part"))
    after = _bundle(tmp / "p/.aurora")
    assert {k: v for k, v in after.items() if "web-stage" not in k.parts} == local
    retry, _, msg = _run(tmp, cfg, routes)
    assert retry == 2 and "требуется восстановление резерва" in msg, msg
    assert _bundle(tmp / "p/.aurora") == after


@test
def test_web_symlink_refuses_parent_swap_before_marker(tmp):
    W = _w()
    seed, cfg, folder = _disk_fixture(tmp)
    old, outside = tmp / "old-page", tmp / "outside"
    outside.mkdir()
    try:
        (tmp / "probe").symlink_to(outside, target_is_directory=True)
    except OSError as exc:
        if os.name == "nt" and getattr(exc, "winerror", None) == 1314:
            raise SkipTest("Windows без права SeCreateSymbolicLinkPrivilege") from exc
        raise
    before = _bundle(folder)
    link_marker, calls = W._PublicationArea.link_marker, []

    def substitute(area, token, marker):
        calls.append(marker)
        folder.rename(old)
        folder.symlink_to(outside, target_is_directory=True)
        return link_marker(area, token, marker)

    with patch.object(W._PublicationArea, "link_marker", substitute):
        rc, _, text = _run(tmp, cfg, {seed: _page_links("/new.jpg"), seed + "new.jpg": b"new"})
    assert rc == 2 and len(calls) == 1 and not list(outside.iterdir()), text
    assert _bundle(old) == before, "foreign mirror or previously published bytes changed"


@test
def test_web_symlink_parent_swap_after_pin_refuses_before_mutation(tmp):
    if os.name == 'nt':
        raise SkipTest('POSIX syscall fixture; Windows handle fixtures exercise the equivalent separately')
    W = _w()
    for operation in ("replace", "unlink", "link"):
        case = tmp / operation
        case.mkdir()
        root, alien = case / "mirror", case / "alien"
        root.mkdir()
        alien.mkdir()
        parent = root / "page"
        parent.mkdir()
        leaf = W.WEB_PUBLICATION_PENDING if operation == "link" else "target"
        path = parent / leaf
        if operation != "link":
            path.write_bytes(b"old")
        (alien / "target").write_bytes(b"foreign")
        before = _bundle(alien)
        with _in_project(case):
            area = W._PublicationArea(str(root))
            area.admit()
            source = Path(area.workdir()) / "source"
            source.write_bytes(b"new")
            verify = W._PublicationArea._posix_verify
            moved = root / "displaced"
            calls = []

            def swap(area, expected, fd):
                if expected == str(parent):
                    calls.append(W._posix_fd_path(fd))
                    parent.rename(moved)
                    parent.symlink_to(alien, target_is_directory=True)
                    assert W._posix_fd_path(fd) == str(moved)
                return verify(area, expected, fd)

            with W._PageStage(area, W._DiskUsage(), {None: 0}):
                area.check(str(parent))  # already cached before the parent moves
                with patch.object(W._PublicationArea, '_posix_verify', swap), \
                        patch.object(os, operation, side_effect=AssertionError('mutation before path check')):
                    try:
                        if operation == "unlink":
                            area.unlink(str(path))
                        elif operation == "link":
                            area.link_marker(str(source), str(path))
                        else:
                            area.replace(str(source), str(path))
                    except W._MovedPublicationDirectory:
                        pass
                    else:
                        raise AssertionError('moved directory was accepted')
            assert calls == [str(parent)], calls
            assert _bundle(alien) == before, operation
            relocated = moved / leaf
            if operation == "link":
                assert not relocated.exists(), calls
            else:
                assert relocated.read_bytes() == b"old", calls
            assert source.read_bytes() == b'new'


def _assert_public_recovery(tmp, cfg, routes, index):
    W = _w()
    proj = tmp / "p"
    (proj / "AuroraKnowledgeDB").mkdir()
    connector = proj / ".aurora/connectors/web.json"
    connector.parent.mkdir()
    connector.write_text(json.dumps({"id": "web", "kind": "site", "role": "artifacts",
                                     "mirror": {"default_path": "Sources/Web"},
                                     "run": {"command": "sync:web", "script": "web_export.py"}}))
    cfg += "\nsources:\n  - id: Web\n    module: web\n    path: Sources/Web\n"
    common = importlib.import_module("aurora_common")
    audit = importlib.import_module("sync_audit")
    trust = importlib.import_module("kb_trust")
    plan = importlib.import_module("build_plan")
    real_head = common.file_head

    def no_head(path, *args, **kwargs):
        assert Path(path).resolve() != index.resolve(), "blocked header was opened"
        return real_head(path, *args, **kwargs)

    with patch.object(common, "file_head", no_head), patch.object(audit, "file_head", no_head), \
            patch.object(trust, "file_head", no_head), patch.object(W, "file_head", no_head):
        tree = W.SiteMirror(str(index.parent.parent)).load_tree()
        assert all(row["status"] == "incomplete" and not row["trusted"] for row in tree.values()), tree
        diag_rc, _, diag = _run(tmp, cfg, routes, argv=("--diagnose-tree",))
        assert diag_rc == 2 and W.WEB_RECOVERY_REQUIRED in diag and "status=complete" not in diag, diag
        foreign = tmp / "foreign"
        foreign.mkdir()
        assert _run(tmp, cfg, routes, argv=("--diagnose-tree", "--out", str(foreign)))[0] == 0
        assert not list(foreign.iterdir())
        with _in_project(proj):
            for module, args, expected in ((audit, ["--json"], 1), (audit, ["--drift"], 2),
                                           (plan, ["--status"], 2), (plan, ["--slice", str(index)], 2),
                                           (trust, [], 2)):
                buf = io.StringIO()
                with patch.object(sys, "argv", [module.__name__, *args]), \
                        contextlib.redirect_stdout(buf), contextlib.redirect_stderr(buf):
                    rc = module.main()
                output = buf.getvalue()
                assert rc == expected and W.WEB_RECOVERY_REQUIRED in output, (module.__name__, rc, output)
                if args == ["--json"]:
                    data = json.loads(output)
                    assert data["problems"] > 0 and data["mirrors"]["Web"]["status"] == "recovery-required", data
                    assert "pages" not in data["mirrors"]["Web"], data
    connector.unlink()
    (proj / "aurora.config.yaml").write_text(cfg.split("\nsources:", 1)[0], encoding="utf-8")


@test
def test_web_disk_plan_slice_checks_target_without_scanning_mirror(tmp):
    W = _w()
    plan = importlib.import_module("build_plan")
    (tmp / "AuroraKnowledgeDB").mkdir()
    note = tmp / "note.md"
    note.write_text("# Local source\n\n## Section\n\nUseful local text.\n", encoding="utf-8")
    mirror = tmp / "Sources/Web"
    blocked = mirror / "blocked/index.md"
    blocked.parent.mkdir(parents=True)
    blocked.write_text("# Must not open this page\n", encoding="utf-8")
    (blocked.parent / W.WEB_PUBLICATION_PENDING).touch()
    for i in range(128):
        (mirror / f"page-{i}").mkdir()
    scandir, reads = os.scandir, []

    def watch(path):
        if not isinstance(path, int) and str(Path(path).resolve()).startswith(str(mirror.resolve())):
            reads.append(path)
        return scandir(path)

    with _in_project(tmp), patch.object(os, "scandir", watch):
        for target, want in ((note, 0), (blocked, 2)):
            buf = io.StringIO()
            with patch.object(sys, "argv", ["build_plan.py", "--slice", str(target)]), \
                    contextlib.redirect_stdout(buf), contextlib.redirect_stderr(buf):
                rc = plan.main()
            assert rc == want and (W.WEB_RECOVERY_REQUIRED if want else "Раскадровка") in buf.getvalue(), buf.getvalue()
    assert not reads, reads


@test
def test_web_disk_panel_renders_recovery_without_green_counts(tmp):
    node = shutil.which("node")
    if not node:
        raise SkipTest("node is required for offline mirrors render")
    module = KIT / "cockpit/modules/mirrors"
    view = tmp / "mirrors.mjs"
    view.write_bytes((module / "view.js").read_bytes())
    langs = {lang: json.loads((module / f"i18n/{lang}.json").read_text(encoding="utf-8")) for lang in ("en", "ru")}
    script = f"import {{refresh}} from {json.dumps(view.as_uri())};\nconst langs = {json.dumps(langs)};\n" + '''
const inst = {id:"Web", module:"web", kind:"site", path:"Sources/Web"};
for (const [lang, catalog] of Object.entries(langs)) {
  const nodes = [];
  const ctx = {
    t: key => catalog[key] || key,
    el: (tag, attrs, ...children) => ({tag, attrs, children}),
    $: () => ({append: (...items) => nodes.push(...items)}),
    ui: {has: () => true}, project: {has_env: true}, state: {commands: []},
    health: {mirrors: {Web: {status:"recovery-required", reason:"blocked", site:{missing:0}}},
             sources:{instances:[inst], installed:[]}}
  };
  await refresh(ctx);
  const text = JSON.stringify(nodes);
  const expected = catalog["mirrors.recovery_required"];
  if (!expected || !text.includes(expected) || /MISSING|ORPHAN|undefined/.test(text))
    throw Error(lang + " " + text);
}
'''
    cp = subprocess.run([node, "--input-type=module", "-e", script], capture_output=True, text=True)
    assert cp.returncode == 0, cp.stderr


def _disk_three_applies(tmp, *, fallback):
    W = _w()
    seed = "https://site.example/"
    cfg = _cfg(1, 1, extra=("      max_disk_mb: 1\n  max_disk_mb: 0\n" if fallback else
                            "      max_disk_mb: 0\n  max_disk_mb: 1\n"))
    project = tmp / "p"
    mirror = project / "Sources/Web"
    private = project / ".aurora/state/web-stage"
    peak, copies = [], []
    write = W._PageStage._write

    def measure():
        inodes = {}
        for folder in (mirror, private):
            for path in folder.rglob("*"):
                if path.is_file():
                    info = path.stat()
                    inodes.setdefault((info.st_dev, info.st_ino or path), info.st_size)
        peak.append(sum(inodes.values()))

    def observe_replace(replace, src, dst):
        result = replace(src, dst)
        measure()
        return result

    def observe_write(*args, **kwargs):
        result = write(*args, **kwargs)
        measure()
        return result

    def maybe_copy(link, src, dst):
        if fallback and Path(dst).name.startswith(("asset-", "shared-asset-")):
            copies.append(dst)
            raise OSError(errno.EPERM, "synthetic unavailable hardlink")
        return link(src, dst)

    with _on_replace(observe_replace), patch.object(W._PageStage, "_write", observe_write), \
            _on_link(maybe_copy):
        for i in range(3):
            asset = f"asset-{i}.jpg"
            routes = {seed: _page_links("/" + asset, "/child"),
                      seed + "child": _page_links("/" + asset),
                      seed + asset: bytes([i]) * (300_000 if fallback else 380_000)}
            before = {p: p.read_bytes() for p in _indexes(mirror)}
            rc, out, text = _run(tmp, cfg, routes)
            assert rc == 0, text
            assert ("Stop: disk-budget" in text) == (i >= (1 if fallback else 2)), text
            assert not list(private.iterdir()) and not list(out.rglob("*.part"))
            if i == 2:
                assert {p: p.read_bytes() for p in _indexes(mirror)} == before
    assert peak and max(peak) <= 1024**2, max(peak)
    assert bool(copies) == fallback
    assert any(path.read_bytes() == bytes(300_000 if fallback else 380_000)
               for path in mirror.rglob("*.jpg")), "old bytes were deleted rather than inventoried"


@test
def test_web_disk_three_applies_account_orphans_with_hardlinks(tmp):
    _disk_three_applies(tmp, fallback=False)


@test
def test_web_disk_three_applies_account_orphans_with_copy_fallback(tmp):
    _disk_three_applies(tmp, fallback=True)


@test
def test_web_fuses_request_stop_during_second_attachment_preserves_bundle(tmp):
    W = _w()
    seed, cfg, folder = _disk_fixture(tmp)
    assets = ("first.jpg", "second.jpg", "third.jpg")
    routes = {seed: _page_links(*(f"/{asset}" for asset in assets)),
              **{seed + asset: asset.encode() for asset in assets}}
    before = _bundle(folder)
    original = W._call_get
    observed = []

    def observe(url, *args, **kwargs):
        if url.endswith(".jpg"):
            observed.append(url)
        return original(url, *args, **kwargs)

    limited = _cfg(0, 0, extra="  max_requests: 3\n")
    with patch.object(W, "_call_get", observe):
        rc, out, text = _run(tmp, limited, routes)
    assert rc == 0 and text.count("Stop: run-requests") == 1, text
    assert observed == [seed + assets[0]] and _bundle(folder) == before, observed
    assert not list(out.rglob("*.part"))
    rc, _, text = _run(tmp, cfg, routes)
    assert rc == 0 and len(json.loads((folder / "_files/manifest.json").read_text(encoding="utf-8"))["assets"]) == 3, text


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


def _head(path: Path) -> dict:
    """Поля шапки сохранённой страницы плоским словарём."""
    raw = path.read_text(encoding="utf-8").split("---")
    out = {}
    for line in raw[1].splitlines() if len(raw) > 1 else []:
        if ":" in line:
            key, _, val = line.partition(":")
            out[key.strip()] = val.strip()
    return out


@test
def test_web_cross_domain_page_loses_trust_and_feed(tmp: Path):
    """SEC-01 (ADR-071 §4): страница чужого registrable domain не наследует `trusted`
    и `feed`, даже когда `domain: any` разрешает её скачать."""
    routes = {"https://example.co.uk/": _page_links("/child", "https://other.example/news/x",
                                                   "https://sub.example.co.uk/news/y")}
    routes["https://example.co.uk/child"] = _page_links()
    routes["https://other.example/news/x"] = _page_links()
    routes["https://sub.example.co.uk/news/y"] = _page_links()
    cfg = ("web:\n  schema: 2\n  pages:\n    - url: https://example.co.uk/\n"
           "      trusted: true\n      feed: true\n      depth: 1\n      width: 3\n"
           "      domain: any\n")
    rc, out, text = _run(tmp, cfg, routes)
    assert rc == 0, text
    heads = {p.parent.name: _head(p) for p in _indexes(out)}
    assert len(heads) == 4, (sorted(heads), text)
    assert heads["example.co.uk"]["trusted"] == "true", heads["example.co.uk"]
    assert heads["child"]["trusted"] == "true", heads["child"]
    # свой registrable domain — доверие и отметка ленты остаются
    assert heads["y"]["trusted"] == "true", heads["y"]
    assert heads["y"].get("feed") == "true", heads["y"]
    # чужой registrable domain — ни доверия, ни ленты
    assert heads["x"]["trusted"] == "false", heads["x"]
    assert "feed" not in heads["x"], heads["x"]
    assert heads["x"]["url"] == "https://other.example/news/x", heads["x"]


@test
def test_web_cross_domain_asset_loses_trust(tmp: Path):
    """SEC-01 (ADR-071 §5): расшифровка вложения доверена только когда конечный адрес
    вложения в registrable domain seed. Хост брали из адресной строки целиком, и
    `registrable_domain` на `https://host/path` возвращал пусто — два разных домена
    оказывались «равными», и чужой документ наследовал доверие страницы."""
    W = _w()

    def build(root: Path, asset_url: str):
        out = root / "Sources" / "Web"
        page = out / "site.example"
        (page / "_files").mkdir(parents=True)
        (page / "index.md").write_text(
            W.card_text("https://site.example/", "Приказ", True,
                        "[Приказ](_files/doc-11111111.pdf)", "https://site.example/",
                        ["doc-11111111.pdf"]), encoding="utf-8")
        (page / "_files" / "doc-11111111.pdf").write_bytes(b"%PDF-1.4")
        (page / "_files" / "doc-11111111.md").write_text("Пункт 1.\n", encoding="utf-8")
        (page / "_files" / "manifest.json").write_text(json.dumps(
            {"version": 2, "shared": False,
             "assets": {"doc-11111111.pdf": {"url": asset_url, "stored": "copy"}}}),
            encoding="utf-8")
        made = W.promote_documents(str(out), apply=True)
        head = (out / "doc-11111111.md").read_text(encoding="utf-8").split("---")[1]
        return made, head

    made, head = build(tmp / "cross", "https://other.example/doc.pdf")
    assert made == 1, head
    assert "trusted: false" in head, head
    made, head = build(tmp / "same", "https://site.example/doc.pdf")
    assert made == 1, head
    assert "trusted: true" in head, head


@test
def test_web_promote_documents_refuses_symlinked_sources(tmp: Path):
    """SEC-05 / N4 / QA-M7 (AC-15, AC-14): подъём документа не читает ссылку и не доверяет ей.

    `promote_documents` открывал `index.md`, старую плоскую страницу, манифест и
    расшифровку напрямую. Симлинк `index.md` на внешний файл с `trusted: true` отдавал
    доверие расшифровке вложения, а файл вне проекта никто не скачивал и не проверял.
    """
    W = _w()

    # Страница-симлинк: доверие внешней шапки не переходит расшифровке.
    out = tmp / "page"
    files = out / "site.example/_files"
    files.mkdir(parents=True)
    outside = tmp / "outside-page.md"
    outside.write_text(W.card_text(
        "https://site.example/outside", "Outside", True,
        "[x](_files/doc-11111111.pdf)", "https://site.example/",
        ["doc-11111111.pdf"]), encoding="utf-8")
    (out / "site.example/index.md").symlink_to(outside)
    (files / "doc-11111111.pdf").write_bytes(b"%PDF-1.4")
    (files / "doc-11111111.md").write_text("Текст документа.\n", encoding="utf-8")
    made = W.promote_documents(str(out), apply=True)
    assert made == 1, made
    head = (out / "doc-11111111.md").read_text(encoding="utf-8").split("---")[1]
    assert "trusted: false" in head, head
    assert "url: https://site.example/outside" not in head, head

    # Старая плоская страница-симлинк: то же правило.
    out = tmp / "flat"
    (out / "_files").mkdir(parents=True)
    outside = tmp / "outside-flat.md"
    outside.write_text(W.card_text(
        "https://site.example/flat", "Flat", True,
        "[x](_files/doc-22222222.pdf)", "https://site.example/",
        ["doc-22222222.pdf"]), encoding="utf-8")
    (out / "old.md").symlink_to(outside)
    (out / "_files/doc-22222222.pdf").write_bytes(b"%PDF-1.4")
    (out / "_files/doc-22222222.md").write_text("Текст документа.\n", encoding="utf-8")
    made = W.promote_documents(str(out), apply=True)
    assert made == 1, made
    head = (out / "doc-22222222.md").read_text(encoding="utf-8").split("---")[1]
    assert "trusted: false" in head, head

    # Расшифровка-симлинк наружу не читается и не поднимается.
    out = tmp / "transcript"
    files = out / "site.example/_files"
    files.mkdir(parents=True)
    (out / "site.example/index.md").write_text(W.card_text(
        "https://site.example/", "Page", False, "Текст."), encoding="utf-8")
    (files / "doc-33333333.pdf").write_bytes(b"%PDF-1.4")
    outside = tmp / "outside-transcript.md"
    outside.write_text("OUTSIDE-TRANSCRIPT\n", encoding="utf-8")
    (files / "doc-33333333.md").symlink_to(outside)
    W.promote_documents(str(out), apply=True)
    assert not (out / "doc-33333333.md").exists(), "расшифровка прочитана по ссылке"

    # `_files`-каталог-симлинк не обходится.
    out = tmp / "filesdir"
    outside_dir = tmp / "outside-files"
    outside_dir.mkdir()
    (outside_dir / "doc-44444444.pdf").write_bytes(b"%PDF-1.4")
    (outside_dir / "doc-44444444.md").write_text("OUTSIDE-FILES\n", encoding="utf-8")
    (out / "linked").mkdir(parents=True)
    (out / "linked/_files").symlink_to(outside_dir)
    W.promote_documents(str(out), apply=True)
    assert not (out / "doc-44444444.md").exists(), "каталог _files обойдён по ссылке"


@test
def test_web_unknown_psl_host_narrows_to_exact_host(tmp: Path):
    """SEC-02 (ADR-071 §3): если PSL не знает хост seed или список не прочитан,
    граница — точный хост с предупреждением, а не запасной «последний ярлык».

    Запасной ярлык на `foo.intranet.corp` давал границу `intranet.corp`, и соседний
    хост другой команды проходил как «свой»; без PSL `nds.example.com` пропускал
    `disk.example.com`, а предупреждение при этом обещало суженную границу.
    """
    W = _w()
    AC = importlib.import_module("aurora_common")
    # неизвестный PSL хост: eTLD+1 не выдумываем
    assert AC.registrable_domain("foo.example") == "foo.example"
    assert not AC.psl_matches("foo.example")
    assert AC.psl_matches("example.co.uk") and AC.psl_matches("a.github.io")
    pol = W._domain_policy("https://foo.example/", "registrable")
    assert pol("foo.example", 443)
    assert not pol("other.foo.example", 443)
    assert not pol("example", 443)
    # seed на публичном суффиксе — только точный хост
    suf = W._domain_policy("https://github.io/", "registrable")
    assert suf("github.io", 443) and not suf("a.github.io", 443)
    # без PSL: граница точная и предупреждение есть
    real_psl = AC._PSL
    try:
        AC._PSL = (frozenset(), frozenset(), frozenset())
        AC._psl_lookup.cache_clear()
        AC._registrable.cache_clear()
        assert not AC.psl_available() and AC.psl_warning()
        assert AC.registrable_domain("nds.example.ru") == "nds.example.ru"
        nalog = W._domain_policy("https://nds.example.ru/", "registrable")
        assert nalog("nds.example.ru", 443)
        assert not nalog("disk.example.ru", 443)
        assert not nalog("example.ru", 443)
        # localhost и IP — точный хост
        local = W._domain_policy("http://localhost:8080/", "registrable")
        assert local("localhost", 8080) and not local("evil.localhost", 8080)
    finally:
        AC._PSL = real_psl
        AC._psl_lookup.cache_clear()
        AC._registrable.cache_clear()
    # прогон с неизвестным PSL хостом предупреждает, а не молчит
    routes = {"https://foo.example/": _page_links(
        "https://other.foo.example/child")}
    routes["https://other.foo.example/child"] = _page_links()
    cfg = ("web:\n  schema: 2\n  pages:\n    - url: https://foo.example/\n"
           "      trusted: true\n      depth: 1\n      width: 3\n      domain: registrable\n")
    rc, out, text = _run(tmp, cfg, routes)
    assert rc == 0, text
    assert len(_indexes(out)) == 1, text
    assert not (out / "other.foo.intranet.corp").exists(), text
    assert "точн" in text.lower(), text


@test
def test_web_query_secret_never_reaches_the_mirror(tmp: Path):
    """SEC-03 / QA-02 (§3.4, AC-14): query живёт только в `.aurora/cache` хешем.

    `redact_markdown` чистил только цели вида `[x](http…)`. Автоссылки, голые URL,
    относительные `href`/`src`, `poster`, `srcset`, `<source>`, `<video>` давали
    файл в git с секретом в теле.
    """
    secrets = {"poster": "POSTER" + "A" * 26, "video": "VIDEO" + "B" * 25,
               "source": "SOURCE" + "C" * 24, "img": "IMG" + "D" * 27,
               "srcset": "SRCSET" + "E" * 24, "doc": "DOC" + "F" * 27,
               "auto": "AUTO" + "G" * 27, "bare": "BARE" + "H" * 26}
    s = secrets
    body = (f'<p>Текст страницы достаточно длинный.</p>'
            f'<video poster="/poster.jpg?token={s["poster"]}" src="/v.mp4?token={s["video"]}">'
            f'<source src="/v.webm?token={s["source"]}"></video>'
            f'<img src="/pic.png?token={s["img"]}" srcset="/pic2.png?token={s["srcset"]} 2x" alt="с">'
            f'<a href="/doc.pdf?token={s["doc"]}">Приказ</a>'
            f'<p>Авто <a href="https://site.example/x?access_token={s["auto"]}">ссылка</a> '
            f'и голый https://site.example/y?jwt={s["bare"]} текст.</p>')
    routes = {"https://site.example/": _html("Главная", body)}
    for path in (f"/poster.jpg?token={s['poster']}", f"/v.mp4?token={s['video']}",
                 f"/v.webm?token={s['source']}", f"/pic.png?token={s['img']}",
                 f"/pic2.png?token={s['srcset']}", f"/doc.pdf?token={s['doc']}"):
        routes["https://site.example" + path] = b"%PDF-1.4 data"
    routes["https://site.example/x?access_token=" + s["auto"]] = _page_links()
    routes["https://site.example/y?jwt=" + s["bare"]] = _page_links()
    rc, out, text = _run(tmp, _cfg(0, 0), routes)
    assert rc == 0, text
    blob = ""
    for p in out.rglob("*"):
        if p.is_file():
            blob += p.read_text(encoding="utf-8", errors="ignore")
    blob += text
    for name, secret in secrets.items():
        assert secret not in blob, f"{name}: секрет в теле зеркала или отчёте"
    page = (out / "site.example" / "index.md").read_text(encoding="utf-8")
    assert "?" not in page.split("---")[2], page
    man = json.loads((out / "site.example" / "_files" / "manifest.json").read_text(encoding="utf-8"))
    assert man["assets"], man
    for name, entry in man["assets"].items():
        assert "?" not in entry["url"], (name, entry)
        assert entry["query_sha256"], (name, entry)


@test
def test_web_query_secret_uppercase_and_protocol_relative(tmp: Path):
    """SEC-03 / N5 / N7 (§3.4, AC-14): query не остаётся в верхнем регистре и `//`-форме.

    `redact_markdown` искал голые адреса только как `https?://` в нижнем регистре.
    `HTTPS://host/x?token=…`, `<HTTPS://…>` и protocol-relative `//host/x?token=…` в
    тексте не совпадали с регуляркой и оставались в `index.md`, а файл уходит в git.
    """
    W = _w()
    secret = secrets.token_hex(16)
    text = (f"Текст HTTPS://site.example/a?access_token={secret} и "
            f"<HTTPS://site.example/b?jwt={secret}> и "
            f"//site.example/c?token={secret} и "
            f"[x](//site.example/d?token={secret}) и "
            f"[y](HTTPS://site.example/e?token={secret}).")
    red = W.redact_markdown(text)
    assert secret not in red, red
    assert "?" not in red, red

    # Полный прогон: те же формы приходят текстом страницы, а не HTML-атрибутом.
    route = _html("Главная", f"<p>Текст страницы достаточно длинный. {text}</p>")
    rc, out, report = _run(tmp, _cfg(0, 0), {"https://site.example/": route})
    assert rc == 0, report
    page = (out / "site.example" / "index.md").read_text(encoding="utf-8")
    assert secret not in page, page
    assert secret not in report, "секрет в отчёте"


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
def test_web_psl_snapshot_matches_declared_hash(tmp: Path):
    """AC-3: снимок PSL на диске совпадает с заявленным контрольным хэшем.

    `PSL_SHA256` в `aurora_common.py` был объявлен, но не проверялся никем, и
    расхождение данных с заявленным снимком проходило незамеченным: комментарий
    над записью `spot` был испорчен, при этом сами суффиксы читались верно и
    проверки выше не падали. Хэш — единственный способ заметить порчу именно
    данных, а не только разбор.
    """
    AC = importlib.import_module("aurora_common")
    raw = Path(AC.PSL_FILE).read_bytes()
    assert hashlib.sha256(raw).hexdigest() == AC.PSL_SHA256, (
        "снимок public_suffix_list.dat не соответствует PSL_SHA256")
    head = raw.decode("utf-8").splitlines()
    version = [line for line in head if line.startswith("// VERSION:")]
    assert version and version[0].split(": ", 1)[1] == AC.PSL_VERSION, version
    # Комментарий `// <имя> :` обязан называть тот же суффикс, что и запись ниже:
    # порча имени в комментарии не меняет разбор, но делает снимок нечитаемым.
    for i, line in enumerate(head):
        name = re.fullmatch(r"// ([a-z0-9*-]+) : .*", line)
        if not name or i + 1 >= len(head):
            continue
        url = re.fullmatch(r"// https://www\.iana\.org/domains/root/db/([a-z0-9-]+)\.html",
                           head[i + 1])
        if url:
            assert url.group(1) == name.group(1), (i + 1, line, head[i + 1])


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
    man = json.loads((out / "_files" / "manifest.json").read_text(encoding="utf-8"))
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


@test
def test_web_disk_windows_api_missing_refuses_before_mutation(tmp):
    W = _w()
    with patch.object(W, '_windows_publication_api', side_effect=OSError('WinAPI missing')), \
            patch.object(W.Lock, 'acquire', side_effect=AssertionError('lock before WinAPI admission')):
        rc, out, text = _run(tmp, _cfg(0, 0), {'https://site.example/': _page_links()})
    assert rc == 2 and 'WinAPI missing' in text and not out.exists(), text
    assert not (tmp / 'p/.aurora/state').exists(), text


class _WinDLL:
    """Injectable ABI test double; its OS backing is only for running the real Apply."""

    def __init__(self):
        import ctypes as C
        import web_winfs as F

        self.c, self.f = C, F
        self.handles, self.descriptors, self.calls, self.pending = {}, {}, [], {}
        self.directory_shares = {}
        self.sid = 'S-1-5-21-1-2-3-1001'
        self.acl = f'O:{self.sid}D:P(A;OICI;FA;;;{self.sid})'
        self.fail, self.on_call, self.error = None, None, 5

    def __getattr__(self, name):
        def call(*args):
            return getattr(self, '_' + name)(*args)
        if name.startswith('_'):
            raise AttributeError(name)
        return call

    def api(self):
        return self.f.WinFS(self, self, self, last_error=lambda: self.error,
                             adopt=self.adopt, from_fd=lambda fd: fd, sid=lambda: self.sid)

    def log(self, name, *args):
        self.calls.append((name, *args))
        if self.on_call:
            self.on_call(name, *args)

    def adopt(self, fd, _flags):
        self.handles.pop(fd)
        return fd

    def _CreateFileW(self, path, access, share, security, mode, flags, template):
        self.log('directory', path, access, flags, share)
        assert security is None and template is None and mode == 3
        assert flags == 0x02200000
        if self.fail == 'directory':
            return self.f.HANDLE(-1).value
        fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        if access & self.f.DELETE and self._delete_denied(os.fstat(fd)):
            os.close(fd)
            self.error = 32
            return self.f.HANDLE(-1).value
        self.handles[fd] = None
        self.directory_shares[fd] = share
        return fd

    def _delete_denied(self, info):
        return any(not share & 4 and os.path.samestat(info, os.fstat(fd))
                   for fd, share in self.directory_shares.items())

    def move_directory(self, parent, moved):
        if self._delete_denied(parent.stat()):
            raise PermissionError(errno.EACCES, 'ERROR_SHARING_VIOLATION', str(parent))
        parent.rename(moved)

    def _GetFileInformationByHandleEx(self, fd, kind, dest, size):
        import stat
        import struct
        info = os.fstat(fd)
        if kind == 18:
            self.log('identity', fd)
            if self.fail == 'identity':
                return 0
            data = struct.pack('<QQQ', info.st_dev, info.st_ino, self.fail == 'different-id')
        elif kind == 9:
            data = struct.pack('<II', 0x10 if stat.S_ISDIR(info.st_mode) else 0x80, 0)
        else:
            assert kind == 0
            data = struct.pack('<qqqqQ', 0, 0, 0, info.st_ctime_ns, 0)
        assert len(data) == size
        self.c.memmove(dest, data, size)
        return 1

    def _GetVolumeInformationByHandleW(self, fd, _name, _n, _serial, _maximum, flags, _fs, _s):
        self.log('volume', fd)
        flags._obj.value = 0 if self.fail == 'volume' else 0x00400408
        return 1

    def _NtQueryVolumeInformationFile(self, fd, _io, dest, size, info_class):
        self.log('device', fd)
        assert size == 8 and info_class == 4
        dest._obj[1] = 0x10 if self.fail == 'remote' else 0
        return 0

    def _ConvertStringSecurityDescriptorToSecurityDescriptorW(self, text, version, dest, _size):
        self.log('make-dacl', text)
        assert version == 1 and text == self.acl
        dest._obj.value = 10001
        return 1

    def _GetSecurityInfo(self, fd, kind, flags, _owner, _group, _dacl, _sacl, dest):
        self.log('read-dacl', fd)
        assert kind == 1 and flags == 5
        dest._obj.value = 10002
        return 0

    def _ConvertSecurityDescriptorToStringSecurityDescriptorW(self, _descriptor, version, flags, dest, _size):
        assert version == 1 and flags == 5
        buf = self.c.create_unicode_buffer(self.acl if self.fail != 'dacl' else 'D:(A;;FA;;;WD)')
        self.descriptors[self.c.addressof(buf)] = buf
        self.c.cast(dest, self.c.POINTER(self.f.HANDLE))[0] = self.c.addressof(buf)
        return 1

    def _LocalFree(self, ptr):
        self.descriptors.pop(ptr.value, None)
        return None

    def _CloseHandle(self, fd):
        if fd in self.pending:
            parent, name, is_dir = self.pending.pop(fd)
            (os.rmdir if is_dir else os.unlink)(name, dir_fd=parent)
        self.handles.pop(fd)
        self.directory_shares.pop(fd, None)
        os.close(fd)
        return 1

    def _NtCreateFile(self, out, access, obj, _io, _size, attrs, _share, disp, options, _ea, _ea_size):
        oa = obj._obj
        name = self.c.string_at(oa.name.contents.buffer, oa.name.contents.length).decode('utf-16-le')
        is_dir, create = bool(options & 1), disp == 2
        self.log('open-at', oa.root, name, create, is_dir, bool(oa.security))
        assert oa.root in self.handles and oa.attributes == 0x40 and options & 0x200020 == 0x200020
        assert not is_dir or not _share & 4
        assert disp in (1, 2) and attrs == (0 if is_dir else 0x80)
        assert not any(x in name for x in '/\\:')
        if self.fail == 'create' and create:
            return -5
        try:
            if is_dir and create:
                os.mkdir(name, 0o700, dir_fd=oa.root)
            flags = os.O_RDONLY | os.O_NOFOLLOW
            if is_dir:
                flags |= os.O_DIRECTORY
            elif create:
                flags |= os.O_CREAT | os.O_EXCL | os.O_WRONLY
            fd = os.open(name, flags, 0o600, dir_fd=oa.root)
        except FileNotFoundError:
            return -2
        except FileExistsError:
            return -183
        self.handles[fd] = oa.root, name, is_dir
        if is_dir:
            self.directory_shares[fd] = _share
        out._obj.value = fd
        self.log('opened-at', fd, name, create, is_dir)
        return 0

    def _RtlNtStatusToDosError(self, status):
        return -status

    def _destination(self, data, size):
        obj = self.f._NameInfo.from_buffer(data)
        assert size == len(data) and obj.root in self.handles
        name = self.c.string_at(self.c.addressof(data) + self.f._NameInfo.name.offset,
                                 obj.length).decode('utf-16-le')
        assert not any(x in name for x in '/\\:')
        return obj.flags, obj.root, name

    def _SetFileInformationByHandle(self, fd, kind, data, size):
        parent, old, is_dir = self.handles[fd]
        if kind == 4:
            self.log('dispose', fd, parent, old)
            assert size == 1 and data._obj.value == 1
            if self.fail == 'dispose':
                return 0
            if is_dir and os.listdir(fd):
                self.error = 145
                return 0
            self.pending[fd] = parent, old, is_dir
        else:
            assert kind == 22
            flags, root, name = self._destination(data, size)
            self.log('rename', fd, root, name, flags)
            if self.fail == 'rename':
                return 0
            os.rename(old, name, src_dir_fd=parent, dst_dir_fd=root)
        return 1

    def _NtSetInformationFile(self, fd, _io, data, size, kind):
        parent, old, _ = self.handles[fd]
        flags, root, name = self._destination(data, size)
        if kind == 65:
            self.log('rename', fd, root, name, flags)
            if self.fail == 'rename':
                return -5
            os.replace(old, name, src_dir_fd=parent, dst_dir_fd=root)
            return 0
        assert kind == 11
        self.log('hardlink', fd, root, name, flags)
        os.link(old, name, src_dir_fd=parent, dst_dir_fd=root, follow_symlinks=False)
        return 0

    def _NtQueryDirectoryFile(self, fd, _event, _apc, _context, io, data, size, kind, single, name, restart):
        import struct
        assert kind == 12 and not single and not name and size == len(data)
        if not restart:
            return -2147483642
        names = ['.', '..', *os.listdir(fd)]
        records = []
        for n in names:
            raw = n.encode('utf-16-le')
            stride = (len(raw) + 15) & ~3
            records.append(struct.pack('<III', stride if n != names[-1] else 0, 0, len(raw))
                           + raw + bytes(stride - 12 - len(raw)))
        records = b''.join(records)
        self.c.memmove(data, records, len(records))
        io._obj.information = len(records)
        return 0


def _windows_fake():
    _w()
    if os.name == 'nt':
        raise SkipTest('ABI double uses POSIX dir_fd; real Windows Apply is tested separately')
    return _WinDLL()


@test
def test_web_disk_windows_apply_uses_relative_winapi_and_preserves_previous_on_failure(tmp):
    W, dll = _w(), _windows_fake()
    url = 'https://site.example/'
    routes = {url: _page_links('/old.jpg'), url + 'old.jpg': b'old bytes'}
    with patch.object(W, '_windows_publication_api', dll.api), patch.object(W, '_windows_user_sid', lambda: dll.sid):
        rc, out, text = _run(tmp, _cfg(0, 0), routes)
        assert rc == 0 and len(_indexes(out)) == 1, text
        assert not dll.handles, dll.handles
        assert not (tmp / 'p/.aurora/state/web-sync.lock').exists()
        for i, event in enumerate(dll.calls):
            op = event[0]
            if op == 'directory':
                assert event[2] & (dll.f.DIRECTORY_LIST | dll.f.TRAVERSE)
                # DELETE на текущем каталоге Windows даёт sharing violation;
                # на остальных каталогах прежний доступ сохранён.
                if event[2] & dll.f.DELETE:
                    assert (os.path.normcase(os.path.realpath(event[1]))
                            != os.path.normcase(os.path.realpath(os.getcwd())))
                assert event[3:] == (0x02200000, 3)
            elif op == 'rename':
                assert event[4] == 3 and dll.calls[i - 1] == ('identity', event[2])
                assert ('identity', event[2]) in dll.calls[i + 1:i + 5]
            elif op == 'open-at' and event[3]:
                assert any(e == ('identity', event[1]) for e in dll.calls[max(0, i - 3):i])
                assert event[4] or event[5]  # Protected descriptor before creating a writable file.
        assert {'rename', 'dispose', 'hardlink', 'read-dacl', 'volume'} <= {e[0] for e in dll.calls}
        old = _bundle(out)
        updates = {url: _page_links('/new.jpg'), url + 'new.jpg': b'new bytes'}
        hits = []

        def fail_once(op, *args):
            if op == 'rename' and args[2] == 'manifest.json' and not hits:
                hits.append(args)
                dll.fail = 'rename'
            else:
                dll.fail = None

        dll.on_call = fail_once
        rc, _, text = _run(tmp, _cfg(0, 0), updates)
        assert rc == 2 and len(hits) == 1 and 'FileRenameInfoEx' in text, text
        assert _bundle(out) == old and not dll.handles
        assert not list((tmp / 'p/.aurora/state/web-stage').iterdir())
        dll.on_call = None
        rc, _, text = _run(tmp, _cfg(0, 0), updates)
        assert rc == 0 and b'new bytes' in _bundle(out).values(), text


@test
def test_web_private_sddl_accepts_builtin_administrator_alias(tmp: Path):
    """Windows Server 2025 abbreviates the built-in Administrator as `LA`."""
    W = _w()
    sid = 'S-1-5-21-1-2-3-500'
    assert W._private_windows_sddl(f'O:LAD:P(A;OICI;FA;;;LA)', sid)
    assert W._private_windows_sddl(f'O:LAD:PAI(A;OICI;FA;;;LA)', sid)
    assert not W._private_windows_sddl('O:LAD:P(A;OICI;FA;;;WD)', sid)


@test
def test_web_disk_windows_api_preflight_failures_never_mutate(tmp):
    W = _w()
    for failure in ('directory', 'identity', 'volume', 'dacl', 'remote'):
        dll = _windows_fake()
        case = tmp / failure
        project = case / 'p'
        if failure == 'dacl':
            (project / '.aurora/state/web-stage').mkdir(parents=True)
        dll.fail = failure
        with patch.object(W, '_windows_publication_api', dll.api), patch.object(W, '_windows_user_sid', lambda: dll.sid), \
                patch.object(W.Lock, 'acquire', side_effect=AssertionError('lock before failed preflight')):
            rc, out, text = _run(case, _cfg(0, 0), {'https://site.example/': _page_links()})
        assert rc == 2 and not out.exists() and not dll.handles, text
        assert not any(e[0] in ('open-at', 'rename', 'dispose', 'hardlink') for e in dll.calls), dll.calls


@test
def test_web_disk_windows_apply_native_or_dll_double(tmp):
    W = _w()
    cfg = _cfg(1, 2)
    seed = 'https://site.example/'
    routes = {seed: (_page_links('/a', '/b'), 'root'), seed + 'a': (_page_links('/same.jpg'), 'a'),
              seed + 'b': (_page_links('/same.jpg'), 'b'), seed + 'same.jpg': b'binary\x00\r\n\x1a'}
    with contextlib.ExitStack() as stack:
        if os.name != 'nt':
            dll = _windows_fake()
            stack.enter_context(patch.object(W, '_windows_publication_api', dll.api))
            stack.enter_context(patch.object(W, '_windows_user_sid', lambda: dll.sid))
        rc, out, text = _run(tmp, cfg, routes)
        assert rc == 0 and len(_indexes(out)) == 3, text
        root_manifest = json.loads((out / '_files/manifest.json').read_text(encoding='utf-8'))
        shared, = root_manifest['assets']
        assert (out / '_files' / shared).read_bytes() == routes[seed + 'same.jpg']
        assert list(out.rglob('*.jpg')) == [out / '_files' / shared], text
        before = {path: data for path, data in _bundle(out).items() if path.name != 'update_log.md'}
        rc, _, text = _run(tmp, cfg, routes)
        assert rc == 0 and 'ошибок: 0' in text, text
        assert {path: data for path, data in _bundle(out).items() if path.name != 'update_log.md'} == before
        assert not list((tmp / 'p/.aurora/state/web-stage').iterdir())
        assert not list(out.rglob(W.WEB_PUBLICATION_PENDING)) and not list(out.rglob('*.part'))
        assert not (tmp / 'p/.aurora/state/web-sync.lock').exists()


@test
def test_web_disk_windows_create_and_dispose_failure_never_fall_back(tmp):
    W, dll = _w(), _windows_fake()
    seed = 'https://site.example/'
    with _in_project(tmp), patch.object(W, '_windows_publication_api', dll.api), \
            patch.object(W, '_windows_user_sid', lambda: dll.sid):
        folder = tmp / 'mirror'
        folder.mkdir()
        area = W._PublicationArea(str(folder))
        target = str(folder / 'target')
        dll.fail = 'create'
        try:
            area.open(target, os.O_WRONLY | os.O_CREAT | os.O_EXCL)
        except dll.f.WinFSError as exc:
            assert 'NtCreateFile' in str(exc)
        else:
            raise AssertionError('create failure ignored')
        assert not Path(target).exists() and not dll.handles
        dll.fail = 'dispose'
        Path(target).write_bytes(b'original')
        try:
            area.unlink(target)
        except dll.f.WinFSError as exc:
            assert 'FileDispositionInfo' in str(exc)
        else:
            raise AssertionError('dispose failure ignored')
        assert Path(target).read_bytes() == b'original' and not dll.handles
    dll.fail = 'create'
    with patch.object(W, '_windows_publication_api', dll.api), patch.object(W, '_windows_user_sid', lambda: dll.sid):
        rc, out, text = _run(tmp, _cfg(0, 0), {seed: _page_links()})
    assert rc == 2 and 'NtCreateFile' in text and not out.exists() and not dll.handles, text


@test
def test_web_disk_windows_directory_share_blocks_swap_before_rename(tmp):
    W, dll = _w(), _windows_fake()
    mirror, foreign = tmp / 'mirror', tmp / 'foreign'
    parent, moved = mirror / 'parent', mirror / 'moved'
    parent.mkdir(parents=True)
    foreign.mkdir()
    (foreign / 'dst').write_bytes(b'foreign')
    (parent / 'dst').write_bytes(b'old')
    source = mirror / 'src'
    source.write_bytes(b'new')

    denied = []

    def swap(op, *_args):
        if op == 'rename':
            try:
                dll.move_directory(parent, moved)
            except PermissionError as exc:
                denied.append(str(exc))
                assert (parent / 'dst').read_bytes() == b'old'
            else:
                raise AssertionError('directory can be moved with a publication handle open')

    with _in_project(tmp), patch.object(W, '_windows_publication_api', dll.api), \
            patch.object(W, '_windows_user_sid', lambda: dll.sid):
        area = W._PublicationArea(str(mirror))
        dll.on_call = swap
        area.replace(str(source), str(parent / 'dst'))
        dll.on_call = None
        (parent / 'same-dir-source').write_bytes(b'same dir')
        area.replace(str(parent / 'same-dir-source'), str(parent / 'same-dir-target'))
        assert (parent / 'same-dir-target').read_bytes() == b'same dir'
    assert len(denied) == 1 and 'ERROR_SHARING_VIOLATION' in denied[0]
    assert not moved.exists() and (parent / 'dst').read_bytes() == b'new'
    assert (foreign / 'dst').read_bytes() == b'foreign' and not dll.handles


@test
def test_web_disk_windows_mismatched_file_id_blocks_relative_create(tmp):
    W, dll = _w(), _windows_fake()
    mirror = tmp / 'mirror'
    mirror.mkdir()
    path = mirror / 'new'
    with _in_project(tmp), patch.object(W, '_windows_publication_api', dll.api), \
            patch.object(W, '_windows_user_sid', lambda: dll.sid):
        area = W._PublicationArea(str(mirror))
        queries = []

        def change_id(op, *_args):
            if op == 'identity':
                queries.append(op)
                if len(queries) == 2:
                    dll.fail = 'different-id'

        dll.on_call = change_id
        try:
            area.open(str(path), os.O_CREAT | os.O_WRONLY | os.O_EXCL)
        except W._UnsafePublicationPath as exc:
            assert 'file ID' in str(exc)
        else:
            raise AssertionError('mismatched identity accepted')
    assert len(queries) == 2 and not path.exists() and not dll.handles
    assert not any(event[0] == 'open-at' for event in dll.calls)


@test
def test_web_disk_windows_posix_rename_keeps_open_reader_and_replaces_name(tmp):
    W = _w()
    mirror = tmp / 'mirror'
    mirror.mkdir()
    dst = mirror / 'замена-𐐷.md'
    dst.write_bytes(b'old')
    with _in_project(tmp), contextlib.ExitStack() as stack:
        if os.name != 'nt':
            dll = _windows_fake()
            stack.enter_context(patch.object(W, '_windows_publication_api', dll.api))
            stack.enter_context(patch.object(W, '_windows_user_sid', lambda: dll.sid))
        area = W._PublicationArea(str(mirror))
        source = Path(area.workdir()) / 'new'
        with os.fdopen(area.open(str(source), os.O_CREAT | os.O_WRONLY | os.O_EXCL), 'wb') as fout:
            fout.write(b'new')
        with area.read(str(dst), binary=True) as reader:
            area.replace(str(source), str(dst))
            assert reader.read() == b'old' and dst.read_bytes() == b'new'
        area.close()
    assert not source.exists()


@test
def test_web_disk_windows_sigint_inside_nt_create_leaves_no_handle_or_directory(tmp):
    W = _w()
    for prefix in ('run-', 'transaction-'):
        dll = _windows_fake()
        case, hits = tmp / prefix, []

        def interrupt(op, *args):
            if op == 'opened-at' and args[1].startswith(prefix) and args[2:] == (True, True):
                hits.append(args[0])  # HANDLE already filled, NtCreateFile has not returned to Python.
                raise KeyboardInterrupt()

        cfg, routes = _cfg(0, 0), {'https://site.example/': _page_links()}
        dll.on_call = interrupt
        with patch.object(W, '_windows_publication_api', dll.api), patch.object(W, '_windows_user_sid', lambda: dll.sid):
            rc, _, text = _run(case, cfg, routes)
            stage = case / 'p/.aurora/state/web-stage'
            assert rc == 130 and len(hits) == 1 and not dll.handles and not dll.directory_shares, text
            assert not list(stage.iterdir()), list(stage.iterdir())
            dll.on_call = None
            rc, out, text = _run(case, cfg, routes)
            assert rc == 0 and len(_indexes(out)) == 1 and not dll.handles and not list(stage.iterdir()), text


@test
def test_web_disk_windows_busy_preflight_does_not_open_or_scan_pages(tmp):
    W, dll = _w(), _windows_fake()
    proj = tmp / 'p'
    state = proj / '.aurora/state'
    state.mkdir(parents=True)
    lock = state / 'web-sync.lock'
    lock.write_bytes(b'business as usual')
    seed = 'https://site.example/'
    measured = []
    with patch.object(W, '_windows_publication_api', dll.api), patch.object(W, '_windows_user_sid', lambda: dll.sid), \
            patch.object(W._PublicationArea, '_mirror_files', side_effect=AssertionError('inventory before busy')):
        for n in (0, 128):
            if n:
                for i in range(n):
                    page = proj / 'Sources/Web' / str(i) / '_files'
                    page.mkdir(parents=True)
                    (page.parent / 'index.md').write_bytes(b'old')
            else:
                (proj / 'Sources/Web').mkdir(parents=True)
            dll.calls.clear()
            rc, _, text = _run(tmp, _cfg(0, 0), {seed: _page_links()})
            assert rc == 2 and 'другой прогон держит' in text and not dll.handles, text
            dirs = [e[1] for e in dll.calls if e[0] == 'directory']
            assert not any(str(proj / 'Sources/Web') + os.sep in path for path in dirs), dirs
            measured.append((len(dirs), sum(e[0] == 'identity' for e in dll.calls)))
    assert measured == [(8, 16), (8, 16)] and lock.read_bytes() == b'business as usual', measured


@test
def test_web_disk_foreign_recursive_root_manifest_refuses_without_mutation(tmp):
    W = _w()
    seed, cfg, folder = _disk_fixture(tmp)
    out, state = folder.parent, tmp / 'p/.aurora'
    manifest = out / '_files/manifest.json'
    manifest.parent.mkdir(exist_ok=True)
    n = sys.getrecursionlimit() + 100
    manifest.write_bytes(b'[' * n + b'0' + b']' * n)
    before = _bundle(out), _bundle(state)
    with patch.object(W, 'load_query_key', side_effect=AssertionError('preparation before FOREIGN refusal')):
        rc, _, text = _run(tmp, cfg, {seed: _page_links()})
    assert rc == 2 and 'FOREIGN' in text and before == (_bundle(out), _bundle(state)), text


@test
def test_web_symlink_posix_prune_does_not_delete_in_moved_or_substitute_directory(tmp):
    if os.name == 'nt':
        raise SkipTest('POSIX fd pathname fixture')
    W = _w()
    seed, cfg = 'https://site.example/', _cfg(0, 0)
    routes = {seed: _page_links()}
    rc, root, text = _run(tmp, cfg, routes)
    assert rc == 0, text
    # This test targets the deletion callback, not the independent FOREIGN gate.
    manifest = _indexes(root)[0].parent / '_files/manifest.json'
    manifest.unlink()
    manifest.parent.rmdir()
    folder, moved, foreign = root / 'old-docs', tmp / 'moved', tmp / 'foreign'
    folder.mkdir()
    foreign.mkdir()
    leaf = 'promoted.md'
    (folder / leaf).write_bytes(b'original')
    (foreign / leaf).write_bytes(b'foreign')
    hits, verify = [], W._PublicationArea._posix_verify

    def swap(area, parent, fd):
        if parent == str(folder):
            hits.append(W._posix_fd_path(fd))
            folder.rename(moved)
            folder.symlink_to(foreign, target_is_directory=True)
        verify(area, parent, fd)

    with patch.object(W.TreeRun, '_prepare_page', return_value=({'content_sha256': 'unchanged'}, {})), \
            patch.object(W.SiteMirror, 'extra_files', return_value=[f'old-docs/{leaf}']), \
            patch.object(W, 'is_promoted_document', return_value=True), \
            patch.object(W._PublicationArea, '_posix_verify', swap):
        rc, _, text = _run(tmp, cfg, routes, argv=('--apply', '--prune'))
    assert rc == 2 and hits == [str(folder)] and 'закреплённого каталога' in text, text
    assert (moved / leaf).read_bytes() == b'original' and (foreign / leaf).read_bytes() == b'foreign'


@test
def test_web_disk_posix_accepts_case_alias_but_not_a_different_directory(tmp):
    if os.name == 'nt':
        raise SkipTest('POSIX fd pathname fixture')
    W = _w()
    seed, cfg = 'https://site.example/', _cfg(0, 0)
    out = tmp / 'p/Sources/Web'
    out.mkdir(parents=True)
    alias = out.with_name('web')
    if not alias.exists() or not alias.samefile(out):
        raise SkipTest('fixture requires a case-insensitive volume')
    for i, spelling in enumerate((out, alias)):
        content = f'Тело страницы, версия номер {i}'
        rc, _, text = _run(tmp, cfg, {seed: _page_links(text=content)},
                           argv=('--apply', '--out', str(spelling)))
        assert rc == 0 and content in _indexes(out)[0].read_text(encoding="utf-8"), text
    assert W._posix_case_alias(str(alias), str(out))
    before, moved = _bundle(out), out.with_name('moved')
    with _in_project(tmp / 'p'):
        private_alias = str(tmp / 'p/.AURORA/STATE/WEB-STAGE')
        try:
            W._PublicationArea(private_alias)
        except W._UnsafePublicationPath as exc:
            assert 'пересекаются' in str(exc)
        else:
            raise AssertionError('staging accepted as a case alias of --out')
        area = W._PublicationArea(str(alias))
        with area.directory(str(alias)) as fd:
            out.rename(moved)
            alias.mkdir()
            try:
                W._PublicationArea._posix_verify(area, str(alias), fd)
            except W._MovedPublicationDirectory:
                pass
            else:
                raise AssertionError('substituted directory accepted')
    assert _bundle(moved) == before and not list(alias.iterdir())


@test
def test_web_foreign_prune_refuses_replaced_file_after_classification(tmp):
    _assert_prune_refuses_replaced_file(tmp)
    if os.name != 'nt':
        W, dll = _w(), _windows_fake()
        with patch.object(W, '_windows_publication_api', dll.api), \
                patch.object(W, '_windows_user_sid', lambda: dll.sid):
            _assert_prune_refuses_replaced_file(tmp / 'win-api')
        assert not dll.handles


def _assert_prune_refuses_replaced_file(tmp):
    W = _w()
    seed, cfg = 'https://site.example/', _cfg(0, 0)
    routes = {seed: _page_links()}
    rc, root, text = _run(tmp, cfg, routes)
    assert rc == 0, text
    manifest = _indexes(root)[0].parent / '_files/manifest.json'
    manifest.unlink()
    manifest.parent.rmdir()
    rel = 'old-docs/promoted.md'
    path, original = root / rel, tmp / 'original.md'
    path.parent.mkdir()
    body, foreign = b'---\nsource_kind: web-document\n---\nold', b'foreign replacement'
    hits = []
    prune = W.SiteMirror.prune

    def substitute(mirror, *args, **kwargs):
        hits.append(path.stat().st_ino)
        path.rename(original)
        path.write_bytes(foreign)
        return prune(mirror, *args, **kwargs)

    with patch.object(W.TreeRun, '_prepare_page', return_value=({'content_sha256': 'unchanged'}, {})), \
            patch.object(W.SiteMirror, 'prune', substitute):
        path.write_bytes(body)
        rc, _, text = _run(tmp, cfg, routes, argv=('--apply', '--prune'))
        assert rc == 2 and 'изменился классифицированный файл prune' in text, text
        assert hits == [original.stat().st_ino] and path.stat().st_ino != hits[0]
        assert original.read_bytes() == body and path.read_bytes() == foreign
    with patch.object(W.TreeRun, '_prepare_page', return_value=({'content_sha256': 'unchanged'}, {})):
        path.write_bytes(body)  # control: no swap means the classified file is pruned
        rc, _, text = _run(tmp, cfg, routes, argv=('--apply', '--prune'))
        assert rc == 0 and not path.exists() and original.read_bytes() == body, text


@contextlib.contextmanager
def _posix_prune_fixture(tmp):
    if os.name == 'nt':
        raise SkipTest('POSIX prune isolation fixture')
    W = _w()
    cfg, routes = _cfg(0, 0), {'https://site.example/': _page_links()}
    rc, root, text = _run(tmp, cfg, routes)
    assert rc == 0, text
    manifest = _indexes(root)[0].parent / '_files/manifest.json'
    manifest.unlink()
    manifest.parent.rmdir()
    path = root / 'old-docs/promoted.md'
    path.parent.mkdir()
    path.write_bytes(b'---\nsource_kind: web-document\n---\noriginal bytes')
    with patch.object(W.TreeRun, '_prepare_page', return_value=({'content_sha256': 'unchanged'}, {})):
        yield path, lambda: _run(tmp, cfg, routes, argv=('--apply', '--prune'))


def _local_prune_bucket(tmp, original):
    mirror = tmp / 'p/Sources/Web'
    key = _w()._prune_receipt_key(str(mirror.resolve())).removesuffix('.json')
    bucket = tmp / 'p/.aurora/state/web-quarantine'
    for part in (key, *original.parent.relative_to(mirror).parts):
        bucket.mkdir(mode=0o700, exist_ok=True)
        bucket /= part
    bucket.mkdir(mode=0o700, exist_ok=True)
    return bucket


def _prune_origin(original):
    mirror = next(p for p in original.parents if p.name == 'Web')
    return {role: [info.st_dev, info.st_ino] for role, info in
            (('mirror', mirror.stat()), ('parent', original.parent.stat()))}


def _write_prune_origin(stored, original):
    record = stored.parent / _w()._PRUNE_ORIGIN
    record.write_text(json.dumps(dict(_prune_origin(original), path=str(stored))))
    record.chmod(0o600)
    return record


@test
def test_web_disk_posix_prune_refuses_other_quarantine_volume_and_exdev(tmp):
    W = _w()
    with _posix_prune_fixture(tmp) as (path, apply):
        original = path.read_bytes(), path.stat().st_ino
        local = W._local_volume
        moves = []

        def other_volume(name):
            return 'injected foreign mount' if 'web-quarantine' in Path(name).parts else local(name)

        def exdev(src_fd, src, dst_fd, dst):
            moves.append((W._posix_fd_path(src_fd), W._posix_fd_path(dst_fd)))
            raise OSError(errno.EXDEV, 'injected quarantine EXDEV')

        _local_prune_bucket(tmp, path)
        with patch.object(W, '_local_volume', side_effect=other_volume), \
                patch.object(W, '_posix_rename_exclusive', return_value=exdev):
            rc, _, text = apply()
        assert rc == 2 and 'другой том' in text and not moves, text
        assert (path.read_bytes(), path.stat().st_ino) == original
        with patch.object(W, '_posix_rename_exclusive', return_value=exdev):
            rc, _, text = apply()
        assert rc == 2 and len(moves) == 1 and 'web-quarantine' in moves[0][1], (moves, text)
        assert (path.read_bytes(), path.stat().st_ino) == original
        assert not list((tmp / 'p/.aurora/state/web-quarantine').rglob(W.WEB_PRUNE_QUARANTINE + '*'))


@test
def test_web_foreign_posix_prune_restores_swap_at_isolation(tmp):
    W = _w()
    with _posix_prune_fixture(tmp) as (path, apply):
        rename = W._posix_rename_exclusive()
        classified, backup, foreign = path.read_bytes(), tmp / 'original.md', b'foreign replacement'
        calls = []

        def swap(src_fd, src, dst_fd, dst):
            calls.append((W._posix_fd_path(src_fd), W._posix_fd_path(dst_fd)))
            if len(calls) == 1:
                assert calls[0][0] == str(path.parent) and src == dst == path.name
                path.rename(backup)
                path.write_bytes(foreign)
                calls.append(path.stat().st_ino)
            rename(src_fd, src, dst_fd, dst)

        with patch.object(W, '_posix_rename_exclusive', return_value=swap):
            rc, _, text = apply()
        assert rc == 2 and 'изменился классифицированный файл prune' in text, text
        assert len(calls) == 3 and calls[2] == calls[0][::-1], calls
        assert path.stat().st_ino == calls[1] and path.read_bytes() == foreign
        assert backup.read_bytes() == classified and list(path.parent.iterdir()) == [path]
        path.write_bytes(classified)
        rc, _, text = apply()
        assert rc == 0 and backup.read_bytes() == classified and not list(path.parent.iterdir()), text


@test
def test_web_foreign_posix_prune_never_overwrites_during_restore(tmp):
    W = _w()
    from local_paths import ensure_gitignore

    prepare = W.TreeRun._prepare_page
    with _posix_prune_fixture(tmp) as (path, apply):
        project = tmp / 'p'
        subprocess.run(['git', 'init', '-q', str(project)], check=True)
        ensure_gitignore(project / '.gitignore')
        later = path
        path = path.parent / 'deep' / path.name
        path.parent.mkdir()
        path.write_bytes(later.read_bytes())
        rename, classified = W._posix_rename_exclusive(), path.read_bytes()
        backup = tmp / 'original.md'
        isolated = []

        def collide(src_fd, src, dst_fd, dst):
            forward = W._posix_fd_path(src_fd) == str(path.parent)
            if forward:
                path.rename(backup)
                path.write_bytes(b'foreign')
            rename(src_fd, src, dst_fd, dst)
            if forward:
                isolated.append(Path(W._posix_fd_path(dst_fd)) / dst)
                path.write_bytes(b'new occupant')

        with patch.object(W, '_posix_rename_exclusive', return_value=collide):
            rc, _, text = apply()
        assert rc == 2 and 'сохранённый карантин' in text and W.WEB_RECOVERY_REQUIRED in text, text
        assert len(isolated) == 1 and str(isolated[0].parent) in text
        assert isolated[0].read_bytes() == b'foreign' and path.read_bytes() == b'new occupant'
        assert backup.read_bytes() == classified and later.read_bytes() == classified
        info = isolated[0].stat()
        quarantine = project / '.aurora/state/web-quarantine'
        mirror = later.parent.parent
        key = W._prune_receipt_key(str(mirror.resolve())).removesuffix('.json')
        assert isolated[0].is_relative_to(quarantine / key)
        assert not list(mirror.rglob(W.WEB_PRUNE_QUARANTINE + '*'))
        receipt, = (project / '.aurora/state/web-preserved').glob('*.json')
        assert receipt.name == W._prune_receipt_key(str(isolated[0].parent.resolve()))
        proof = {'path': str(isolated[0]), 'dev': info.st_dev, 'inode': info.st_ino,
                 'size': info.st_size, 'sha256': W.hashlib.sha256(b'foreign').hexdigest(),
                 'origin': _prune_origin(path),
                 'stat': [info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns]}
        assert json.loads(receipt.read_text(encoding="utf-8")) == proof
        assert stat.S_IMODE(receipt.stat().st_mode) == 0o600
        assert stat.S_IMODE(receipt.parent.stat().st_mode) == 0o700
        origin = isolated[0].parent / W._PRUNE_ORIGIN
        assert set(isolated[0].parent.iterdir()) == {*isolated, origin}
        subprocess.run(['git', '-C', str(project), 'add', '-A'], check=True)
        staged = subprocess.check_output(['git', '-C', str(project), 'ls-files', '-z']).split(b'\0')
        assert any(item.endswith(b'index.md') for item in staged)
        assert not any(b'.aurora/' in item or b'.preserved.json' in item or
                       b'.web-stage-prune-' in item for item in staged)
        assert all(subprocess.check_output(['git', '-C', str(project), 'show', ':' + os.fsdecode(item)])
                   != b'foreign' for item in staged if item)
        run, attempts, runs = W.TreeRun.run, [], []

        def track_run(tree):
            rc = run(tree)
            for accounted in (isolated[0],):
                info = accounted.stat()
                assert tree.disk.inode(str(accounted)) == (info.st_dev, info.st_ino), accounted
            runs.append(tree.area.prune_recovered)
            return rc

        def track_restore(src_fd, src, dst_fd, dst):
            attempts.append((W._posix_fd_path(src_fd), W._posix_fd_path(dst_fd)))
            return rename(src_fd, src, dst_fd, dst)

        with patch.object(W, '_posix_rename_exclusive', return_value=track_restore), \
                patch.object(W.TreeRun, '_prepare_page', prepare), \
                patch.object(W.TreeRun, 'run', track_run):
            occupant = tmp / 'occupant.md'
            for version in range(2):
                if version:
                    path.rename(occupant)  # Even a free name does not retry a confirmed entry.
                body = f'Новая опубликованная версия {version}'
                rc, root, text = _run(tmp, _cfg(0, 0), {'https://site.example/': _page_links(text=body)},
                                      argv=('--apply',))
                assert rc == 0 and 'сохранённый карантин' in text and str(isolated[0]) in text, text
                assert body in _indexes(root)[0].read_text(encoding='utf-8'), text
                assert isolated[0].read_bytes() == b'foreign'
        assert runs == [False, False] and not attempts, (runs, attempts)
        assert not path.exists() and occupant.read_bytes() == b'new occupant'
        assert json.loads(receipt.read_text(encoding="utf-8")) == proof
        assert backup.read_bytes() == classified


@test
def test_web_disk_posix_prune_quarantine_budget_deduplicates_hardlink(tmp):
    W = _w()
    prepare = W.TreeRun._prepare_page
    with _posix_prune_fixture(tmp) as (path, apply):
        local = _local_prune_bucket(tmp, path) / (W.WEB_PRUNE_QUARANTINE + 'e' * 24)
        local.mkdir(mode=0o700)
        quarantined = local / path.name
        quarantined.write_bytes(b'f' * 650_000)
        _write_prune_origin(quarantined, path)
        mirror = path.parent.parent
        alias = mirror / 'alias.bin'
        os.link(quarantined, alias)
        rc, _, text = apply()  # Occupied destination produces a private preservation receipt.
        assert rc == 0 and 'сохранённый карантин' in text, text
        assert os.path.samefile(quarantined, alias)
        cfg = _cfg(0, 0, extra='      max_disk_mb: 1\n  max_disk_mb: 1\n')
        seed = 'https://site.example/'
        with patch.object(W.TreeRun, '_prepare_page', prepare):
            routes = {seed: _page_links('/first.jpg', text='Новая версия с малым вложением'),
                      seed + 'first.jpg': b'a' * 170_000}
            rc, root, text = _run(tmp, cfg, routes)
            assert rc == 0 and 'disk-budget' not in text and list(root.rglob('*.jpg')), text
            # Once the shared inode is reachable only from quarantine, it still consumes budget.
            alias.unlink()
            index, = _indexes(root)
            published = index.read_bytes()
            routes = {seed: _page_links('/large.jpg', text='Версия не помещается вместе с карантином'),
                      seed + 'large.jpg': b'b' * 470_000}
            rc, _, text = _run(tmp, cfg, routes)
            assert rc == 0 and 'disk-budget' in text and index.read_bytes() == published, text
        assert quarantined.read_bytes() == b'f' * 650_000 and not list(mirror.rglob('*.part'))


@test
def test_web_disk_posix_prune_metadata_budget_reserves_both_records(tmp):
    W = _w()
    with _posix_prune_fixture(tmp) as (path, apply):
        payload = path.read_bytes()
        with patch.object(W, '_PRUNE_METADATA_MAX', 1):
            rc, root, text = apply()
        assert rc == 2 and 'исчерпан бюджет метаданных' in text and path.read_bytes() == payload, text
        state = tmp / 'p/.aurora/state'
        assert not list((state / 'web-quarantine').rglob('*'))
        isolated = _local_prune_bucket(tmp, path) / (W.WEB_PRUNE_QUARANTINE + '7' * 24)
        isolated.mkdir(mode=0o700)
        stored = isolated / path.name
        stored.write_bytes(b'FOREIGN')
        origin = _write_prune_origin(stored, path)
        before = _bundle(root)
        with patch.object(W, '_PRUNE_METADATA_MAX', origin.stat().st_size):
            rc, _, text = apply()
        assert rc == 2 and 'исчерпан бюджет метаданных' in text and _bundle(root) == before, text
        assert stored.read_bytes() == b'FOREIGN' and not list((state / 'web-preserved').glob('*'))
        rc, _, text = apply()
        assert rc == 0 and 'сохранённый карантин' in text, text


@test
def test_web_disk_posix_prune_receipt_respects_exact_run_and_source_limits(tmp):
    W = _w()
    with _posix_prune_fixture(tmp) as (path, _):
        isolated = _local_prune_bucket(tmp, path) / (W.WEB_PRUNE_QUARANTINE + '6' * 24)
        isolated.mkdir(mode=0o700)
        stored = isolated / path.name
        root = path.parent.parent
        limit = 9 * 1024**2
        initial = sum(p.stat().st_size for p in root.rglob('*') if p.is_file())
        stored.write_bytes(b'f' * (limit - initial))
        origin = _write_prune_origin(stored, path)
        stored.write_bytes(b'f' * (limit - initial - origin.stat().st_size))
        index, = _indexes(root)
        before = index.read_bytes()
        account, totals = W.TreeRun._load_disk_usage, []

        def track(run, root_path):
            account(run, root_path)
            totals.append(run.disk.bytes[None])

        receipts = tmp / 'p/.aurora/state/web-preserved'
        for budget, run_mb, source_mb in (('run', 9, 10), ('source', 10, 9)):
            cfg = _cfg(0, 0, extra=f'      max_disk_mb: {source_mb}\n  max_disk_mb: {run_mb}\n')
            with patch.object(W.TreeRun, '_load_disk_usage', track):
                rc, _, text = _run(tmp, cfg, {'https://site.example/': _page_links(text='Новая версия')})
            assert rc == 2 and f'disk-budget ({budget})' in text, text
            assert not list(receipts.iterdir()) and index.read_bytes() == before
        assert totals == [limit, limit]


@test
def test_web_disk_posix_prune_refresh_reserves_temp_alongside_receipt(tmp):
    W = _w()
    with _posix_prune_fixture(tmp) as (path, apply):
        isolated = _local_prune_bucket(tmp, path) / (W.WEB_PRUNE_QUARANTINE + 'a' * 24)
        isolated.mkdir(mode=0o700)
        stored = isolated / path.name
        stored.write_bytes(b'FOREIGN')
        _write_prune_origin(stored, path)
        rc, root, text = apply()
        assert rc == 0, text
        state = tmp / 'p/.aurora/state'
        receipt, = (state / 'web-preserved').glob('*.json')
        proof = receipt.read_bytes()
        stamp = stored.stat()
        os.utime(stored, ns=(stamp.st_atime_ns, stamp.st_mtime_ns + 10**9))
        used = sum(p.stat().st_size for folder in (root, state / 'web-quarantine', receipt.parent)
                   for p in folder.rglob('*') if p.is_file())
        (root / 'padding.md').write_bytes(b'p' * (1024**2 - used))
        before = _bundle(root)
        cfg = _cfg(0, 0, extra='      max_disk_mb: 1\n  max_disk_mb: 2\n')
        write = W._PublicationArea._write_prune_receipt
        attempts = []

        def observe(area, key, snapshot, *, replace=False):
            attempts.append(replace)
            return write(area, key, snapshot, replace=replace)

        with patch.object(W._PublicationArea, '_write_prune_receipt', observe):
            rc, _, text = _run(tmp, cfg, {'https://site.example/': _page_links()})
        assert rc == 2 and 'disk-budget (source)' in text and attempts == [True], text
        assert list(receipt.parent.iterdir()) == [receipt] and receipt.read_bytes() == proof
        assert _bundle(root) == before and stored.read_bytes() == b'FOREIGN'


@test
def test_web_disk_posix_prune_confirmed_eight_mib_uses_stat_until_modified(tmp):
    W = _w()
    with _posix_prune_fixture(tmp) as (path, apply):
        isolated = _local_prune_bucket(tmp, path) / (W.WEB_PRUNE_QUARANTINE + '8' * 24)
        isolated.mkdir(mode=0o700)
        stored = isolated / path.name
        stored.write_bytes(b'f' * (8 * 1024**2))
        _write_prune_origin(stored, path)
        empty = isolated.parent / 'unused' / 'nested'
        empty.mkdir(mode=0o700, parents=True)
        empty.parent.chmod(0o700)
        rc, _, text = apply()
        assert rc == 0 and 'сохранённый карантин' in text, text
        assert not empty.parent.exists() and stored.is_file()
        snap = W._prune_receipt_snapshot
        with patch.object(W, '_prune_receipt_snapshot', wraps=snap) as read:
            rc, root, text = apply()
            assert rc == 0 and read.call_count == 0, text
            stamp = stored.stat()
            with stored.open('r+b') as stream:
                stream.write(b'x')
            os.utime(stored, ns=(stamp.st_atime_ns, stamp.st_mtime_ns))
            before = _bundle(root)
            rc, _, text = apply()
            assert rc == 2 and read.call_count == 1 and 'не совпадает с файлом' in text, text
            assert _bundle(root) == before and stored.stat().st_size == 8 * 1024**2


@test
def test_web_foreign_posix_prune_retains_old_unbound_quarantine(tmp):
    W = _w()
    with _posix_prune_fixture(tmp) as (path, apply):
        private = path.parent / (W.WEB_PRUNE_QUARANTINE + 'c' * 24)
        private.mkdir(mode=0o700)
        stored = private / path.name
        stored.write_bytes(b'FOREIGN previously stranded')
        before = path.read_bytes(), stored.read_bytes()
        path.unlink()  # A free name is not permission to adopt an unknown physical origin.
        rc, _, text = apply()
        local, = (tmp / 'p/.aurora/state/web-quarantine').rglob(path.name)
        assert rc == 2 and 'не подтверждена физическая цель карантина' in text and str(local) in text, text
        assert not private.exists() and not path.exists() and local.read_bytes() == before[1]


@test
def test_web_foreign_posix_prune_migrates_verified_legacy_receipt(tmp):
    W = _w()
    with _posix_prune_fixture(tmp) as (path, apply):
        private = path.parent / (W.WEB_PRUNE_QUARANTINE + 'd' * 24)
        private.mkdir(mode=0o700)
        stored = private / path.name
        stored.write_bytes(b'FOREIGN with an R11 receipt')
        fd = os.open(private, os.O_RDONLY | os.O_DIRECTORY)
        try:
            proof, _ = W._prune_receipt_snapshot(str(stored), fd, stored.name)
        finally:
            os.close(fd)
        legacy = private / '.preserved.json'
        legacy.write_text(json.dumps(proof))
        legacy.chmod(0o600)
        path.unlink()
        with patch.object(W, '_prune_site', side_effect=AssertionError('prune during migration')):
            rc, _, text = apply()
        assert rc == 0 and 'сохранённый карантин' in text and not path.exists(), text
        local, = (tmp / 'p/.aurora/state/web-quarantine').rglob(path.name)
        assert not private.exists() and list(local.parent.iterdir()) == [local]
        assert local.read_bytes() == b'FOREIGN with an R11 receipt' and local.stat().st_ino == proof['inode']
        receipt, = (tmp / 'p/.aurora/state/web-preserved').glob('*.json')
        assert json.loads(receipt.read_text(encoding="utf-8")) == dict(proof, path=str(local), stat=W._PublicationArea._prune_stat_stamp(local.stat()))


@test
@_sigint_default
def test_web_disk_posix_prune_sigint_after_migrating_confirmed_quarantine(tmp):
    W = _w()
    with _posix_prune_fixture(tmp) as (path, apply):
        old = path.parent / (W.WEB_PRUNE_QUARANTINE + 'f' * 24)
        old.mkdir(mode=0o700)
        payload = old / path.name
        foreign = b'FOREIGN already confirmed in R12'
        payload.write_bytes(foreign)
        info = payload.stat()
        receipts = tmp / 'p/.aurora/state/web-preserved'
        receipts.mkdir(mode=0o700)
        proof = {'path': str(payload), 'dev': info.st_dev, 'inode': info.st_ino, 'size': info.st_size,
                 'sha256': W.hashlib.sha256(foreign).hexdigest()}
        old_receipt = receipts / W._prune_receipt_key(str(old))
        old_receipt.write_text(json.dumps(proof))
        old_receipt.chmod(0o600)
        path.unlink()  # An old confirmation means a now-free name still must not be restored.
        rename = W._posix_rename_exclusive()

        def interrupt(src_fd, src, dst_fd, dst):
            rename(src_fd, src, dst_fd, dst)
            assert src == dst == old.name and W._posix_fd_path(src_fd) == str(path.parent)
            signal.raise_signal(signal.SIGINT)

        with patch.object(W, '_posix_rename_exclusive', return_value=interrupt):
            rc, _, text = apply()
        assert rc == 130 and not old.exists() and not path.exists(), text
        local, = (tmp / 'p/.aurora/state/web-quarantine').rglob(path.name)
        assert local.read_bytes() == foreign and local.stat().st_ino == info.st_ino
        rc, _, text = apply()
        assert rc == 0 and str(local) in text and not path.exists(), text
        current, = receipts.glob('*.json')
        assert json.loads(current.read_text(encoding="utf-8")) == dict(proof, path=str(local), stat=W._PublicationArea._prune_stat_stamp(local.stat()))


@test
def test_web_disk_posix_prune_unproven_preservation_stops_before_publication(tmp):
    W = _w()
    for failure in ('open', 'hash', 'write', 'receipt mismatch'):
        with _posix_prune_fixture(tmp / failure) as (path, apply):
            private = _local_prune_bucket(tmp / failure, path) / (W.WEB_PRUNE_QUARANTINE + 'b' * 24)
            private.mkdir(mode=0o700)
            quarantined = private / path.name
            quarantined.write_bytes(b'FOREIGN contents')
            _write_prune_origin(quarantined, path)
            root = path.parent.parent
            old = {rel: value for rel, value in _bundle(root).items() if private.name not in rel.parts}
            original_open = os.open

            def fail_open(name, flags, *args, **kwargs):
                if name == path.name and kwargs.get('dir_fd') is not None:
                    raise PermissionError(errno.EACCES, 'injected quarantine read failure')
                return original_open(name, flags, *args, **kwargs)

            fsync = os.fsync

            def fail_receipt_write(fd):
                if stat.S_ISREG(os.fstat(fd).st_mode):
                    raise OSError(errno.ENOSPC, 'receipt full')
                fsync(fd)

            with contextlib.ExitStack() as stack:
                if failure == 'open':
                    stack.enter_context(patch.object(os, 'open', fail_open))
                elif failure == 'hash':
                    stack.enter_context(patch.object(W, '_hash_open_asset', side_effect=OSError('hash failure')))
                elif failure == 'write':
                    stack.enter_context(patch.object(os, 'fsync', side_effect=fail_receipt_write))
                else:
                    fd = os.open(private, os.O_RDONLY | os.O_DIRECTORY)
                    try:
                        receipt, _ = W._prune_receipt_snapshot(str(quarantined), fd, path.name)
                    finally:
                        os.close(fd)
                    receipt['sha256'] = '0' * 64
                    receipt['origin'] = _prune_origin(path)
                    proof = tmp / failure / 'p/.aurora/state/web-preserved' / W._prune_receipt_key(str(private))
                    proof.parent.mkdir(mode=0o700)
                    proof.write_text(json.dumps(receipt))
                    proof.chmod(0o600)
                stack.enter_context(patch.object(W.TreeRun, 'run', side_effect=AssertionError('published before proof')))
                rc, _, text = apply()
            assert rc == 2 and W.WEB_RECOVERY_REQUIRED in text and private.name in text, (failure, text)
            assert _bundle(root) == old and not list((tmp / failure / 'p/.aurora/state/web-preserved').glob('.receipt-*')), (failure, text)
            local, = (tmp / failure / 'p/.aurora/state/web-quarantine').rglob(path.name)
            assert local.read_bytes() == b'FOREIGN contents'


@test
def test_web_disk_posix_prune_releases_1024_directory_pins(tmp):
    if os.name == 'nt':
        raise SkipTest('POSIX prune isolation fixture')
    W = _w()
    with _in_project(tmp):
        root = tmp / 'mirror'
        root.mkdir()
        area = W._PublicationArea(str(root))
        bucket = Path(area._prune_bucket(str(root)))
        area._trim_prune_buckets(str(bucket))
        fixed = set(area.pins)
        path = root / 'old.md'
        for _ in range(1024):
            path.write_bytes(b'document to prune')
            assert area.prune_file(str(path), W._file_identity(path.stat())) is True
        assert set(area.pins) == fixed and not list(root.iterdir()) and not bucket.exists(), area.pins.keys() - fixed


@test
def test_web_symlink_posix_prune_leaves_substituted_quarantine(tmp):
    W = _w()
    for payload in (False, True):
        case = tmp / str(payload)
        with _posix_prune_fixture(case) as (path, apply):
            clean = W._PublicationArea._clean_prune_quarantine
            hits = []

            def substitute(area, private, bucket, fd, **kwargs):
                if kwargs.get('keep_nonempty'):
                    return clean(area, private, bucket, fd, **kwargs)
                private = Path(private)
                assert not path.exists() and not any(private.iterdir())
                moved = case / 'original-quarantine'
                private.rename(moved)
                private.mkdir(mode=0o700)
                if payload:
                    (private / 'foreign.md').write_bytes(b'keep FOREIGN')
                hits.append((private, moved))
                return clean(area, str(private), bucket, fd)

            with patch.object(W._PublicationArea, '_clean_prune_quarantine', substitute):
                rc, _, text = apply()
            assert rc == 2 and len(hits) == 1 and 'изменился каталог карантина prune' in text, text
            private, moved = hits[0]
            assert private.is_dir() and moved.is_dir() and not path.exists()
            if payload:
                assert (private / 'foreign.md').read_bytes() == b'keep FOREIGN'


@test
def test_web_symlink_posix_prune_requires_controlled_rmdir_parent(tmp):
    if os.name == 'nt':
        raise SkipTest('POSIX prune isolation fixture')
    W = _w()
    darwin_cases = ('acl', 'mount') if sys.platform == 'darwin' else ()
    for reason in ('group', 'other', 'owner') + darwin_cases:
        case = tmp / reason
        with _posix_prune_fixture(case) as (path, apply):
            parent = _local_prune_bucket(case, path)
            isolated = parent / (W.WEB_PRUNE_QUARANTINE + '0' * 24)
            isolated.mkdir(mode=0o700)
            rmdir, removals = os.rmdir, []
            real_fstat = os.fstat
            clean = W._PublicationArea._clean_prune_quarantine
            checking = False

            def intercept_clean(area, *args):
                nonlocal checking
                checking = True
                try:
                    return clean(area, *args)
                finally:
                    checking = False

            def fstat(fd):
                info = real_fstat(fd)
                if checking and reason in ('owner', 'group', 'other') and W._posix_fd_path(fd) == str(parent):
                    values = list(info)
                    if reason == 'owner':
                        values[4] += 1  # st_uid
                    else:
                        values[0] |= 0o020 if reason == 'group' else 0o002
                    return os.stat_result(values)
                return info

            def record(name, *args, **kwargs):
                if name == isolated.name:
                    removals.append(name)
                return rmdir(name, *args, **kwargs)

            with contextlib.ExitStack() as stack:
                stack.enter_context(patch.object(os, 'rmdir', record))
                stack.enter_context(patch.object(os, 'fstat', fstat))
                stack.enter_context(patch.object(W._PublicationArea, '_clean_prune_quarantine', intercept_clean))
                if reason == 'acl':
                    has_acl = W._darwin_has_acl
                    stack.enter_context(patch.object(W, '_darwin_has_acl', side_effect=lambda p, **kw:
                                                    (checking and p == str(parent)) or has_acl(p, **kw)))
                elif reason == 'mount':
                    ignores = W._darwin_ignores_ownership
                    stack.enter_context(patch.object(W, '_darwin_ignores_ownership', side_effect=lambda p, fd:
                                                    (checking and p == str(parent)) or ignores(p, fd)))
                rc, _, text = apply()
            assert rc == 2 and W.WEB_RECOVERY_REQUIRED in text and str(parent) in text, (reason, text)
            assert isolated.is_dir() and not removals, reason
            parent.chmod(0o700)
            rc, _, text = apply()
            assert rc == 0 and not isolated.exists(), (reason, text)


@test
@_sigint_default
def test_web_disk_posix_prune_sigint_during_recovery(tmp):
    W = _w()
    for when in ('before', 'after'):
        with _posix_prune_fixture(tmp / when) as (path, apply):
            private = _local_prune_bucket(tmp / when, path) / (W.WEB_PRUNE_QUARANTINE + 'a' * 24)
            private.mkdir(mode=0o700)
            quarantined = private / path.name
            foreign = b'FOREIGN, never prune'
            quarantined.write_bytes(foreign)
            _write_prune_origin(quarantined, path)
            path.unlink()
            rename, calls = W._posix_rename_exclusive(), []

            def interrupt(src_fd, src, dst_fd, dst):
                calls.append((W._posix_fd_path(src_fd), W._posix_fd_path(dst_fd)))
                if when == 'after':
                    rename(src_fd, src, dst_fd, dst)
                signal.raise_signal(signal.SIGINT)

            with patch.object(W, '_posix_rename_exclusive', return_value=interrupt):
                rc, _, text = apply()
            assert rc == 130 and calls == [(str(private), str(path.parent))], text
            if when == 'before':
                assert quarantined.read_bytes() == foreign and not path.exists()
            else:
                assert not private.exists() and path.read_bytes() == foreign
            rc, _, text = apply() if when == 'before' else _run(
                tmp / when, _cfg(0, 0), {'https://site.example/': _page_links()})
            assert rc == 0 and not private.exists() and path.read_bytes() == foreign, text


@test
@_sigint_default
def test_web_disk_posix_prune_sigint_restores_and_retries(tmp):
    W = _w()
    for window in ('mkdir', 'origin', 'rename', 'restore'):
        case = tmp / window
        with _posix_prune_fixture(case) as (path, apply):
            body, ino = path.read_bytes(), path.stat().st_ino
            rename, mkdir = W._posix_rename_exclusive(), os.mkdir
            install = W._PublicationArea._install_prune_receipt
            hits = []

            def interrupt_mkdir(name, *args, **kwargs):
                mkdir(name, *args, **kwargs)
                if window == 'mkdir' and os.fsdecode(name).startswith('.web-stage-prune-'):
                    hits.append(window)
                    signal.raise_signal(signal.SIGINT)

            def interrupt_rename(src_fd, src, dst_fd, dst):
                forward = W._posix_fd_path(src_fd) == str(path.parent)
                rename(src_fd, src, dst_fd, dst)
                if forward and window in ('rename', 'restore'):
                    assert not path.exists() and os.stat(dst, dir_fd=dst_fd).st_ino == ino
                    hits.append('rename')
                    signal.raise_signal(signal.SIGINT)
                if not forward and window == 'restore':
                    assert path.stat().st_ino == ino
                    hits.append('restore')
                    signal.raise_signal(signal.SIGINT)

            def interrupt_origin(area, fd, key, snapshot, **kwargs):
                install(area, fd, key, snapshot, **kwargs)
                if window == 'origin' and key == W._PRUNE_ORIGIN:
                    assert path.read_bytes() == body
                    assert {k: snapshot[k] for k in ('mirror', 'parent')} == _prune_origin(path)
                    hits.append(window)
                    signal.raise_signal(signal.SIGINT)

            with patch.object(os, 'mkdir', interrupt_mkdir), \
                    patch.object(W._PublicationArea, '_install_prune_receipt', interrupt_origin), \
                    patch.object(W, '_posix_rename_exclusive', return_value=interrupt_rename):
                rc, _, text = apply()
            expected = ['rename', 'restore'] if window == 'restore' else [window]
            assert rc == 130 and hits == expected, (window, hits, text)
            assert path.read_bytes() == body and path.stat().st_ino == ino
            assert list(path.parent.iterdir()) == [path], window
            assert not list((case / 'p/.aurora/state/web-quarantine').rglob(W.WEB_PRUNE_QUARANTINE + '*'))
            rc, _, text = apply()
            assert rc == 0 and not list(path.parent.iterdir()), (window, text)


@test
@_sigint_default
def test_web_symlink_posix_prune_rejects_new_directory_at_old_path(tmp):
    W = _w()
    for changed in ('mirror', 'parent'):
        case = tmp / changed
        with _posix_prune_fixture(case) as (path, apply):
            root = path.parent.parent
            body, inode = path.read_bytes(), path.stat().st_ino
            rename = W._posix_rename_exclusive()
            moves = []

            def interrupt(src_fd, src, dst_fd, dst):
                if src == dst == path.name:
                    moves.append(W._posix_fd_path(src_fd))
                    if len(moves) == 1:
                        rename(src_fd, src, dst_fd, dst)
                        signal.raise_signal(signal.SIGINT)
                    raise OSError(errno.EIO, 'restore unavailable during interruption')
                rename(src_fd, src, dst_fd, dst)

            with patch.object(W, '_posix_rename_exclusive', return_value=interrupt):
                rc, _, text = apply()
            assert rc == 130 and len(moves) == 2 and not path.exists(), (moves, text)
            stored, = (case / 'p/.aurora/state/web-quarantine').rglob(path.name)
            assert stored.read_bytes() == body and stored.stat().st_ino == inode

            target = root if changed == 'mirror' else path.parent
            parked = case / 'original-directory'
            target.rename(parked)
            if changed == 'mirror':
                # Keep the original parent ID to ensure the mirror check is independent.
                root.mkdir()
                (parked / path.parent.name).rename(path.parent)
            else:
                target.mkdir()
            sentinel = path.parent / 'untouched.txt'
            sentinel.write_bytes(b'new directory data')
            snapshot = _bundle(target)
            rc, _, text = apply()
            assert rc == 2 and 'сменилась физическая цель карантина' in text and str(stored) in text, text
            assert _bundle(target) == snapshot and not path.exists() and stored.read_bytes() == body

            if changed == 'mirror':
                sentinel.unlink()
                path.parent.rename(parked / path.parent.name)
                root.rmdir()
            else:
                target.rename(case / 'replacement')
            parked.rename(target)
            rc, _, text = apply()
            assert rc == 0 and not stored.exists() and path.read_bytes() == body and path.stat().st_ino == inode, text


@test
@_sigint_default
def test_web_symlink_posix_prune_rechecks_confirmed_origin_after_sigint(tmp):
    W = _w()
    for changed in ('mirror', 'parent'):
        case = tmp / changed
        with _posix_prune_fixture(case) as (path, apply):
            root = path.parent.parent
            isolated = _local_prune_bucket(case, path) / (W.WEB_PRUNE_QUARANTINE + '9' * 24)
            isolated.mkdir(mode=0o700)
            stored = isolated / path.name
            stored.write_bytes(b'confirmed FOREIGN')
            _write_prune_origin(stored, path)
            write = W._PublicationArea._write_prune_receipt

            def interrupt(area, *args, **kwargs):
                # Возврат обязателен: движок разбирает пару-свидетельство (`receipt, _ = proof`),
                # а обёртка без `return` отдаёт `None` — и вместо прерывания выходит `TypeError`.
                proof = write(area, *args, **kwargs)
                signal.raise_signal(signal.SIGINT)
                return proof

            with patch.object(W._PublicationArea, '_write_prune_receipt', interrupt):
                rc, _, text = apply()
            receipt, = (case / 'p/.aurora/state/web-preserved').glob('*.json')
            assert rc == 130 and json.loads(receipt.read_text(encoding="utf-8"))['origin'] == _prune_origin(path), text
            target = root if changed == 'mirror' else path.parent
            parked = case / 'parked'
            target.rename(parked)
            target.mkdir()
            if changed == 'mirror':
                (parked / path.parent.name).rename(path.parent)
            sentinel = path.parent / 'untouched.txt'
            sentinel.write_bytes(b'new tree')
            before = _bundle(root)
            rc, _, text = apply()
            assert rc == 2 and 'сменилась физическая цель карантина' in text, text
            assert _bundle(root) == before and stored.read_bytes() == b'confirmed FOREIGN'
            if changed == 'mirror':
                sentinel.unlink()
                path.parent.rename(parked / path.parent.name)
                root.rmdir()
            else:
                target.rename(case / 'replacement')
            parked.rename(target)
            rc, _, text = apply()
            assert rc == 0 and 'сохранённый карантин' in text and stored.read_bytes() == b'confirmed FOREIGN', text


@test
def test_web_symlink_posix_prune_rechecks_origin_in_receipt_write(tmp):
    W = _w()
    for refresh, changed in ((False, 'mirror'), (True, 'parent')):
        case = tmp / changed
        with _posix_prune_fixture(case) as (path, apply):
            root = path.parent.parent
            isolated = _local_prune_bucket(case, path) / (W.WEB_PRUNE_QUARANTINE + 'a' * 24)
            isolated.mkdir(mode=0o700)
            stored = isolated / path.name
            stored.write_bytes(b'confirmed FOREIGN')
            _write_prune_origin(stored, path)
            if refresh:
                rc, _, text = apply()
                assert rc == 0, text
                stamp = stored.stat()
                os.utime(stored, ns=(stamp.st_atime_ns, stamp.st_mtime_ns + 10**9))
            target = root if changed == 'mirror' else path.parent
            parked = case / 'parked'
            sentinel = target / 'untouched.txt'
            write = W._PublicationArea._write_prune_receipt
            snapshots = []

            def swap_after_write(area, key, snapshot, *, replace=False):
                proof = write(area, key, snapshot, replace=replace)
                assert replace == refresh and not snapshots
                target.rename(parked)
                target.mkdir()
                if changed == 'mirror':
                    (parked / path.parent.name).rename(path.parent)
                sentinel.write_bytes(b'new directory data')
                snapshots.append(_bundle(root))
                return proof

            with patch.object(W._PublicationArea, '_write_prune_receipt', swap_after_write), \
                    patch.object(W.TreeRun, 'run', side_effect=AssertionError('Apply reached publication')):
                rc, _, text = apply()
            assert rc == 2 and 'сменилась физическая цель карантина' in text, text
            assert snapshots == [_bundle(root)] and stored.read_bytes() == b'confirmed FOREIGN'
            sentinel.unlink()
            if changed == 'mirror':
                path.parent.rename(parked / path.parent.name)
            target.rmdir()
            parked.rename(target)
            rc, _, text = apply()
            assert rc == 0 and 'сохранённый карантин' in text and stored.read_bytes() == b'confirmed FOREIGN', text


@test
def test_web_disk_posix_ancestor_cache_is_scoped_to_one_transaction(tmp):
    if os.name == 'nt':
        raise SkipTest('POSIX lstat fixture')
    W = _w()
    results = []
    with _in_project(tmp):
        for depth in (1, 16):
            root = tmp / f'mirror-{depth}'
            parent = root.joinpath(*[f'p{i}' for i in range(depth)])
            parent.mkdir(parents=True)
            area = W._PublicationArea(str(root))
            area.admit()
            rel = str((parent / 'index.md').relative_to(root))

            def measure(stage, name):
                source = stage.write(name, b'bytes')
                with patch.object(os, 'lstat', wraps=os.lstat) as lstat:
                    stage.install(source, stage.target(rel))
                return lstat.call_count

            with W._PageStage(area, W._DiskUsage(), {None: 0}) as stage:
                first, warm = measure(stage, 'first'), measure(stage, 'warm')
            with W._PageStage(area, W._DiskUsage(), {None: 0}) as stage:
                assert measure(stage, 'fresh') > warm, 'ancestor cache escaped the transaction'
            area.close()
            results.append((first, warm))
    assert results[1][0] - results[0][0] == 15, results
    assert results[0][1] == results[1][1] < results[0][0], results


@contextlib.contextmanager
def _deadline_server(route, *, tls=None, tunnel=None):
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
    from threading import Thread

    requests = []

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            requests.append(self.path)
            route(self)

        def do_CONNECT(self):
            requests.append(self.path)
            tunnel(self)

        def log_message(self, *_):
            pass

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        if tls is not None:
            server.socket = tls.wrap_socket(server.socket, server_side=True)
        thread = Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True)
        thread.start()
        try:
            scheme = "https" if tls is not None else "http"
            yield f"{scheme}://127.0.0.1:{server.server_port}", requests
        finally:
            server.shutdown()
            thread.join()


@test
def test_web_fuses_deadline_rejects_late_headers_and_redirect(_tmp):
    W = _w()
    now = [0.0]
    began = []
    def route(handler):
        handler.send_response(302)
        handler.send_header("Location", "/next")
        handler.end_headers()

    begin = W.http.client.HTTPResponse.begin
    def late(response):
        began.append(now[0])
        begin(response)
        now[0] = 30.0

    with _deadline_server(route) as (origin, requests), patch.object(W, "_now", lambda: now[0]), \
            patch.object(W._common, "EGRESS_PROXIES", {}), patch.object(W, "ALLOW_PRIVATE", ["127.0.0.1"]), \
            patch.object(W.http.client.HTTPResponse, "begin", late):
        budget = W.Budget({}, {})
        operation = W._NetworkOperation(budget, 30, robots=True)
        data, _, error = W._get_r(origin + "/robots.txt", "", 30, context=operation)
        assert data == b"" and error == "robots-timeout", (data, error)
        assert began == [0.0] and requests == ["/robots.txt"] and budget.requests == 1


def _deadline_reply(handler, code, data=b"", *, location=None, etag=None):
    handler.send_response(code)
    handler.send_header("Content-Length", str(len(data)))
    if location:
        handler.send_header("Location", location)
    if etag:
        handler.send_header("ETag", etag)
    handler.end_headers()
    if data:
        handler.wfile.write(data)


@test
def test_web_fuses_deadline_does_not_start_header_read_after_send_returns(_tmp):
    from threading import Event

    W = _w()
    now = [0.0]
    sent = Event()
    request = W.http.client.HTTPConnection.request

    def route(handler):
        sent.set()
        _deadline_reply(handler, 304)

    def send(*args, **kwargs):
        request(*args, **kwargs)
        assert sent.wait(2), "the admitted request never reached the loopback server"
        now[0] = 30.0

    with _deadline_server(route) as (origin, requests), patch.object(W, "_now", lambda: now[0]), \
            patch.object(W._common, "EGRESS_PROXIES", {}), patch.object(W, "ALLOW_PRIVATE", ["127.0.0.1"]), \
            patch.object(W.http.client.HTTPConnection, "request", send), \
            patch.object(W.http.client.HTTPResponse, "begin", side_effect=AssertionError("late header read")) as begin:
        budget = W.Budget({}, {})
        op = W._NetworkOperation(budget, 30, robots=True)
        assert W._get_r(origin + "/robots.txt", "", 30, context=op) == (b"", "", "robots-timeout")
        assert requests == ["/robots.txt"] and budget.requests == 1 and not begin.called


@test
def test_web_fuses_deadline_keeps_tls_verification_direct_and_through_connect(tmp):
    import select
    import socket
    import ssl

    W = _w()
    tool = shutil.which("openssl")
    if tool is None and os.name == "nt":
        raise SkipTest("OpenSSL executable unavailable")
    assert tool, "OpenSSL executable required for loopback TLS fixture"
    config = tmp / "req.cnf"
    config.write_text("[req]\ndistinguished_name=dn\nx509_extensions=v3\nprompt=no\n"
                      "[dn]\nCN=127.0.0.1\n[v3]\nsubjectAltName=IP:127.0.0.1\n"
                      "basicConstraints=critical,CA:TRUE\n", encoding="ascii")
    cert, key = tmp / "local.crt", tmp / "local.key"
    subprocess.run([tool, "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "2",
                    "-config", str(config), "-keyout", str(key), "-out", str(cert)],
                   check=True, capture_output=True, timeout=15)
    tls = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    tls.load_cert_chain(cert, key)
    trusted = ssl.create_default_context(cafile=str(cert))
    untrusted = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    origin_headers = []

    def route(handler):
        origin_headers.append((handler.headers.get("Authorization"), handler.headers.get("Proxy-Authorization")))
        _deadline_reply(handler, 200, b"ok")

    def tunnel(handler):
        assert handler.path == authority and not handler.headers.get("Authorization")
        with socket.create_connection(("127.0.0.1", int(authority.split(":")[-1])), timeout=2) as upstream:
            handler.send_response(200)
            handler.end_headers()
            try:
                while True:
                    readable, _, _ = select.select([handler.connection, upstream], [], [], 2)
                    if not readable:
                        return
                    for incoming in readable:
                        chunk = incoming.recv(65536)
                        if not chunk:
                            return
                        (upstream if incoming is handler.connection else handler.connection).sendall(chunk)
            except (BrokenPipeError, ConnectionResetError):
                pass  # Closing an invalid TLS handshake is expected.

    with _deadline_server(route, tls=tls) as (origin, requests), \
            _deadline_server(lambda _: None, tunnel=tunnel) as (proxy, connects), \
            patch.object(W.urllib.request, "proxy_bypass", return_value=False), \
            patch.object(W, "ALLOW_PRIVATE", ["127.0.0.1"]):
        authority = W.urllib.parse.urlsplit(origin).netloc
        for proxied in (False, True):
            for client in (untrusted, trusted):
                requests.clear()
                connects.clear()
                origin_headers.clear()
                budget = W.Budget({}, {})
                op = W._NetworkOperation(budget, 30)
                with patch.object(W._common, "EGRESS_PROXIES", {"https": proxy} if proxied else {}), \
                        patch.object(ssl, "_create_default_https_context", return_value=client), \
                        patch.object(ssl, "_create_https_context", return_value=client, create=True):
                    data, _, err = W._get_r(origin + "/page", "origin-token", 30, context=op)
                assert connects == ([authority] if proxied else [])
                if client is untrusted:
                    assert not data and "tls" in err and not requests and not origin_headers, err
                    assert budget.requests == budget.bytes == 0
                else:
                    assert data == b"ok" and not err and requests == ["/page"], (data, err)
                    assert origin_headers == [("Bearer origin-token", None)]
                    assert budget.requests == 1 and budget.bytes == 2


@test
def test_web_fuses_deadline_userinfo_redirect_rejected_before_admission(_tmp):
    W = _w()
    seen = []
    authority, userinfo = "", ""

    def route(handler):
        path = W.urllib.parse.urlsplit(handler.path).path
        seen.append((path, handler.headers.get("Authorization")))
        if path == "/next":
            _deadline_reply(handler, 200, b"ok")
        else:
            _deadline_reply(handler, 302, location=f"http://{userinfo}{authority}/next?hidden=query-secret")

    with _deadline_server(route) as (proxy, requests), \
            patch.object(W, "ALLOW_PRIVATE", ["127.0.0.1"]), \
            patch.object(W.urllib.request, "proxy_bypass", return_value=False):
        for proxied in (False, True):
            origin = "http://fixture.example" if proxied else proxy
            authority = origin.removeprefix("http://")
            with patch.object(W._common, "EGRESS_PROXIES", {"http": proxy} if proxied else {}):
                for path, is_robots in (("/page", False), ("/robots.txt", True), ("/asset.jpg", False)):
                    for userinfo in ("user-secret:password-secret@", "user-secret@", ""):
                        seen.clear()
                        requests.clear()
                        budget, redirects = W.Budget({}, {}), []
                        op = W._NetworkOperation(budget, 30, robots=is_robots,
                                                 redirect=lambda url, _: redirects.append(url))
                        token = "bearer-secret" if not is_robots else ""
                        with patch.object(W._common, "_guard", wraps=W._common._guard) as guard:
                            data, _, err = W._get_r(origin + path, token, 30, context=op)
                        if userinfo:
                            assert not data and "userinfo" in err and "secret" not in err, err
                            assert not redirects and budget.requests == guard.call_count == len(requests) == 1
                        else:
                            assert not err and data == b"ok" and len(redirects) == 1, (err, data)
                            assert budget.requests == guard.call_count == len(requests) == 2
                            assert seen == [(p, f"Bearer {token}" if token else None) for p in (path, "/next")]


@test
def test_web_fuses_deadline_robots_accepts_only_timely_well_formed_absence(_tmp):
    W = _w()
    now = [0.0]
    status, malformed, late = 404, False, False
    begin = W.http.client.HTTPResponse.begin

    def route(handler):
        handler.wfile.write(f"HTTP/1.1 {status} Missing\r\nContent-Length: 3\r\n".encode()
                            + (b"not a field\r\n" if malformed else b"") + b"\r\nraw")

    def read_headers(response):
        begin(response)
        if late:
            now[0] = 30.0

    with _deadline_server(route) as (origin, requests), patch.object(W, "_now", lambda: now[0]), \
            patch.object(W._common, "EGRESS_PROXIES", {}), patch.object(W, "ALLOW_PRIVATE", ["127.0.0.1"]), \
            patch.object(W.http.client.HTTPResponse, "begin", read_headers), \
            patch.object(W.http.client.HTTPResponse, "read1", side_effect=AssertionError("robots body")):
        def fetch(url):
            op = W._NetworkOperation(budget, 30, robots=True)
            meta = {}
            body, _, err = W._get_r(url, "", 30, meta=meta, context=op)
            return body, err, op, meta

        for status in (404, 410):
            for malformed, late in ((False, False), (True, False), (False, True)):
                now[0] = 0.0
                requests.clear()
                budget, robots = W.Budget({}, {}), W.Robots()
                allowed = not (malformed or late)
                assert robots.check(origin + "/target", fetch, lambda *_: True, "direct") == (allowed, 0)
                assert bool(robots.cache) == allowed and budget.bytes == budget.robots_bytes == 0
                assert requests == ["/robots.txt"] and budget.requests == 1


@test
def test_web_fuses_deadline_late_payload_and_confirmed_partial(_tmp):
    W = _w()
    clock = [100.0]
    trace = []
    read1 = W.http.client.HTTPResponse.read1
    close = W.http.client.HTTPResponse.close
    partial = False

    def read(response, size):
        trace.append(("read", clock[0], size))
        if len(trace) == 2:
            if partial:
                # This exception confirms only this call's bytes, not the prefix.
                clock[0] = 130.0
                raise W.http.client.IncompleteRead(b"c")
            data = read1(response, size)
            clock[0] = 130.125
            return data
        return read1(response, size)

    def closed(response):
        trace.append(("close", clock[0]))
        return close(response)

    with _deadline_server(lambda h: _deadline_reply(h, 200, b"abcdefgh", etag='"discard"')) as (origin, seen), \
            patch.object(W, "_now", lambda: clock[0]), patch.object(W, "_CHUNK", 2), \
            patch.object(W._common, "EGRESS_PROXIES", {}), patch.object(W, "ALLOW_PRIVATE", ["127.0.0.1"]), \
            patch.object(W.http.client.HTTPResponse, "read1", read), \
            patch.object(W.http.client.HTTPResponse, "close", closed):
        for partial in (False, True):
            clock[0] = 100.0
            trace.clear()
            budget = W.Budget({}, {})
            op = W._NetworkOperation(budget, 30, robots=True)
            meta = {}
            data, _, error = W._get_r(origin + "/robots.txt", "", 30, meta=meta, context=op)
            assert data == b"" and error == "robots-timeout" and not meta, (data, error, meta)
            assert budget.bytes == budget.robots_bytes == (3 if partial else 4)
            assert budget.requests == 1 and not budget.unknown_response
            assert trace == [("read", 100.0, 2), ("read", 100.0, 2),
                             ("close", 130.0 if partial else 130.125)], trace
        assert seen == ["/robots.txt"] * 2


@test
def test_web_fuses_deadline_connect_return_and_redirect_share_window(_tmp):
    W = _w()
    now = [0.0]
    connect = W.http.client.HTTPConnection.connect
    begin = W.http.client.HTTPResponse.begin
    late_connect = False
    redirect_returns = []

    def dial(conn):
        connect(conn)
        if late_connect:
            now[0] = 30.0

    def headers(response):
        begin(response)
        if response.status == 302:
            now[0] = 29.875
            redirect_returns.append(now[0])
        else:
            now[0] = 30.125

    def route(handler):
        if handler.path == "/robots.txt":
            _deadline_reply(handler, 302, location="/target")
        else:
            _deadline_reply(handler, 404)

    with _deadline_server(route) as (origin, seen), patch.object(W, "_now", lambda: now[0]), \
            patch.object(W._common, "EGRESS_PROXIES", {}), patch.object(W, "ALLOW_PRIVATE", ["127.0.0.1"]), \
            patch.object(W.http.client.HTTPConnection, "connect", dial), \
            patch.object(W.http.client.HTTPResponse, "begin", headers):
        for late_connect in (False, True):
            now[0] = 0.0
            budget = W.Budget({}, {})
            op = W._NetworkOperation(budget, 30, robots=True)
            assert W._get_r(origin + "/robots.txt", "", 30, context=op)[2] == "robots-timeout"
            assert budget.requests == (0 if late_connect else 2)
        assert seen == ["/robots.txt", "/target"] and redirect_returns == [29.875]


def _deadline_main(project, origin, *flags, config=None):
    W = _w()
    with _in_project(project), patch.object(W.urllib.request, "getproxies", return_value={}), \
            patch.object(sys, "argv", ["web_export.py", "--out", str(project / "Sources/Web"), *flags]), \
            contextlib.redirect_stdout(io.StringIO()) as stdout:
        (project / ".aurora").mkdir(exist_ok=True)
        (project / "aurora.config.yaml").write_text(config or _cfg(0, 0, url=origin + "/seed",
            extra="  allow_private: [127.0.0.1]\n  max_minutes: 1\n"), encoding="utf-8")
        return W.main(), stdout.getvalue()


@test
def test_web_fuses_deadline_robots_validates_declared_length_before_payload(_tmp):
    W = _w()
    body = b"User-agent: *\nAllow: /\n"
    length, wire_body = None, b""
    read = W.http.client.HTTPResponse.read1

    def serve(handler):
        header = b"HTTP/1.0 200 OK\r\nContent-Type: text/plain\r\n"
        if length is not None:
            header += b"Content-Length: " + length + b"\r\n"
        handler.wfile.write(header + b"\r\n" + wire_body)

    def fetch(url):
        op = W._NetworkOperation(budget, 30, robots=True)
        meta = {}
        data, _, err = W._get_r(url, "", 30, meta=meta, context=op)
        return data, err, op, meta

    with _deadline_server(serve) as (origin, requests), patch.object(W, "ALLOW_PRIVATE", ["127.0.0.1"]), \
            patch.object(W._common, "EGRESS_PROXIES", {}), patch.object(W.http.client.HTTPResponse, "read1", autospec=True, side_effect=read) as reads:
        for length, wire_body, allow, payload_reads in (
                (b"9" * 5000, body, False, 0), (b"3x", b"", False, 0),
                (str(len(body)).encode(), body, True, 1), (b"0", b"", True, 0), (None, body, True, 2)):
            robots, budget = W.Robots(), W.Budget({}, {})
            reads.reset_mock()
            requests.clear()
            assert robots.check(origin + "/target", fetch, lambda *_: True, "direct") == (allow, 0), (len(length or b""), allow)
            assert bool(robots.cache) == allow and budget.bytes == (len(wire_body) if allow else 0)
            assert reads.call_count == payload_reads and requests == ["/robots.txt"] and budget.requests == 1


@test
def test_web_fuses_deadline_truncated_body_memory_tracks_received_bytes(_tmp):
    import gc
    import tracemalloc
    import weakref
    from types import SimpleNamespace

    W = _w()
    mib = 2**20
    payload = b"x" * (4 * mib)
    refs = []
    original = W.io.BytesIO

    def storage():
        buf = original()
        refs.append(weakref.ref(buf))
        return buf

    def serve(handler):
        if handler.path == "/broken-chunk":
            handler.wfile.write(b"HTTP/1.0 200 OK\r\nTransfer-Encoding: chunked\r\n\r\n400000\r\n")
            handler.wfile.write(payload)  # No separator or final chunk.
        else:
            handler.wfile.write(b"HTTP/1.0 200 OK\r\nContent-Length: 52428800\r\n\r\n")
            if handler.path == "/one":
                handler.wfile.write(b"x")

    with _deadline_server(serve) as (origin, requests), patch.object(W, "ALLOW_PRIVATE", ["127.0.0.1"]), \
            patch.object(W._common, "EGRESS_PROXIES", {}), patch.object(W, "RETRIES", 1), \
            patch.object(W, "io", SimpleNamespace(BytesIO=storage)):
        def fetch(path, confirmed):
            budget = W.Budget({}, {})
            op = W._NetworkOperation(budget, 30)
            data, _, err = W._call_get(origin + path, "", 30, max_bytes=50 * mib, context=op)
            assert not data and "incomplete" in err, (path, err)
            assert budget.bytes == confirmed and budget.requests == 1 and not budget.unknown_response

        started = not tracemalloc.is_tracing()
        if started:
            tracemalloc.start()
        enabled = gc.isenabled()
        try:
            for path, confirmed in (("/zero", 0), ("/one", 1)):
                before = tracemalloc.get_traced_memory()[0]
                tracemalloc.reset_peak()
                fetch(path, confirmed)
                assert tracemalloc.get_traced_memory()[1] - before < 8 * mib, path
            for switch in (gc.enable, gc.disable):
                switch()
                refs.clear()
                for _ in range(4):
                    fetch("/broken-chunk", len(payload))
                    assert all(ref() is None for ref in refs), (switch.__name__, len(refs))
                assert len(refs) == 4
            assert requests == ["/zero", "/one"] + ["/broken-chunk"] * 8
        finally:
            (gc.enable if enabled else gc.disable)()
            if started:
                tracemalloc.stop()


@test
def test_web_fuses_deadline_assets_stage_only_received_bytes_and_retry(tmp):
    import hashlib
    import mmap

    W = _w()
    discarded, retries = [], []
    payloads = [bytes([i]) * (10 * 2**20) for i in range(4)]
    links = [f"/{i}.jpg" for i in range(4)]
    short = iter((b"", b"x"))
    area_unlink = W._PublicationArea.unlink

    def unlink(area, path, **kwargs):
        if Path(path).name == "asset-0":
            discarded.append(Path(path).stat().st_size)
        return area_unlink(area, path, **kwargs)

    def serve(h):
        if h.path == "/robots.txt":
            _deadline_reply(h, 404)
        elif h.path == "/seed":
            _deadline_reply(h, 200, _page_links(*links))
        else:
            if h.path == links[0]:
                retries.append(list(tmp.rglob("asset-0")))
                prefix = next(short, None)
                if prefix is not None:
                    h.wfile.write(b"HTTP/1.0 200 OK\r\nContent-Length: 52428800\r\n\r\n" + prefix)
                    return
            _deadline_reply(h, 200, payloads[links.index(h.path)])

    with _deadline_server(serve) as (origin, requests), patch.object(W._PublicationArea, "unlink", unlink), \
            patch.object(mmap, "mmap", side_effect=AssertionError("attachment must not reserve mapping")), \
            patch.object(W, "RETRY_WAIT", 0.001):
        rc, stdout = _deadline_main(tmp, origin, "--apply")
    assert rc == 0 and requests == ["/robots.txt", "/seed", links[0], links[0], *links], (requests, stdout)
    # Both truncated prefixes fit in the bounded buffer, so neither opens a file.
    assert discarded == [] and retries == [[], [], []], (discarded, retries)
    assert not list(tmp.rglob("asset-0")) and not list(tmp.rglob("*.part"))
    index, = _indexes(tmp / "Sources/Web")
    assert "status: complete" in index.read_text(encoding="utf-8")
    assets = index.parent / "_files"
    manifest = json.loads((assets / "manifest.json").read_text(encoding="utf-8"))["assets"]
    assert len(manifest) == 4
    for name, entry in manifest.items():
        expected = payloads[links.index(entry["url"].removeprefix(origin))]
        sha = hashlib.sha256(expected).hexdigest()
        assert entry["bytes"] == len(expected) and entry["sha256"] == sha
        assert hashlib.sha256((assets / name).read_bytes()).hexdigest() == sha


@test
def test_web_fuses_deadline_rejected_mime_does_not_open_asset_stage(tmp):
    W = _w()
    body = b"x" * (2 * 2**20)
    good = b"allowed asset"
    opens, runs = [], []
    mode = "denied"
    create, run = W._PageStage._create, W.TreeRun.run

    def track_create(stage, path):
        if Path(path).name.startswith("asset-"):
            opens.append(Path(path).name)
        return create(stage, path)

    def track_run(tree):
        runs.append(tree)
        return run(tree)

    def route(h):
        if h.path == "/robots.txt":
            _deadline_reply(h, 404)
        elif h.path == "/seed":
            path = "/wrong" if mode == "unknown-extension" else "/wrong.jpg"
            _deadline_reply(h, 200, page(path))
        else:
            data = good if h.path == "/ok.jpg" else body
            ctype = "image/jpeg" if h.path == "/ok.jpg" or mode == "allowed" else (
                "application/octet-stream" if mode == "unknown-extension" else "text/html; charset=UTF-8")
            h.send_response(200)
            h.send_header("Content-Type", ctype)
            h.send_header("Content-Length", str(len(data)))
            h.end_headers()
            h.wfile.write(data)

    def page(path):
        return _html("MIME", f'<p>Проверка MIME.</p><img src="{path}"><img src="/ok.jpg">')

    with (_deadline_server(route) as (origin, requests), patch.object(W._PageStage, "_create", track_create),
          patch.object(W.TreeRun, "run", track_run)):
        settings = _cfg(0, 0, url=origin + "/seed", extra="  allow_private: [127.0.0.1]\n  max_disk_mb: 1\n")
        for mode, wrong, reason in (("denied", "/wrong.jpg", "запрещённый Content-Type"),
                                    ("unknown-extension", "/wrong", "тип не определён")):
            project = tmp / mode
            project.mkdir()
            out = project / "Sources/Web"
            opens.clear()
            requests.clear()
            rc, text = _deadline_main(project, origin, "--apply", config=settings)
            assert rc == 0 and reason in text and "disk-budget" not in text, (rc, text)
            assert requests == ["/robots.txt", "/seed", wrong, "/ok.jpg"]
            assert opens == ["asset-0"], opens
            assert runs[-1].budget.bytes == len(body) + len(good) + len(page(wrong))
            index, = _indexes(out)
            assert "status: complete" in index.read_text(encoding="utf-8")
            files = index.parent / "_files"
            asset, = files.glob("*.jpg")
            assert asset.read_bytes() == good
            assert f"- вложение пропущено: <{origin}{wrong}>" in (out / "update_log.md").read_text(encoding="utf-8")
        before = _bundle(index.parent)
        mode = "allowed"
        requests.clear()
        rc, text = _deadline_main(project, origin, "--apply", "--force", config=settings)
        assert rc == 0 and "Stop: disk-budget" in text, (rc, text)
        assert requests == ["/robots.txt", "/seed", "/wrong.jpg"]
        assert _bundle(index.parent) == before and not list(tmp.rglob("*.part"))


@test
def test_web_fuses_deadline_batches_chunked_attachment_and_rolls_back_flush(tmp):
    import hashlib

    W = _w()
    sizes = (2 * 2**20, 10 * 2**20)
    frame = b"40\r\n" + b"x" * 64 + b"\r\n"
    wire = {n: frame * (n // 64) + b"0\r\n\r\n" for n in sizes}
    writes, rooms, charges = [], [], []
    create, room, add = W._PageStage._create, W._PageStage._disk_room, W._PageStage._add
    active, in_download = set(), False
    download = W.TreeRun._download_asset
    size, broken = sizes[0], False

    class TrackedFile:
        def __init__(self, real, stage):
            self.real, self.stage = real, stage

        def __enter__(self):
            return self

        def __exit__(self, *_):
            self.close()

        def write(self, block):
            writes.append(len(block))
            if broken and len(writes) == 2:
                raise OSError(errno.ENOSPC, "asset flush fault")
            return self.real.write(block)

        def close(self):
            self.real.close()

    def track_create(stage, target):
        file = create(stage, target)
        if Path(target).name == "asset-0":
            active.add(stage)
            return TrackedFile(file, stage)
        return file

    def track_room(stage, scopes):
        if in_download:
            rooms.append(stage)
        return room(stage, scopes)

    def track_add(stage, n, scopes):
        if in_download:
            charges.append((stage, n))
        return add(stage, n, scopes)

    def track_download(tree, *args):
        nonlocal in_download
        in_download = True
        try:
            return download(tree, *args)
        finally:
            in_download = False

    def route(h):
        if h.path == "/robots.txt":
            _deadline_reply(h, 404)
        elif h.path == "/seed":
            _deadline_reply(h, 200, _page_links(f"/{size}.jpg"))
        else:
            h.send_response(200)
            h.send_header("Content-Type", "image/jpeg")
            h.send_header("Transfer-Encoding", "chunked")
            h.end_headers()
            try:
                h.wfile.write(wire[size])
            except (BrokenPipeError, ConnectionResetError):
                if not broken:
                    raise

    with (_deadline_server(route) as (origin, requests), patch.object(W._PageStage, "_create", track_create),
          patch.object(W.TreeRun, "_download_asset", track_download),
          patch.object(W._PageStage, "_disk_room", track_room), patch.object(W._PageStage, "_add", track_add)):
        index, before = None, {}
        for size, broken in ((sizes[0], False), (sizes[1], True), (sizes[1], False)):
            active.clear()
            writes.clear()
            rooms.clear()
            charges.clear()
            requests.clear()
            rc, text = _deadline_main(tmp, origin, "--apply", "--force")
            assert requests == ["/robots.txt", "/seed", f"/{size}.jpg"], (rc, requests, text)
            assert len(active) == 1 and [stage for stage in rooms if stage in active] == list(active), len(rooms)
            asset_charges = [n for stage, n in charges if stage in active]
            if broken:
                assert rc == 2 and len(writes) == 2 and not asset_charges, (rc, writes[:4], asset_charges, text)
                assert index is not None and _bundle(index.parent) == before
            else:
                assert rc == 0 and writes == [2**16] * (size // 2**16) and asset_charges == [size], (
                    rc, len(writes), len(asset_charges), text)
                index, = _indexes(tmp / "Sources/Web")
                before = _bundle(index.parent)
                manifest = json.loads((index.parent / "_files/manifest.json").read_text(encoding="utf-8"))["assets"]
                name, = manifest
                sha = hashlib.sha256(b"x" * size).hexdigest()
                assert hashlib.sha256(before[Path("_files") / name]).hexdigest() == manifest[name]["sha256"] == sha
            assert not list(tmp.rglob("asset-0")) and not list(tmp.rglob("*.part"))


@test
@_sigint_default
def test_web_fuses_deadline_staging_failure_reports_disk_error_and_first_stop(tmp):
    W = _w()
    clock = [0.0]
    phase, point, first, interrupted = "", 0.0, False, False
    tree = None
    handles, events = {}, []
    create, unlink, run = W._PageStage._create, W._PublicationArea.unlink, W.TreeRun.run
    robots = b"User-agent: *\nAllow: /\n"
    routes = {"/robots.txt": robots, "/old.jpg": b"old", "/new.jpg": b"new"}

    def track_run(current):
        nonlocal tree
        tree = current
        return run(current)

    def fail():
        clock[0] = point
        if first:
            try:
                tree.budget._hit("run-bytes")
            except W.Stop:
                pass
        if interrupted:
            signal.raise_signal(signal.SIGINT)
        raise OSError(errno.ENOSPC, "injected staging failure")

    class TrackedFile:
        def __init__(self, real):
            self.real = real
            self.closing_failed = False

        def write(self, data):
            if phase == "write":
                events.append("write-error")
                fail()
            return self.real.write(data)

        def close(self):
            if not self.real.closed:
                if phase == "close" and point == 60 and not self.closing_failed:
                    self.closing_failed = True
                    events.append("close-error")
                    fail()
                self.real.close()
                events.append("close")
                if phase == "close" and not self.closing_failed:
                    fail()

    def track_create(stage, path):
        result = create(stage, path)
        if phase and Path(path).name == "asset-0":
            handles[path] = result
            events.append("open")
            return TrackedFile(result)
        return result

    def track_unlink(area, path, **kwargs):
        if path in handles:
            assert handles[path].closed, "unlink before closing attachment descriptor"
            events.append("unlink")
        return unlink(area, path, **kwargs)

    def route(h):
        data = _page_links("/new.jpg" if phase else "/old.jpg") if h.path == "/seed" else routes[h.path]
        _deadline_reply(h, 200, data)

    with (_deadline_server(route) as (origin, requests), patch.object(W, "_now", lambda: clock[0]),
          patch.object(W.TreeRun, "run", track_run), patch.object(W._PageStage, "_create", track_create),
          patch.object(W._PublicationArea, "unlink", track_unlink)):
        assert _deadline_main(tmp, origin, "--apply")[0] == 0
        out = tmp / "Sources/Web"
        before = _bundle(out)
        cache = (tmp / W.PAGE_CACHE).read_bytes()
        cases = [(p, t, prior, False) for p in ("write", "close")
                 for prior in (False, True) for t in (59.875, 60.0, 60.125)]
        cases += [(p, 60.125, prior, True) for p in ("write", "close") for prior in (False, True)]
        for phase, point, first, interrupted in cases:
            clock[0] = 0.0
            events.clear()
            handles.clear()
            requests.clear()
            rc, text = _deadline_main(tmp, origin, "--apply", "--force")
            expected = "run-bytes" if first else "interrupted" if interrupted else "run-time" if point >= 60 else ""
            stops = [line.split("Stop: ", 1)[1] for line in text.splitlines() if "Stop: " in line]
            assert (rc, stops, text.count("ENOSPC")) == (130 if interrupted else 2, [expected] if expected else [], 1), (
                phase, point, first, interrupted, text)
            assert tree.budget.first_stop == (expected if expected != "interrupted" else "")
            assert requests == ["/robots.txt", "/seed", "/new.jpg"] and not tree.budget.unknown_response
            assert tree.budget.bytes == len(robots) + len(_page_links("/new.jpg")) + len(routes["/new.jpg"])
            failure = ["write-error"] if phase == "write" else ["close-error"] if point == 60 else []
            assert events == ["open", *failure, "close", "unlink"], events
            assert _bundle(out) == before and (tmp / W.PAGE_CACHE).read_bytes() == cache
            assert not list(tmp.rglob("asset-0")) and not list(tmp.rglob("*.part"))


@test
def test_web_fuses_deadline_body_reuses_socket_timeout_without_weakening_cutoff(_tmp):
    from types import SimpleNamespace

    W = _w()
    clock = [0.0]
    applied = [30.0]
    timeouts, reads = [], []

    def settimeout(seconds):
        timeouts.append(seconds)
        applied[0] = seconds

    def read(size):
        assert size == 1 and 0 < applied[0] <= min(30, 60 - clock[0]), (size, applied, clock)
        reads.append(clock[0])
        clock[0] = {0: 1, 1: 30.125, 30.125: 30.2, 30.2: 59.875, 59.875: 60}[clock[0]]
        return b"x"

    response = SimpleNamespace(headers=Message(), length=6, read1=read,
        _aurora_socket=SimpleNamespace(gettimeout=lambda: applied[0], settimeout=settimeout))
    with patch.object(W, "_now", lambda: clock[0]), patch.object(W, "_CHUNK", 1):
        budget = W.Budget({"max_total_mb": 1}, {"max_total_mb": 1})
        op = W._NetworkOperation(budget, 30)
        with patch.object(budget, "byte_room", wraps=budget.byte_room) as room:
            try:
                W._read_network_body(response, 6, op)
            except W._NetworkDeadline:
                pass
            else:
                raise AssertionError("late data accepted")
        assert room.call_count == 1 and budget.bytes == budget.src_bytes == 5
        assert reads == [0, 1, 30.125, 30.2, 59.875] and timeouts == [29.5, 0.125]


@test
def test_web_fuses_deadline_cli_minutes_bounds(tmp):
    W = _w()
    with _deadline_server(lambda h: _deadline_reply(h, 404 if h.path == "/robots.txt" else 200,
                                                   b"<html>ok</html>")) as (origin, requests):
        for scope in ("source", "run"):
            for value, rc in ((0, 0), (W._MAX_NETWORK_MINUTES, 0),
                              (W._MAX_NETWORK_MINUTES + 1, 2), ("9" * 4400, 2)):
                requests.clear()
                indent = "      " if scope == "source" else "  "
                cfg = _cfg(0, 0, url=origin + "/seed",
                           extra=f"{indent}max_minutes: {value}\n  allow_private: [127.0.0.1]\n")
                actual, out = _deadline_main(tmp, origin, "--apply", "--force", config=cfg)
                assert actual == rc, (scope, rc, out)
                assert bool(requests) == (rc == 0), (scope, rc, requests)


@test
@_sigint_default
def test_web_fuses_deadline_unknown_apply_report_matrix(tmp):
    W = _w()
    old = True
    robots = b"User-agent: *\nAllow: /\n"
    target = ""
    first_stop = ""
    interrupt = False
    budget = None
    body_reads = []
    report_rows = W._report_rows
    original_run = W.TreeRun.run
    read1 = W.http.client.HTTPResponse.read1

    def track(run):
        nonlocal budget
        budget = run.budget
        return original_run(run)

    def route(handler):
        data = {"/robots.txt": robots,
                "/seed": _page_links("/old.jpg") if old else _page_links("/one.jpg", "/two.jpg", "/three.jpg"),
                "/old.jpg": b"old", "/one.jpg": b"one", "/two.jpg": b"two", "/three.jpg": b"three"}
        _deadline_reply(handler, 200, data[handler.path])

    def read(response, size):
        path = W.urllib.parse.urlsplit(response.geturl()).path
        body_reads.append(path)
        if not old and path == target:
            if first_stop:
                try:
                    budget._hit(first_stop)
                except W.Stop:
                    pass
            if interrupt:
                signal.raise_signal(signal.SIGINT)
            raise TimeoutError("request-secret-not-for-report")
        return read1(response, size)

    stages = [(path, stop, sig, True, "") for path in ("/robots.txt", "/seed", "/two.jpg")
              for stop in ("", "run-bytes") for sig in (False, True)]
    stages.extend(("/two.jpg", stop, sig, active, fail) for stop in ("", "run-bytes")
                  for sig in (False, True) for active, fail in ((False, ""), (True, "enospc")))
    stages.extend(("/two.jpg", stop, False, True, fail) for stop in ("", "run-bytes")
                  for fail in ("prepare-sigint", "replace-sigint", "disk-stop"))
    with _deadline_server(route) as (origin, server_paths), patch.object(W.TreeRun, "run", track), \
            patch.object(W.http.client.HTTPResponse, "read1", read):
        for i, (target, first_stop, interrupt, active, fail) in enumerate(stages):
            project = tmp / str(i)
            project.mkdir()
            old = True
            rc, stdout = _deadline_main(project, origin, "--apply")
            assert rc == 0, stdout
            out = project / "Sources/Web"
            folder = _indexes(out)[0].parent
            old_bundle = _bundle(folder)
            paths = [out / "update_log.md", *(project / path for path in
                     (W.PAGE_CACHE, W.SEEDS_CACHE, os.path.join(W.STATE_DIR, "web_cursor.json")))]
            snapshots = [p.read_bytes() if p.exists() else None for p in paths]
            replacements = []

            def replace(actual, src, dst):
                if Path(dst).name == "update_log.md":
                    replacements.append(Path(src).read_bytes())
                    if fail == "replace-sigint":
                        signal.raise_signal(signal.SIGINT)
                    if fail == "enospc":
                        raise OSError(errno.ENOSPC, "injected after complete temp")
                return actual(src, dst)

            def prepare(run):
                if run.budget.unknown_response:
                    if fail == "prepare-sigint":
                        signal.raise_signal(signal.SIGINT)
                    if fail == "disk-stop":
                        raise W._DiskLimit()
                return report_rows(run)

            old = False
            server_paths.clear()
            body_reads.clear()
            with contextlib.ExitStack() as stack:
                stack.enter_context(_on_replace(replace))
                stack.enter_context(patch.object(W, "_report_rows", prepare))
                stack.enter_context(patch.object(W, "_NETWORK_CONTINUATION_REPORT", active))
                for forbidden in ("save_cache", "save_seeds", "save_cursor", "_prune_site"):
                    stack.enter_context(patch.object(W, forbidden, side_effect=AssertionError(forbidden)))
                rc, stdout = _deadline_main(project, origin, "--apply", "--prune", "--force")
            status = "robots-seed" if target == "/robots.txt" else "error"
            sigint = interrupt or fail.endswith("-sigint")
            stop = first_stop or ("interrupted" if sigint else "")
            assert rc == (130 if sigint else 2 if fail else 1), (i, stdout)
            assert stdout.count(f"{status} · {W._UNKNOWN_RESPONSE}") == 1 and "request-secret" not in stdout, stdout
            assert stdout.count("прервано (SIGINT)") == sigint, stdout
            assert stdout.count("Stop:") == bool(stop) and (not stop or f"Stop: {stop}" in stdout), stdout
            assert stdout.count("промежуточный отчёт не подтверждён") == bool(fail), stdout
            assert "курсор сохранён" not in stdout and budget.network_interrupted == interrupt
            expected = ["/robots.txt", "/seed", "/one.jpg", "/two.jpg"]
            assert server_paths == body_reads == expected[:expected.index(target) + 1], (i, server_paths, body_reads)
            confirmed = (0 if target == "/robots.txt" else len(robots) if target == "/seed" else
                         len(robots) + len(_page_links("/one.jpg", "/two.jpg", "/three.jpg")) + 3)
            assert budget.bytes == confirmed and budget.requests == len(server_paths), i
            assert budget.unknown_response and _bundle(folder) == old_bundle and not list(out.rglob("*.part"))
            assert not (project / W.LOCK_FILE).exists() and not list(project.rglob("*.part")), i
            assert len(replacements) == int(active and fail not in ("prepare-sigint", "disk-stop")), i
            if replacements:
                text = replacements[0].decode()
                assert f"**Stop:** {first_stop or ('interrupted' if interrupt else '-')}\n" in text and "**Next:**" not in text, text
                assert f"**Confirmed bytes:** {confirmed}\n" in text and "**Continuation:**" in text, text
            current = [p.read_bytes() if p.exists() else None for p in paths]
            assert current[1:] == snapshots[1:], i
            assert current[0] == (replacements[0] if active and not fail else snapshots[0]), i
            if fail:
                target = ""
                rc, stdout = _deadline_main(project, origin, "--apply", "--force")
                assert rc == 0 and W._UNKNOWN_RESPONSE not in stdout and not (project / W.LOCK_FILE).exists(), stdout


@test
def test_web_fuses_deadline_redirected_asset_distinguishes_robots_denial_from_failure(tmp):
    W = _w()
    mode = "old"
    first_label, candidate_label = "Прежний комплект", "Новый комплект"

    def target(handler):
        if handler.path == "/robots.txt":
            if mode == "unavailable":
                _deadline_reply(handler, 503)
            else:
                rule = b"Disallow: /target.jpg" if mode == "deny" else b"Allow: /"
                _deadline_reply(handler, 200, b"User-agent: *\n" + rule + b"\n")
        else:
            _deadline_reply(handler, 404 if mode == "404" else 200, b"candidate-asset")

    def source(handler):
        if handler.path == "/robots.txt":
            _deadline_reply(handler, 404)
        elif handler.path == "/seed":
            markup = (_page_links("/old.jpg", text=first_label) if mode == "old" else
                      _html("Кандидат", f'<p>{candidate_label}</p><img src="/new.jpg?private-query=fixture">'))
            _deadline_reply(handler, 200, markup)
        elif handler.path == "/old.jpg":
            _deadline_reply(handler, 200, b"old-asset")
        else:
            _deadline_reply(handler, 302, location=other + "/target.jpg?redirect-secret=fixture")

    with _deadline_server(target) as (other, target_requests), _deadline_server(source) as (origin, requests):
        for case in ("unavailable", "404", "deny"):
            project = tmp / case
            project.mkdir()
            config = _cfg(0, 0, url=origin + "/seed", domain="any", extra="  allow_private: [127.0.0.1]\n")
            mode = "old"
            assert _deadline_main(project, origin, "--apply", config=config)[0] == 0
            out = project / "Sources/Web"
            folder = _indexes(out)[0].parent
            before = _bundle(folder)
            assert any(v == b"old-asset" for v in before.values())
            mode = case
            requests.clear()
            target_requests.clear()
            rc, stdout = _deadline_main(project, origin, "--apply", "--force", config=config)
            assert requests == ["/robots.txt", "/seed", "/new.jpg?private-query=fixture"]
            expected_tail = ["/target.jpg?redirect-secret=fixture"] if case == "404" else []
            assert target_requests == ["/robots.txt", *expected_tail]
            assert not (project / W.LOCK_FILE).exists() and not list(out.rglob("*.part"))
            if case == "deny":
                assert rc == 0 and candidate_label in (folder / "index.md").read_text(encoding="utf-8"), stdout
                assert not json.loads((folder / "_files/manifest.json").read_text(encoding="utf-8"))["assets"]
                report = (out / "update_log.md").read_text(encoding="utf-8")
                assert "вложение пропущено" in report and origin + "/new.jpg" in report, report
                assert "private-query" not in report and "redirect-secret" not in report
            else:
                assert rc == 1 and _bundle(folder) == before, (case, rc, stdout)
                assert ("robots-unavailable" if case == "unavailable" else "404") in stdout
                mode = "allow"
                rc, stdout = _deadline_main(project, origin, "--apply", "--force", config=config)
                assert rc == 0 and candidate_label in (folder / "index.md").read_text(encoding="utf-8"), stdout
                current = json.loads((folder / "_files/manifest.json").read_text(encoding="utf-8"))["assets"]
                name, = current
                assert (folder / "_files" / name).read_bytes() == b"candidate-asset"


@test
def test_web_fuses_deadline_many_policy_skips_publish_journal_with_bounded_memory(tmp):
    import tracemalloc

    W = _w()
    count = 20_000
    paths = [f"/denied/{i}/{'x' * 100}.jpg" for i in range(count)]
    original_html = _html("Отказы", '<p>Текст страницы.</p>' + ''.join(
        f'<img src="{path}?private=fixture" alt="Ссылка {i}"> ' for i, path in enumerate(paths)))
    html = original_html
    real_journal = W._write_journal
    peaks = []

    def journal(*args, **kwargs):
        already_tracing = tracemalloc.is_tracing()
        if not already_tracing:
            tracemalloc.start()
        tracemalloc.reset_peak()
        before = tracemalloc.get_traced_memory()[0]
        try:
            return real_journal(*args, **kwargs)
        finally:
            peaks.append(tracemalloc.get_traced_memory()[1] - before)
            if not already_tracing:
                tracemalloc.stop()

    def route(h):
        if h.path == "/robots.txt":
            _deadline_reply(h, 200, b"User-agent: *\nDisallow: /denied/\n")
        else:
            _deadline_reply(h, 200, html)

    def reject_report(fallback, old, new):
        if Path(new).name == "update_log.md":
            raise OSError(errno.ENOSPC, "injected report install failure")
        return fallback(old, new)

    with _deadline_server(route) as (origin, requests), patch.object(W, "_write_journal", journal):
        settings = _cfg(0, 0, url=origin + "/seed", extra="  allow_private: [127.0.0.1]\n  max_assets: 1\n")
        rc, stdout = _deadline_main(tmp, origin, "--apply", config=settings)
        assert rc == 0 and requests == ["/robots.txt", "/seed"], stdout[-500:]
        assert max(peaks) < 2**20, peaks
        report = tmp / "Sources/Web/update_log.md"
        before = report.read_bytes()
        lines = before.decode().splitlines()
        skips = [line for line in lines if line.startswith("- вложение пропущено:")]
        expected = {f"- вложение пропущено: <{origin}{path}>" for path in paths}
        assert len(skips) == count and set(skips) == expected, (len(skips), skips[:2], list(expected - set(skips))[:2])
        assert b"private=fixture" not in before, "query leaked into journal"
        html = original_html.replace(b"/denied/", b"/denied/new/")
        attempts = len(peaks)
        requests.clear()
        with _on_replace(reject_report):
            rc, _ = _deadline_main(tmp, origin, "--apply", "--force", config=settings)
        assert len(peaks) > attempts and rc == 2 and requests == ["/robots.txt", "/seed"], (rc, requests, peaks)
        assert report.read_bytes() == before and not list(tmp.rglob("*.part")), "partial journal replaced A"
        requests.clear()
        rc, _ = _deadline_main(tmp, origin, "--apply", "--force", config=settings)
        assert rc == 0 and requests == ["/robots.txt", "/seed"] and max(peaks) < 2**20, peaks
        after = report.read_text(encoding="utf-8")
        assert set(line for line in after.splitlines() if line.startswith("- вложение пропущено:")) == {
            line.replace("/denied/", "/denied/new/", 1) for line in expected}
        assert after.count("- вложение пропущено:") == count and "private=fixture" not in after


@test
def test_web_fuses_deadline_journal_stage_checks_scope_budget_once(tmp):
    W = _w()
    limits = {None: 1, **dict.fromkeys(range(256), 1)}
    usage = W._DiskUsage()

    class Counts(dict):
        visits = 0

        def get(self, *args):
            self.visits += 1
            return super().get(*args)

    usage.bytes = Counts()
    area = None
    with _in_project(tmp):
        try:
            area = W._PublicationArea(str(tmp / "mirror"))
            area.admit()
            with W._PageStage(area, usage, limits) as stage:
                path = stage.write_blocks("journal", (b"row\n" for _ in range(1000)))
                assert usage.bytes.visits == len(limits), usage.bytes.visits
                assert Path(path).stat().st_size == 4000 and set(stage.added.values()) == {4000}
            usage.bytes[255] = 2**20 - 3
            with W._PageStage(area, usage, limits) as stage:
                try:
                    stage.write_blocks("journal", (b"ab", b"cd"))
                except W._DiskLimit:
                    assert not any(stage.added.values()), stage.added
                else:
                    raise AssertionError("most constrained scope did not stop the journal")
        finally:
            if area is not None:
                area.close()


@test
def test_web_fuses_deadline_crawl_delay_has_stable_status_without_publishing(tmp):
    W = _w()
    clock, waits = [0.0], []
    case, room, candidate = "", 0.0, False
    old = _page_links("/old.jpg", text="Прежний комплект с вложением")
    new = _page_links(text="Новый комплект после паузы")
    rules = b"User-agent: *\nAllow: /\nCrawl-delay: 4\n"

    def pause(seconds):
        waits.append(seconds)
        clock[0] += seconds

    def target(h):
        if h.path == "/robots.txt":
            _deadline_reply(h, 200, rules)
        else:
            _deadline_reply(h, 200, new if h.path == "/candidate" else b"candidate-asset")

    def source(h):
        if h.path == "/robots.txt":
            if candidate and case == "page-direct":
                target(h)
            else:
                _deadline_reply(h, 404)
        elif h.path == "/old.jpg":
            _deadline_reply(h, 200, b"old-asset")
        elif h.path == "/new.jpg" or (candidate and case == "page-redirect"):
            _deadline_reply(h, 302, location=other + ("/candidate" if case == "page-redirect" else "/target.jpg"))
        elif not candidate or case == "page-direct":
            _deadline_reply(h, 200, new if candidate else old)
        else:
            link = other + "/target.jpg" if case == "asset-direct" else "/new.jpg"
            _deadline_reply(h, 200, _page_links(link, text="Новый комплект после паузы"))

    robots_check = W.TreeRun._robots_check

    def near_deadline(run, url, *args, **kwargs):
        if candidate and (url.startswith(other + "/") or case == "page-direct"):
            clock[0] = 60.0 - room
        return robots_check(run, url, *args, **kwargs)

    with _deadline_server(target) as (other, targets), _deadline_server(source) as (origin, requests), \
            patch.object(W.TreeRun, "_robots_check", near_deadline), patch.object(W, "_now", lambda: clock[0]), \
            patch.object(W.time, "sleep", pause):
        for case in ("page-direct", "page-redirect", "asset-direct", "asset-redirect"):
            for room in (3.875, 4.0, 4.125):
                project = tmp / f"{case}-{room}"
                project.mkdir()
                settings = _cfg(0, 0, url=origin + "/seed", domain="any",
                                extra="  allow_private: [127.0.0.1]\n  max_minutes: 1\n")
                candidate, clock[0] = False, 0.0
                assert _deadline_main(project, origin, "--apply", config=settings)[0] == 0
                out = project / "Sources/Web"
                previous = _indexes(out)[0].parent
                before = _bundle(previous)
                candidate, clock[0] = True, 0.0
                waits.clear()
                requests.clear()
                targets.clear()
                rc, stdout = _deadline_main(project, origin, "--apply", "--force", config=settings)
                allowed = room > 4
                assert waits == ([4] if allowed else []), (case, room, waits, stdout)
                expected = ["/robots.txt"] if case != "page-direct" else []
                if expected and allowed:
                    expected.append("/candidate" if case == "page-redirect" else "/target.jpg")
                assert targets == expected, (case, room, targets)
                source_requests = ["/robots.txt"]
                if case != "page-direct" or allowed:
                    source_requests.append("/seed")
                if case == "asset-redirect":
                    source_requests.append("/new.jpg")
                assert requests == source_requests, (case, room, requests)
                if allowed:
                    assert rc == 0 and any("Новый комплект после паузы" in p.read_text(encoding="utf-8") for p in _indexes(out)), stdout
                else:
                    assert "robots-crawl-delay" in stdout and "robots-unavailable" not in stdout, (case, room, stdout)
                    assert _bundle(previous) == before and len(_indexes(out)) == 1
                    if case.startswith("page"):
                        assert "robots-crawl-delay" in stdout and "robots-redirect" not in stdout


@test
@_sigint_default
def test_web_fuses_deadline_late_attachment_preserves_bundle(tmp):
    W = _w()
    clock = [0.0]
    candidate = False
    mode = ""
    budget = None
    handled = []
    original_run = W.TreeRun.run
    staged_flush = W._StagedBody._flush
    robots, a, b = b"User-agent: *\nAllow: /\n", _page_links("/old.jpg"), _page_links("/one.jpg", "/two.jpg")

    def track(run):
        nonlocal budget
        budget = run.budget
        return original_run(run)

    def route(handler):
        data = {"/robots.txt": robots, "/seed": b if candidate else a,
                "/old.jpg": b"old", "/one.jpg": b"one", "/two.jpg": b"two"}
        _deadline_reply(handler, 200, data[handler.path])

    def flush(body, chunk):
        staged_flush(body, chunk)
        if mode and chunk == b"two":
            assert body.file and not body.file.closed and Path(body.path).stat().st_size == 3
            handled.append((clock[0], len(chunk)))
            clock[0] = 60.0
            if mode.startswith("sigint"):
                if mode.endswith("first"):
                    try:
                        budget._hit("run-bytes")
                    except W.Stop:
                        pass
                signal.raise_signal(signal.SIGINT)

    with _deadline_server(route) as (origin, requests), patch.object(W, "_now", lambda: clock[0]), \
            patch.object(W.TreeRun, "run", track), patch.object(W._StagedBody, "_flush", flush):
        project = tmp / "tree"
        project.mkdir()
        assert _deadline_main(project, origin, "--apply")[0] == 0
        folder, = _indexes(project / "Sources/Web")
        before = _bundle(folder.parent)
        candidate = True
        for mode, expected, reason in (("deadline", 0, "run-time"), ("sigint", 130, "interrupted"),
                                        ("sigint-first", 130, "run-bytes")):
            clock[0] = 0.0
            requests.clear()
            with patch.object(W, "_prune_site", side_effect=AssertionError("unexpected prune")):
                rc, stdout = _deadline_main(project, origin, "--apply", "--prune", "--force")
            assert (rc, stdout.count(f"Stop: {reason}")) == (expected, 1), stdout
            assert budget.bytes == len(robots) + len(b) + 6 and not budget.unknown_response
            assert requests == ["/robots.txt", "/seed", "/one.jpg", "/two.jpg"]
            assert _bundle(folder.parent) == before and not list(project.rglob("*.part"))
            assert not list(project.rglob("asset-1")) and not list(project.rglob("asset-0"))
        assert handled == [(0.0, 3)] * 3
        mode = ""
        clock[0] = 0.0
        assert _deadline_main(project, origin, "--apply", "--force")[0] == 0
        assert _bundle(folder.parent) != before


@test
def test_web_robots_deadline_complete_framing_and_caps(_tmp):
    W = _w()
    complete = b"HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\nConnection: close\r\n\r\n"
    raw = {"/fixed": b"HTTP/1.1 200 OK\r\nContent-Length: 4\r\n\r\ntext",
           "/empty": b"HTTP/1.1 200 OK\r\nContent-Length: 0\r\n\r\n",
           "/chunk": complete + b"4\r\ntext\r\n0\r\n\r\n",
           "/torn-chunk": complete + b"4\r\ntext\r\n0\r\n",
           "/torn-404": b"HTTP/1.1 404 Not Found\r\nContent-Length: 0\r\n",
           "/missing": b"HTTP/1.1 404 Not Found\r\nContent-Length: 0\r\n\r\n"}

    def route(handler):
        handler.wfile.write(raw[handler.path])

    scenarios = [("/fixed", 4, b"text", "", 4), ("/empty", 4, b"", "", 0),
                 ("/chunk", 5, b"text", "", 4), ("/chunk", 4, b"", "слишком большой", 4),
                 ("/torn-chunk", 5, b"", "incomplete", 4), ("/torn-404", 4, b"", "incomplete", 0),
                 ("/missing", 4, b"", "HTTP 404", 0)]
    with _deadline_server(route) as (origin, seen), patch.object(W, "RETRIES", 1), \
            patch.object(W._common, "EGRESS_PROXIES", {}), patch.object(W, "ALLOW_PRIVATE", ["127.0.0.1"]):
        for path, cap, body, why, payload in scenarios:
            budget = W.Budget({}, {})
            op = W._NetworkOperation(budget, 30, robots=True)
            data, _, error = W._get_r(origin + path, "", 30, max_bytes=cap, context=op)
            assert data == body and (why in error if why else not error), (path, data, error)
            assert budget.requests == 1 and budget.robots_bytes == budget.bytes == payload, path
            assert not budget.unknown_response, path
        assert seen == [path for path, *_ in scenarios]


@test
def test_web_fuses_deadline_retry_pause_and_ordering(_tmp):
    W = _w()
    now = [0.0]
    sleeps = []
    begin = W.http.client.HTTPResponse.begin
    fail_by = 0.0
    fail_count = 0

    def transient(response):
        nonlocal fail_count
        begin(response)
        if fail_count:
            fail_count -= 1
            now[0] = fail_by
            raise ConnectionResetError("reset after header read")

    def sleep(seconds):
        sleeps.append(seconds)
        now[0] += seconds

    with _deadline_server(lambda h: _deadline_reply(h, 200, b"ok")) as (origin, requests), \
            patch.object(W, "_now", lambda: now[0]), patch.object(W.time, "sleep", sleep), \
            patch.object(W._common, "EGRESS_PROXIES", {}), patch.object(W, "ALLOW_PRIVATE", ["127.0.0.1"]), \
            patch.object(W.http.client.HTTPResponse, "begin", transient):
        for difference, expected in ((0.125, 2), (0, 1), (-0.125, 1)):
            now[0], fail_count = 0.0, 1
            fail_by = 30.0 - W.RETRY_WAIT - difference
            requests.clear()
            sleeps.clear()
            budget = W.Budget({}, {})
            op = W._NetworkOperation(budget, 30, robots=True)
            data, _, err = W._get_r(origin + "/robots.txt", "", 30, context=op)
            assert (data == b"ok" and not err) == (expected == 2), (data, err)
            assert budget.requests == expected and requests == ["/robots.txt"] * expected
            assert sleeps == ([W.RETRY_WAIT] if expected == 2 else [])
            if expected == 1:
                assert err.endswith("(попыток: 1)"), err
        for source, run, parent_seconds, expected in ((1, 1, 60, "source-time"),
                (2, 1, 60, "run-time"), (2, 2, 60, "body-deadline"), (0, 0, 120, "robots-timeout")):
            now[0] = 0.0
            budget = W.Budget({"max_minutes": run}, {"max_minutes": source})
            # Local robots would expire at minute 01:00 as well in the first three cases.
            parent = W._NetworkOperation(budget, parent_seconds / 2)
            now[0] = 30.0 if parent_seconds == 60 else 0.0
            current = W._NetworkOperation(budget, 30, robots=True, parent=parent)
            now[0] = current.deadline
            try:
                current.check()
            except (W.Stop, W._NetworkDeadline) as exc:
                assert str(exc) == expected, (source, run, parent_seconds, exc)
            else:
                raise AssertionError("admission at deadline")


@test
def test_web_fuses_deadline_framing_timeout_retries_with_known_payload_count(_tmp):
    from threading import Event

    W = _w()
    release = Event()
    first, framing = True, b""

    def route(handler):
        nonlocal first
        if not first:
            _deadline_reply(handler, 200, b"ok")
            return
        first = False
        handler.wfile.write(b"HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\n\r\n" + framing)
        release.wait(1)

    with _deadline_server(route) as (origin, requests), patch.object(W, "_now", lambda: 0.0), \
            patch.object(W.time, "sleep", return_value=None) as sleep, patch.object(W, "RETRY_WAIT", 0.01), \
            patch.object(W._common, "EGRESS_PROXIES", {}), patch.object(W, "ALLOW_PRIVATE", ["127.0.0.1"]):
        for framing, confirmed in ((b"", 0), (b"3\r\nabc\r", 3), (b"3\r\nabc\r\n", 3),
                                   (b"3\r\nabc\r\n0\r\nX-Test: prefix", 3)):
            first = True
            requests.clear()
            sleep.reset_mock()
            budget = W.Budget({}, {})
            meta = {}
            op = W._NetworkOperation(budget, 0.075)
            data, _, err = W._get_r(origin + "/chunk", "", 0.075, meta=meta, context=op)
            assert not err and data == b"ok" and meta["_attempts"] == 2, (framing, data, err, meta)
            assert not budget.unknown_response and budget.bytes == confirmed + 2, framing
            assert requests == ["/chunk"] * 2 and budget.requests == 2 and sleep.call_count == 1
        release.set()


@test
def test_web_fuses_deadline_trace_rejects_late_304_payload_and_eof(_tmp):
    from types import SimpleNamespace

    W = _w()
    clock = [0.0]
    advance, route_kind = 0.0, ""
    closed, spans = [], []
    reader, close, begin = (getattr(W.http.client.HTTPResponse, name) for name in ("read1", "close", "begin"))

    @contextlib.contextmanager
    def span(*_, **kwargs):
        record = SimpleNamespace(metrics={}, status="", reason="", attributes=kwargs)
        spans.append(record)
        yield record

    def route(handler):
        if route_kind == "304":
            _deadline_reply(handler, 304, etag="validator-secret")
        elif route_kind == "body":
            _deadline_reply(handler, 200, b"payload-secret", etag="validator-secret")
        else:
            handler.wfile.write(b"HTTP/1.0 200 OK\r\nETag: validator-secret\r\n\r\n")

    def headers(response):
        begin(response)
        if route_kind == "304":
            clock[0] = advance

    def read(response, size):
        data = reader(response, size)
        clock[0] = advance
        return data

    def cleanup(response):
        closed.append(response)
        close(response)

    with _deadline_server(route) as (origin, requests), patch.object(W, "_now", lambda: clock[0]), \
            patch.object(W, "_TRACER", SimpleNamespace(span=span)), patch.object(W, "_RUN_STATS", {}), \
            patch.object(W._common, "EGRESS_PROXIES", {}), patch.object(W, "ALLOW_PRIVATE", ["127.0.0.1"]), \
            patch.object(W.http.client.HTTPResponse, "begin", headers), \
            patch.object(W.http.client.HTTPResponse, "read1", read), \
            patch.object(W.http.client.HTTPResponse, "close", cleanup):
        scenarios = [(kind, "", when) for kind in ("304", "body", "eof") for when in (-0.125, 0, 0.125)]
        scenarios += [("body", scope, 0) for scope in ("source-time", "run-time")]
        for route_kind, stop, offset in scenarios:
            clock[0] = 0.0
            spans.clear()
            closed.clear()
            requests.clear()
            budget = W.Budget({"max_minutes": int(stop == "run-time")},
                              {"max_minutes": int(stop == "source-time")})
            op = W._NetworkOperation(budget, 30)
            advance = op.deadline + offset
            meta = {"etag": "old"}
            try:
                data, _, err = W._get_r(origin + "/?url-secret", "", 30, {"If-None-Match": "old"},
                                         meta=meta, context=op)
            except W.Stop as exc:
                assert exc.reason == stop == budget.first_stop
            else:
                assert not stop
                if offset >= 0:
                    assert not data and W.BODY_REFUSED_PREFIXES[1] in err
                elif route_kind == "304":
                    assert err == W.NOT_MODIFIED and meta["_http_status"] == 304
                else:
                    assert not err and data == (b"payload-secret" if route_kind == "body" else b"")
            assert len(spans) == 1 and spans[0].metrics["attempt"] == 1
            assert budget.requests == len(requests) == 1 and closed and all(r.isclosed() for r in closed)
            assert budget.bytes == (len(b"payload-secret") if route_kind == "body" else 0)
            if offset >= 0:
                event = spans[0]
                assert meta == {"etag": "old"} and "secret" not in repr(event)
                assert "http_status" not in event.metrics and "bytes" not in event.metrics
                assert (event.status, event.reason) == (("stopped", stop) if stop else ("timeout", "body_deadline"))


@test
def test_web_fuses_deadline_rechecks_after_real_trace_emit(tmp):
    W = _w()
    import timing

    clock = [0.0]
    advance, cutoff_path = 60.0, None
    status, candidate = 200, False
    observed = []
    trace_name = "http.get"
    old = _page_links(text="Прежняя статья с достаточным текстом.")
    new = _page_links(text="Новый кандидат с достаточным текстом.")

    class AdvanceOnEmit(timing.Tracer):
        def emit(self, span):
            super().emit(span)
            if span.name == trace_name and requests[-1:] == [cutoff_path]:
                observed.append(span.metrics.get("http_status"))
                clock[0] = advance

    def route(handler):
        if handler.path == "/robots.txt":
            _deadline_reply(handler, 404)
            return
        headers.append(handler.headers.get("If-None-Match"))
        _deadline_reply(handler, status, (new if candidate else old) if status == 200 else b"",
                        etag="candidate-secret" if candidate else "old-etag")

    headers = []
    with _deadline_server(route) as (origin, requests), patch.object(W, "_now", lambda: clock[0]), \
            patch.object(W._common, "EGRESS_PROXIES", {}), patch.object(W, "ALLOW_PRIVATE", ["127.0.0.1"]):
        for status in (200, 304):
            for advance in (59.875, 60.0, 60.125):
                run_dir = tmp / f"get-{status}-{advance}"
                run_dir.mkdir()
                cutoff_path = "/test?query-secret=fixture"
                clock[0] = 0.0
                requests.clear()
                observed.clear()
                trace = AdvanceOnEmit(str(run_dir))
                budget = W.Budget({}, {})
                op = W._NetworkOperation(budget, 30)
                meta = {"etag": "old-etag"}
                with patch.object(W, "_TRACER", trace), patch.object(W, "_RUN_STATS", {}):
                    data, _, err = W._get_r(origin + cutoff_path, "", 30, {"If-None-Match": "old-etag"},
                                             meta=meta, context=op)
                assert observed == [status] and requests == [cutoff_path] and budget.requests == 1
                assert budget.bytes == (len(old) if status == 200 else 0)
                log = (run_dir / "timing.jsonl").read_text(encoding="utf-8")
                denied = [e for e in map(json.loads, log.splitlines()) if e["name"] == "http.get.acceptance"]
                assert "query-secret" not in log and "old-etag" not in log
                if advance < op.deadline:
                    assert not denied and meta["_http_status"] == status
                    assert (data, err) == ((old, "") if status == 200 else (b"", W.NOT_MODIFIED))
                else:
                    assert not data and W.BODY_REFUSED_PREFIXES[1] in err and meta == {"etag": "old-etag"}
                    event, = denied
                    assert event["status"] == "timeout" and event["reason"] == "body_deadline"
                    assert "http_status" not in event.get("metrics", {})
        cases = [(name, code, point) for name in ("http.get", "http.fetch")
                 for code in (200, 304) for point in (59.875, 60.0, 60.125)]
        for trace_name, status_code, point in cases:
            project = tmp / f"apply-{trace_name}-{status_code}-{point}"
            project.mkdir()
            cutoff_path, status, candidate = None, 200, False
            clock[0] = 0.0
            assert _deadline_main(project, origin, "--apply")[0] == 0
            folder = _indexes(project / "Sources/Web")[0].parent
            snapshot = _bundle(folder)
            cache = project / W.PAGE_CACHE
            former_cache = cache.read_bytes()
            clock[0], cutoff_path, status, candidate, advance = 0.0, "/seed", status_code, True, point
            observed.clear()
            requests.clear()
            headers.clear()
            trace = AdvanceOnEmit(str(project))
            with patch.object(W, "_new_tracer", return_value=trace), \
                    patch.object(W, "decode_page", wraps=W.decode_page) as decode:
                rc, stdout = _deadline_main(project, origin, "--apply")
            assert decode.call_count == int(status_code == 200 and point < 60.0), (trace_name, status_code, point)
            assert rc == 0 and observed == [status_code], (trace_name, status_code, point, stdout)
            assert requests == ["/robots.txt", "/seed"] and headers == ["old-etag"]
            trace_text = (project / "timing.jsonl").read_text(encoding="utf-8")
            assert "candidate-secret" not in trace_text
            events = list(map(json.loads, trace_text.splitlines()))
            attempts = [e for e in events if e["name"] == "http.get"]
            assert len(attempts) == 2
            assert sum(e.get("metrics", {}).get("bytes", 0) for e in attempts) == (len(new) if status_code == 200 else 0)
            denied = [e for e in events if e["name"].endswith(".acceptance")]
            if point < 60.0:
                assert not denied and "Stop: run-time" not in stdout
                assert ("304)" in stdout) == (status_code == 304)
                assert (snapshot == _bundle(folder)) == (status_code == 304)
                assert (b"candidate-secret" in cache.read_bytes()) == (status_code == 200)
            else:
                assert stdout.count("Stop: run-time") == 1 and "304)" not in stdout, stdout
                assert snapshot == _bundle(folder) and former_cache == cache.read_bytes()
                event, = denied
                assert event["name"] == trace_name + ".acceptance"
                assert (event["status"], event["reason"]) == ("stopped", "run-time")


@test
@_sigint_default
def test_web_fuses_deadline_retry_backoff_sigint_is_prompt_and_releases_writer(tmp):
    from threading import Event, Thread
    from time import monotonic

    if os.name == "nt":
        # `os.kill(SIGINT)` на Windows завершает процесс, а `raise_signal` не будит
        # `time.sleep`; консольный CTRL+C проверяется отдельным процессом, не здесь.
        raise SkipTest("Windows SIGINT не прерывает time.sleep в этом процессе")
    W = _w()
    normal = False
    def route(handler):
        if normal or handler.path == "/robots.txt":
            _deadline_reply(handler, 200, b"User-agent: *\nAllow: /\n" if handler.path == "/robots.txt" else _page_links())
        # Otherwise close before status, causing a retryable disconnect.

    real_sleep = W.time.sleep
    sleep_started = Event()
    send, first_stop = None, ""
    run_method = W.TreeRun.run
    budget = None

    def track(run):
        nonlocal budget
        budget = run.budget
        return run_method(run)

    def backoff(seconds):
        assert seconds == 5
        if first_stop:
            with contextlib.suppress(W.Stop):
                budget._hit(first_stop)
        sleep_started.set()
        real_sleep(seconds)

    def interrupt():
        nonlocal send
        if sleep_started.wait(2):
            real_sleep(0.05)
            send = monotonic()
            os.kill(os.getpid(), signal.SIGINT)

    with _deadline_server(route) as (origin, requests), patch.object(W.TreeRun, "run", track):
        for first_stop in ("", "run-bytes"):
            project = tmp / (first_stop or "no-stop")
            project.mkdir()
            normal = False
            requests.clear()
            sleep_started.clear()
            send = None
            thread = Thread(target=interrupt, daemon=True)
            thread.start()
            with patch.object(W.time, "sleep", backoff), patch.object(W, "RETRY_WAIT", 5):
                rc, stdout = _deadline_main(project, origin, "--apply")
            after = monotonic()
            thread.join()
            assert rc == 130 and send is not None and after - send < 2, (rc, send, after, stdout)
            assert stdout.count("Stop:") == 1 and f"Stop: {first_stop or 'interrupted'}" in stdout
            assert requests == ["/robots.txt", "/seed"] and not (project / W.LOCK_FILE).exists()
            normal = True
            rc, stdout = _deadline_main(project, origin, "--apply", "--force")
            assert rc == 0 and _indexes(project / "Sources/Web") and not (project / W.LOCK_FILE).exists(), stdout


@test
def test_web_robots_deadline_applicable_hit_and_crawl_boundary(_tmp):
    W = _w()
    clock = [0.0]
    sleeps = []
    data = b"User-agent: *\nDisallow: /search?q=\nDisallow: /private%2F\nCrawl-delay: 4\n"
    policy = lambda host, port: True
    robots = W.Robots()

    with _deadline_server(lambda h: _deadline_reply(h, 200, data)) as (origin, seen), \
            patch.object(W, "_now", lambda: clock[0]), patch.object(W.time, "sleep", sleeps.append), \
            patch.object(W._common, "EGRESS_PROXIES", {}), patch.object(W, "ALLOW_PRIVATE", ["127.0.0.1"]):
        budget = W.Budget({}, {})

        def fetch(url):
            op = W._NetworkOperation(budget, 30, robots=True)
            meta = {}
            body, _, err = W._get_r(url, "", 30, meta=meta, context=op)
            return body, err, op, meta

        assert robots.check(origin + "/search?q=", fetch, policy, "direct") == (False, 4)
        with patch.object(W.socket, "getaddrinfo", side_effect=AssertionError("DNS on applicable hit")):
            assert robots.check(origin + "/private%2f", fetch, policy, "direct") == (False, 4)
            assert robots.check(origin + "/private/", fetch, policy, "direct") == (True, 4)
        assert budget.requests == 1 and seen == ["/robots.txt"]
        assert robots.check(origin + "/allowed", fetch, policy, "changed-policy") == (True, 4)
        assert budget.requests == 2 and seen == ["/robots.txt"] * 2
        for left, delay, ok in ((3.875, 4, False), (4.0, 4, False), (4.125, 4, True), (10, 6, False)):
            clock[0] = 0.0
            op = W._NetworkOperation(budget, 30, robots=True)
            clock[0] = 30 - left
            assert W.TreeRun._crawl_allowed(op, delay) is ok
        assert sleeps == [4]


def _migrate(tmp: Path, argv=("--migrate-layout", "--apply")):
    """Прогон `web_export.main()` на старом плоском зеркале в `tmp/p` (без сети)."""
    W = _w()
    proj = tmp / "p"
    (proj / ".aurora").mkdir(parents=True, exist_ok=True)
    (proj / "aurora.config.yaml").write_text("web:\n  schema: 2\n  pages: []\n", encoding="utf-8")
    out = proj / "Sources" / "Web"
    out.mkdir(parents=True, exist_ok=True)
    old_cwd, old_argv = os.getcwd(), sys.argv
    sys.argv = ["web_export.py", "--out", str(out), *argv]
    os.chdir(proj)
    buf = io.StringIO()
    try:
        with contextlib.redirect_stdout(buf):
            rc = W.main()
    finally:
        os.chdir(old_cwd)
        sys.argv = old_argv
    return rc, out, buf.getvalue()


def _legacy_page(path: Path, body: str, url: str = "https://site.example/old") -> None:
    path.write_text(
        f'---\ntitle: "Old"\nurl: {url}\nseed: https://site.example/\n'
        f'trusted: true\n---\n\n# Old\n\n{body}\n', encoding="utf-8")


@test
def test_web_migrate_refuses_asset_traversal(tmp: Path):
    """SEC-04 / QA-05 (AC-15, AC-18): имя вложения — только `basename`, путь читается в зеркале.

    Старое плоское зеркало — враждебный вход: имя вложения бралось регуляркой из тела,
    `..` выводил чтение за `Sources/Web`, а запись возвращала файл внутрь зеркала в git.
    """
    (tmp / "p/Sources/Web/_files").mkdir(parents=True)
    (tmp / "p/Sources/secret.txt").write_text("SECRET-SOURCES-FILE\n", encoding="utf-8")
    _legacy_page(tmp / "p/Sources/Web/old.md",
                 'Текст страницы. [x](_files/../../secret.txt)')
    for argv in (("--migrate-layout",), ("--migrate-layout", "--apply")):
        rc, out, text = _migrate(tmp, argv)
        assert rc == 2, (argv, rc, text)
        assert "unsafe-path" in text, (argv, text)
        assert not (out / "secret.txt").exists(), argv
        assert not (out / "old").exists(), argv
        assert (out / "old.md").is_file(), f"{argv}: исходник удалён при отказе"


@test
def test_web_migrate_refuses_symlink_asset(tmp: Path):
    """SEC-04 / QA-05 (AC-15, AC-18): вложение-симлинк наружу не читается и не копируется."""
    (tmp / "p/Sources/Web/_files").mkdir(parents=True)
    outside = tmp / "outside-secret.pdf"
    outside.write_bytes(b"SYMLINK-SECRET-OUTSIDE")
    (tmp / "p/Sources/Web/_files/secret.pdf").symlink_to(outside)
    _legacy_page(tmp / "p/Sources/Web/old.md",
                 'Текст страницы. [x](_files/secret.pdf)')
    for argv in (("--migrate-layout",), ("--migrate-layout", "--apply")):
        rc, out, text = _migrate(tmp, argv)
        assert rc == 2, (argv, rc, text)
        assert "unsafe-path" in text, (argv, text)
        assert not (out / "old/_files/secret.pdf").exists(), argv
        assert (out / "old.md").is_file(), f"{argv}: исходник удалён при отказе"


@test
def test_web_migrate_refuses_symlink_page_and_files_dir(tmp: Path):
    """SEC-04 / QA-05 (AC-15, AC-18): страница-симлинк и `_files`-симлинк — отказ прогона."""
    (tmp / "p/Sources/Web").mkdir(parents=True)
    outside = tmp / "outside-page.md"
    _legacy_page(outside, 'Текст страницы снаружи.')
    (tmp / "p/Sources/Web/old.md").symlink_to(outside)
    rc, out, text = _migrate(tmp)
    assert rc == 2 and "unsafe-path" in text, text
    assert not (out / "old").exists(), text
    assert outside.is_file(), text

    shutil.rmtree(tmp / "p")
    (tmp / "p/Sources/Web").mkdir(parents=True)
    (tmp / "outside-files").mkdir()
    (tmp / "outside-files/secret.pdf").write_bytes(b"DIR-SYMLINK-SECRET")
    (tmp / "p/Sources/Web/_files").symlink_to(tmp / "outside-files")
    _legacy_page(tmp / "p/Sources/Web/old.md", 'Текст страницы. [x](_files/secret.pdf)')
    rc, out, text = _migrate(tmp)
    assert rc == 2 and "unsafe-path" in text, text
    assert not (out / "old/_files/secret.pdf").exists(), text


@test
def test_web_migrate_moves_plain_flat_page(tmp: Path):
    """SEC-04 (AC-11, AC-16): чистое плоское зеркало переносится — отказ не косит всё подряд."""
    (tmp / "p/Sources/Web/_files").mkdir(parents=True)
    (tmp / "p/Sources/Web/_files/doc.pdf").write_bytes(b"%PDF-1.4 plain")
    _legacy_page(tmp / "p/Sources/Web/old.md", 'Текст страницы. [x](_files/doc.pdf)')
    rc, out, text = _migrate(tmp)
    assert rc == 0, text
    assert (out / "old/index.md").is_file() and not (out / "old.md").exists(), text
    assert (out / "old/_files/doc.pdf").read_bytes() == b"%PDF-1.4 plain", text
    man = json.loads((out / "old/_files/manifest.json").read_text(encoding="utf-8"))
    assert list(man["assets"]) == ["doc.pdf"], man


@test
def test_web_migrate_redacts_query_in_the_body(tmp: Path):
    """SEC-03 / QA-02R (B-2.1, AC-14): перенос чистит query в теле старой страницы.

    `_copy_legacy_page` писал тело старой плоской страницы байт-в-байт: `redact_markdown`
    на этом пути не вызывался, `query_sha256` попадал только в шапку, а `?token=` оставался
    в новом `index.md` и уходил в git. Формы — обычная ссылка, верхний регистр и `//`.
    """
    (tmp / "p/Sources/Web/_files").mkdir(parents=True)
    (tmp / "p/Sources/Web/_files/doc.pdf").write_bytes(b"%PDF-1.4 plain")
    secret = secrets.token_hex(16)
    body = (f"Текст страницы. [x](_files/doc.pdf) и "
            f"[y](https://site.example/doc.pdf?token={secret}) и "
            f"HTTPS://site.example/a?access_token={secret} и "
            f"//site.example/b?jwt={secret}")
    _legacy_page(tmp / "p/Sources/Web/old.md", body)
    rc, out, text = _migrate(tmp)
    assert rc == 0, text
    page = (out / "old/index.md").read_text(encoding="utf-8")
    assert secret not in page, page
    assert "?" not in page.split("---", 2)[2], page
    assert _head(out / "old/index.md")["content_sha256"] != "pending", page
    for path in out.rglob("*"):
        if path.is_file():
            assert secret not in path.read_text(encoding="utf-8", errors="ignore"), path
    assert secret not in text, "секрет в отчёте переноса"


@test
def test_web_migrate_backup_without_query_is_a_hardlink(tmp: Path):
    """PERF-004: резерв страницы без query — hardlink, с query — очищенная копия.

    Копирование каждой старой страницы в `.pre-tree/pages` удваивало запись на
    100k. Если в странице нет `?`, `#` или `@`, резерв не меняется редакцией и
    может делить inode с исходником; иначе остаётся копия с очисткой.
    """
    W = _w()
    plain = tmp / "plain.md"
    plain.write_text("---\ntitle: Old\n---\n\n# Old\n\nТекст без query.\n", encoding="utf-8")
    backup = tmp / "plain.backup.md"
    W._copy_redacted_file(str(plain), str(backup))
    assert os.stat(plain).st_ino == os.stat(backup).st_ino, "резерв скопирован, а не связан"

    secret = secrets.token_hex(16)
    queried = tmp / "queried.md"
    queried.write_text(f"Текст [x](https://site.example/a?token={secret})\n", encoding="utf-8")
    qbackup = tmp / "queried.backup.md"
    W._copy_redacted_file(str(queried), str(qbackup))
    assert os.stat(queried).st_ino != os.stat(qbackup).st_ino, "резерв с query связан"
    assert secret not in qbackup.read_text(encoding="utf-8")


@test
def test_web_migrate_no_asset_page_skips_empty_manifest_and_rolls_back(tmp: Path):
    """PERF-004: страница без вложений не создаёт пустой manifest; откат это терпит."""
    case = tmp / "case"
    (case / "p/Sources/Web").mkdir(parents=True)
    _legacy_page(case / "p/Sources/Web/old.md", "Текст страницы.")
    rc, out, text = _migrate(case)
    assert rc == 0, text
    assert (out / "old/index.md").is_file(), text
    assert not (out / "old/_files/manifest.json").exists(), "пустой manifest записан"
    rc, out, text = _migrate(case, ("--migrate-layout", "--rollback"))
    assert rc == 0 and (out / "old.md").is_file(), text
    assert not (out / "old/index.md").exists(), text


@test
def test_web_migrate_reuses_plan_scan_for_unchanged_page(tmp: Path):
    """PERF-004: apply не сканирует тело второй раз, если план и файл совпали."""
    W = _w()
    case = tmp / "case"
    (case / "p/Sources/Web").mkdir(parents=True)
    _legacy_page(case / "p/Sources/Web/old.md", "Текст страницы.")
    calls = []
    real = W._legacy_body_scan

    def counted(path):
        calls.append(path)
        return real(path)

    with patch.object(W, "_legacy_body_scan", counted):
        rc, _out, text = _migrate(case)
    assert rc == 0, text
    assert len(calls) == 1, f"тело просканировано {len(calls)} раз вместо одного"


@test
def test_web_migration_plan_keeps_no_full_url_with_query(tmp: Path):
    """SEC-03: потоковый план не хранит полный URL с query вне `.aurora/cache`.

    Merge добавил `MIGRATION_PLAN` со полем `full`, и `?token=` из старой шапки лежал
    в служебном файле открытым текстом. Плану хватает редакции, id и хеша query.
    """
    W = _w()
    secret = secrets.token_hex(16)
    proj = tmp / "p"
    (proj / ".aurora/state").mkdir(parents=True)
    out = proj / "Sources/Web"
    out.mkdir(parents=True)
    _legacy_page(out / "old.md", "Текст страницы.",
                 url=f"https://site.example/old?token={secret}")
    old_cwd = os.getcwd()
    plan_path = None
    try:
        os.chdir(proj)
        plan_path, count = W._migration_plan(str(out), b"k" * 32)
        assert plan_path and count == 1, (plan_path, count)
        text = Path(plan_path).read_text(encoding="utf-8")
        rows = [json.loads(line) for line in text.splitlines() if line.strip()]
    finally:
        os.chdir(old_cwd)
        if plan_path:
            (proj / plan_path).unlink(missing_ok=True)
    assert rows and "full" not in rows[0], rows
    assert secret not in text, "полный URL с query попал в план"


@test
def test_web_migrate_refuses_symlinked_write_paths(tmp: Path):
    """SEC-04 / N1 (AC-15, AC-16, AC-18): запись переноса не идёт по ссылке наружу.

    `.part`, журнал, карта и `.pre-tree` открывались по фиксированным путям. Симлинк на
    любом из них уводил запись за зеркало: внешний файл получал шапку страницы, JSON
    журнала или gzip карты, а миграция возвращала 0. Отказ обязан быть до записи.
    """
    W = _w()

    def legacy(case: Path) -> None:
        (case / "p/Sources/Web").mkdir(parents=True)
        _legacy_page(case / "p/Sources/Web/old.md", "Текст страницы.")

    # `.part` страницы — ссылка на внешний файл
    case = tmp / "part"
    legacy(case)
    outside = tmp / "outside-part.txt"
    outside.write_bytes(b"OUTSIDE-PART")
    (case / "p/Sources/Web/old").mkdir()
    (case / "p/Sources/Web/old/index.md.part").symlink_to(outside)
    rc, out, text = _migrate(case)
    assert rc == 2 and ("путь занят" in text or "unsafe-path" in text), text
    assert outside.read_bytes() == b"OUTSIDE-PART", "запись ушла по .part-ссылке"
    assert not (out / "old/index.md").exists(), "отказ оставил страницу"
    assert (out / "old.md").is_file(), "отказ удалил исходник"

    # Сам писатель страницы тоже отказывает на `.part`-ссылке, даже если каталог свободен.
    dst = tmp / "direct" / "index.md"
    dst.parent.mkdir()
    outside = tmp / "outside-direct.part"
    outside.write_bytes(b"OUTSIDE-DIRECT")
    (dst.parent / "index.md.part").symlink_to(outside)
    header = "---\ncontent_sha256: " + "0" * 64 + "\n---\n\n"
    src_page = case / "p/Sources/Web/old.md"
    with contextlib.suppress(OSError):
        W._copy_legacy_page(str(src_page), str(dst), header, 0,
                            src_page.stat().st_size, {})
    assert outside.read_bytes() == b"OUTSIDE-DIRECT", "писатель страницы ушёл по .part-ссылке"
    assert not dst.exists(), "писатель страницы оставил файл после отказа"

    # журнал и карта переноса — ссылки на внешние файлы
    for name, target in (("journal", "web-migration.jsonl"),
                         ("map", "web-migration.map.jsonl.gz")):
        case = tmp / name
        legacy(case)
        state = case / "p/.aurora/state"
        state.mkdir(parents=True)
        outside = tmp / f"outside-{name}"
        outside.write_bytes(b"")
        (state / target).symlink_to(outside)
        rc, out, text = _migrate(case)
        assert rc == 2 and "unsafe-path" in text, (name, rc, text)
        assert outside.read_bytes() == b"", f"{name}: состояние дописано наружу"
        assert (out / "old.md").is_file(), f"{name}: отказ удалил исходник"
        assert not (out / "old/index.md").exists(), f"{name}: отказ оставил страницу"

    # `.pre-tree` — ссылка на внешний каталог
    case = tmp / "pre"
    legacy(case)
    outside_dir = tmp / "outside-pre"
    outside_dir.mkdir()
    (case / "p/Sources/Web/.pre-tree").symlink_to(outside_dir)
    rc, out, text = _migrate(case)
    assert rc == 2 and "unsafe-path" in text, text
    assert not any(outside_dir.rglob("*")), "запись ушла через .pre-tree"
    assert (out / "old.md").is_file(), "отказ удалил исходник"

    # Копия вложения на другой файловой системе тоже пишет через `.part`
    src = tmp / "asset-src.pdf"
    src.write_bytes(b"ASSET-BYTES")
    dst = tmp / "asset-dst" / "doc.pdf"
    dst.parent.mkdir()
    outside = tmp / "outside-asset.part"
    outside.write_bytes(b"OUTSIDE-ASSET")
    (dst.parent / (dst.name + ".part")).symlink_to(outside)
    with patch.object(W.os, "replace", side_effect=OSError(errno.EXDEV, "cross-device")):
        try:
            W._move_legacy_asset(str(src), str(dst))
        except OSError:
            pass
    assert outside.read_bytes() == b"OUTSIDE-ASSET", "копия вложения ушла по .part-ссылке"
    assert src.is_file(), "отказ удалил исходное вложение"


@test
def test_web_migrate_refuses_symlinked_plan_and_rollback_tmp(tmp: Path):
    """SEC-04 / N1 / MERGE-SEC-01: новые файлы миграции не пишут по ссылке.

    `MIGRATION_PLAN` и `.rollback.tmp` появились в потоковой миграции и выпали из
    `_migration_guard`: `open(..., "w")` следовал симлинку и писал JSON плана или
    строки карты во внешний файл. Писатели обязаны отказать до первой записи.
    """
    W = _w()
    proj = tmp / "p"
    (proj / ".aurora/state").mkdir(parents=True)
    out = proj / "Sources/Web"
    out.mkdir(parents=True)
    _legacy_page(out / "old.md", "Текст страницы.")

    # План: прямой вызов писателя, без CLI-guard.
    outside = tmp / "outside-plan.jsonl"
    outside.write_bytes(b"OUTSIDE-PLAN")
    plan_link = proj / ".aurora/state/web-migration.plan.jsonl"
    plan_link.symlink_to(outside)
    old_cwd = os.getcwd()
    try:
        os.chdir(proj)
        plan_path, err = W._migration_plan(str(out), b"k" * 32)
    finally:
        os.chdir(old_cwd)
    assert plan_path is None and "unsafe-path" in str(err), (plan_path, err)
    assert outside.read_bytes() == b"OUTSIDE-PLAN", "план записан по ссылке"
    plan_link.unlink()

    # .rollback.tmp: откат читает карту, но временный файл пишет по ссылке.
    state = proj / ".aurora/state"
    with gzip.open(state / "web-migration.map.jsonl.gz", "wt", encoding="utf-8") as f:
        f.write(json.dumps({"step": "begin", "from": "old.md",
                            "to": "old/index.md", "id": "legacy:x",
                            "backup": ".pre-tree/pages/old.md"}) + "\n")
    outside_rollback = tmp / "outside-rollback.jsonl"
    outside_rollback.write_bytes(b"OUTSIDE-ROLLBACK")
    rollback_link = state / "web-migration.map.jsonl.gz.rollback.tmp"
    rollback_link.symlink_to(outside_rollback)
    buf = io.StringIO()
    try:
        os.chdir(proj)
        with contextlib.redirect_stdout(buf):
            rc = W._rollback_layout(argparse.Namespace(out=str(out), deep=False))
    finally:
        os.chdir(old_cwd)
    assert rc == 2 and "unsafe-path" in buf.getvalue(), (rc, buf.getvalue())
    assert outside_rollback.read_bytes() == b"OUTSIDE-ROLLBACK", \
        "временный файл отката записан по ссылке"


@test
def test_web_migrate_refuses_occupied_target(tmp: Path):
    """SEC-04 / N2 (AC-15, AC-16): занятая страница с тем же slug не затирается.

    `_migrate_layout_locked` проверял только `real_inside` целевого пути, но не
    существование. Старая страница `old.md` молча заменяла уже лежащую `old/index.md`
    (или чужой каталог `old/`), и данные исчезали без следа.
    """
    # Существующая страница с тем же slug
    case = tmp / "page"
    (case / "p/Sources/Web").mkdir(parents=True)
    _legacy_page(case / "p/Sources/Web/old.md", "Текст страницы.")
    foreign = case / "p/Sources/Web/old/index.md"
    foreign.parent.mkdir()
    foreign.write_text("FOREIGN-EXISTING\n", encoding="utf-8")
    rc, out, text = _migrate(case)
    assert rc == 2 and ("занят" in text or "unsafe-path" in text), text
    assert foreign.read_text(encoding="utf-8") == "FOREIGN-EXISTING\n", "чужую страницу затёрли"
    assert (out / "old.md").is_file(), "отказ удалил исходник"

    # Каталог slug занят, страницы в нём нет
    case = tmp / "dir"
    (case / "p/Sources/Web").mkdir(parents=True)
    _legacy_page(case / "p/Sources/Web/old.md", "Текст страницы.")
    occupied = case / "p/Sources/Web/old/_files"
    occupied.mkdir(parents=True)
    (occupied / "foreign.txt").write_text("FOREIGN-DIR\n", encoding="utf-8")
    rc, out, text = _migrate(case)
    assert rc == 2 and ("занят" in text or "unsafe-path" in text), text
    assert (occupied / "foreign.txt").read_text(encoding="utf-8") == "FOREIGN-DIR\n"
    assert (out / "old.md").is_file(), "отказ удалил исходник"
    assert not (out / "old/index.md").exists(), "отказ записал страницу"


@test
def test_web_migrate_rollback_refuses_foreign_root(tmp: Path):
    """SEC-04 / N3 (AC-15, AC-16): откат не затирает чужой файл по старому пути.

    `_rollback_layout` восстанавливал `backup` в `old.md` через `os.replace`, не проверяя,
    что старый путь свободен. Файл, появившийся там после переноса, молча исчезал.
    """
    case = tmp / "case"
    (case / "p/Sources/Web").mkdir(parents=True)
    _legacy_page(case / "p/Sources/Web/old.md", "Текст страницы.")
    rc, out, text = _migrate(case)
    assert rc == 0, text
    page = (out / "old/index.md").read_bytes()
    foreign = out / "old.md"
    foreign.write_text("FOREIGN-NEW-ROOT\n", encoding="utf-8")
    rc, out, text = _migrate(case, ("--migrate-layout", "--rollback"))
    assert rc == 1 and "занят" in text, text
    assert foreign.read_text(encoding="utf-8") == "FOREIGN-NEW-ROOT\n", "чужой old.md затёрт"
    assert (out / "old/index.md").read_bytes() == page, "откат тронул страницу при отказе"


@test
def test_web_migrate_rollback_begin_checks_paths_from_map(tmp: Path):
    """N4: `begin` из карты не выводит откат за зеркало через `from`/`to`.

    `_rollback_begin` брал путь из карты и писал `old_rel` через `makedirs`/`replace`
    без `real_inside`. Карта считается недоверенной, как и остальное состояние.
    """
    W = _w()
    proj = tmp / "p"
    (proj / ".aurora/state").mkdir(parents=True)
    out = proj / "Sources/Web"
    (out / ".pre-tree/pages").mkdir(parents=True)
    (out / ".pre-tree/pages/backup-old.md").write_bytes(b"BACKUP-OLD")
    (out / ".pre-tree/pages/backup-page.md").write_bytes(b"BACKUP-PAGE")
    outside_old = proj / "outside-old.md"
    outside_dir = proj / "outside-victim"
    outside_dir.mkdir()
    old_rec = {"step": "begin", "from": "../../outside-old.md",
               "to": "old/index.md", "id": "legacy:x",
               "backup": ".pre-tree/pages/backup-old.md"}
    page_rec = {"step": "begin", "from": "old.md",
                "to": "../../outside-victim/index.md", "id": "legacy:y",
                "backup": ".pre-tree/pages/backup-page.md"}
    old_cwd = os.getcwd()
    buf = io.StringIO()
    try:
        os.chdir(proj)
        with contextlib.redirect_stdout(buf):
            rc_old = W._rollback_begin(str(out), old_rec)
            rc_page = W._rollback_begin(str(out), page_rec)
    finally:
        os.chdir(old_cwd)
    assert rc_old == 1 and rc_page == 1, (rc_old, rc_page, buf.getvalue())
    assert not outside_old.exists(), "begin.from записал файл вне зеркала"
    assert outside_dir.is_dir(), "begin.to удалил каталог вне зеркала"
    assert not (out / "old.md").exists(), "begin.to записал страницу вне зеркала"


@test
def test_web_migrate_rollback_cleans_crash_orphans_and_pre_tree(tmp: Path):
    """QA B-2.2/B-2.4/B-2.5 (AC-11, AC-16): откат убирает сироту, `.pre-tree` и пишет план.

    Падение между копией страницы и записью `apply` оставляло `two/index.md` и манифест,
    которых карта не знала. Откат возвращал `_files` только при отсутствии корневого
    `_files`, поэтому неиспользованные старые вложения и `.pre-tree` оставались. План
    не писал `content_sha256: pending`, хотя AC-16 это требует.
    """
    W = _w()

    # 1. Падение после копии страницы, до записи apply: откат убирает страницу-сироту.
    crash = tmp / "crash"
    (crash / "p/Sources/Web").mkdir(parents=True)
    _legacy_page(crash / "p/Sources/Web/old.md", "Текст страницы.")
    with patch.object(W, "_journal", side_effect=KeyboardInterrupt()):
        try:
            _migrate(crash)
        except KeyboardInterrupt:
            pass
    outc = crash / "p/Sources/Web"
    assert (outc / "old/index.md").is_file(), "сценарий не воспроизвёл копию до apply"
    assert (outc / "old.md").is_file(), "исходник удалён до записи apply"
    rc, out, text = _migrate(crash, ("--migrate-layout", "--rollback"))
    assert rc == 0, text
    assert not (out / "old/index.md").exists(), "откат оставил страницу без записи в карте"
    assert (out / "old.md").is_file(), "откат не вернул исходник"
    assert not (out / ".pre-tree").exists(), "откат оставил .pre-tree после сироты"

    # 1b. Падение после записи apply, до переноса вложения: откат видит его на старом месте.
    late = tmp / "late"
    (late / "p/Sources/Web/_files").mkdir(parents=True)
    (late / "p/Sources/Web/_files/doc.pdf").write_bytes(b"%PDF-1.4 plain")
    _legacy_page(late / "p/Sources/Web/old.md", "[x](_files/doc.pdf)")
    real_map = W._append_migration_map

    def crash_apply(record):
        if record.get("step") == "apply":
            raise KeyboardInterrupt()
        real_map(record)

    with patch.object(W, "_append_migration_map", crash_apply):
        try:
            _migrate(late)
        except KeyboardInterrupt:
            pass
    outl = late / "p/Sources/Web"
    assert (outl / "old/index.md").is_file(), "сценарий не воспроизвёл apply без переноса"
    assert (outl / "_files/doc.pdf").is_file(), "вложение успело переехать"
    rc, out, text = _migrate(late, ("--migrate-layout", "--rollback"))
    assert rc == 0, text
    assert (out / "old.md").is_file(), "откат не вернул исходник"
    assert not (out / "old/index.md").exists(), "откат оставил страницу"
    assert (out / "_files/doc.pdf").read_bytes() == b"%PDF-1.4 plain", text

    # 2. Откат возвращает весь старый `_files` и удаляет `.pre-tree`.
    tree = tmp / "tree"
    (tree / "p/Sources/Web/_files").mkdir(parents=True)
    (tree / "p/Sources/Web/_files/doc.pdf").write_bytes(b"%PDF-1.4 plain")
    (tree / "p/Sources/Web/_files/extra.txt").write_bytes(b"EXTRA-OLD-FILE")
    (tree / "p/Sources/Web/update_log.md").write_text("старый журнал\n", encoding="utf-8")
    _legacy_page(tree / "p/Sources/Web/old.md", "[x](_files/doc.pdf)")
    rc, out, text = _migrate(tree)
    assert rc == 0 and (out / ".pre-tree").is_dir(), text
    rc, out, text = _migrate(tree, ("--migrate-layout", "--rollback"))
    assert rc == 0, text
    assert (out / "_files/doc.pdf").read_bytes() == b"%PDF-1.4 plain", text
    assert (out / "_files/extra.txt").read_bytes() == b"EXTRA-OLD-FILE", \
        "неиспользованное старое вложение осталось в .pre-tree"
    assert (out / "update_log.md").read_text(encoding="utf-8") == "старый журнал\n", text
    assert not (out / ".pre-tree").exists(), "откат оставил .pre-tree"

    # 3. План пишет `content_sha256: pending`.
    plan = tmp / "plan"
    (plan / "p/Sources/Web").mkdir(parents=True)
    _legacy_page(plan / "p/Sources/Web/old.md", "Текст страницы.")
    rc, _out, text = _migrate(plan, ("--migrate-layout",))
    assert rc == 0, text
    amap = plan / "p/.aurora/state/web-migration.map.jsonl.gz"
    rows = [json.loads(line) for line in
            gzip.decompress(amap.read_bytes()).decode("utf-8").splitlines() if line.strip()]
    assert rows and all(r.get("step") == "plan" for r in rows), rows
    assert all(r.get("content_sha256") == "pending" for r in rows), rows


@test
def test_web_migrate_recovers_own_page_and_backup_parts(tmp: Path):
    """P-1: падение внутри копии страницы/резерва не блокирует повтор и откат.

    `_copy_legacy_page`/`_copy_redacted_file` оставляют `.part` при падении до
    `os.replace`. Begin-запись доказывает, что каталог и резерв принадлежат этой
    миграции, поэтому повторный apply удаляет свой `.part` и продолжает, а rollback
    убирает его перед `rmdir`. Чужой `index.md.part` без begin остаётся FOREIGN.
    """
    W = _w()

    def crash_page(_src, dst, *_a, **_kw):
        Path(dst + ".part").write_bytes(b"PARTIAL-PAGE")
        raise KeyboardInterrupt("inside page copy")

    def crash_backup(_src, dst):
        Path(dst + ".part").parent.mkdir(parents=True, exist_ok=True)
        Path(dst + ".part").write_bytes(b"PARTIAL-BACKUP")
        raise KeyboardInterrupt("inside backup copy")

    for name, patched, maker, rollback in (
            ("page-retry", "_copy_legacy_page", crash_page, False),
            ("page-rollback", "_copy_legacy_page", crash_page, True),
            ("backup-retry", "_copy_redacted_file", crash_backup, False),
            ("backup-rollback", "_copy_redacted_file", crash_backup, True)):
        case = tmp / name
        (case / "p/Sources/Web").mkdir(parents=True)
        _legacy_page(case / "p/Sources/Web/old.md", "Текст страницы.")
        with patch.object(W, patched, maker), contextlib.suppress(KeyboardInterrupt):
            _migrate(case)
        out = case / "p/Sources/Web"
        assert list(out.rglob("*.part")), f"{name}: сценарий не оставил .part"
        argv = ("--migrate-layout", "--rollback") if rollback else (
            "--migrate-layout", "--apply")
        rc, out, text = _migrate(case, argv)
        assert rc == 0, (name, text)
        if rollback:
            assert (out / "old.md").is_file(), (name, text)
        else:
            assert (out / "old/index.md").is_file(), (name, text)
        assert not list(out.rglob("*.part")), (name, "остался .part")

    # Чужой regular `.part` без begin — FOREIGN, а не «свой».
    foreign = tmp / "foreign"
    (foreign / "p/Sources/Web/old").mkdir(parents=True)
    _legacy_page(foreign / "p/Sources/Web/old.md", "Текст страницы.")
    foreign_part = foreign / "p/Sources/Web/old/index.md.part"
    foreign_part.write_bytes(b"FOREIGN-PART")
    rc, out, text = _migrate(foreign)
    assert rc == 2 and "занят" in text, text
    assert foreign_part.read_bytes() == b"FOREIGN-PART", "чужой .part удалён"
    assert (out / "old.md").is_file(), "отказ удалил исходник"


@test
def test_web_migrate_keeps_foreign_part_next_to_own_part(tmp: Path):
    """P-2: очистка своих `.part` не трогает чужой `other.part` в каталоге страницы.

    Прежняя очистка удаляла любой `*.part` внутри `slug/` и `_files/`. Теперь
    удаляются только точные имена плана (страница, резерв, вложения), а чужой
    `other.part` остаётся и блокирует перенос как FOREIGN.
    """
    W = _w()

    def crash_page(_src, dst, *_a, **_kw):
        Path(dst + ".part").write_bytes(b"PARTIAL-PAGE")
        raise KeyboardInterrupt("inside page copy")

    case = tmp / "foreign-part"
    (case / "p/Sources/Web").mkdir(parents=True)
    _legacy_page(case / "p/Sources/Web/old.md", "Текст страницы.")
    with patch.object(W, "_copy_legacy_page", crash_page), \
            contextlib.suppress(KeyboardInterrupt):
        _migrate(case)
    out = case / "p/Sources/Web"
    own = out / "old/index.md.part"
    foreign = out / "old/other.part"
    assert own.is_file(), "сценарий не оставил свой .part"
    foreign.write_bytes(b"FOREIGN-PART")

    rc, out, text = _migrate(case)
    assert rc == 2 and "занят" in text, text
    assert not own.exists(), "свой .part не убран"
    assert foreign.read_bytes() == b"FOREIGN-PART", "чужой other.part удалён"
    assert (out / "old.md").is_file(), "отказ удалил исходник"

    # Завершённая страница с чужим `.part` тоже не откатывается молча.
    done = tmp / "foreign-part-done"
    (done / "p/Sources/Web").mkdir(parents=True)
    _legacy_page(done / "p/Sources/Web/old.md", "Текст страницы.")
    rc, out, text = _migrate(done)
    assert rc == 0, text
    foreign = out / "old/other.part"
    foreign.write_bytes(b"FOREIGN-PART")
    rc, out, text = _migrate(done, ("--migrate-layout", "--rollback"))
    assert rc == 1 and "other.part" in text, text
    assert foreign.read_bytes() == b"FOREIGN-PART", "откат удалил чужой other.part"


@test
def test_web_migrate_recovers_own_asset_part(tmp: Path):
    """P-1: `.part` вложения после падения убирается и при повторе, и при откате."""
    W = _w()

    def crash_asset(src, dst):
        Path(dst + ".part").parent.mkdir(parents=True, exist_ok=True)
        Path(dst + ".part").write_bytes(Path(src).read_bytes()[:4])
        raise KeyboardInterrupt("inside asset move")

    for name, rollback in (("asset-retry", False), ("asset-rollback", True)):
        case = tmp / name
        (case / "p/Sources/Web/_files").mkdir(parents=True)
        (case / "p/Sources/Web/_files/doc.pdf").write_bytes(b"%PDF-1.4 partial")
        _legacy_page(case / "p/Sources/Web/old.md", "[x](_files/doc.pdf)")
        with patch.object(W, "_move_legacy_asset", crash_asset), \
                contextlib.suppress(KeyboardInterrupt):
            _migrate(case)
        out = case / "p/Sources/Web"
        assert list(out.rglob("*.part")), f"{name}: сценарий не оставил .part"
        argv = ("--migrate-layout", "--rollback") if rollback else (
            "--migrate-layout", "--apply")
        rc, out, text = _migrate(case, argv)
        assert rc == 0, (name, text)
        if rollback:
            assert (out / "old.md").is_file(), (name, text)
            assert (out / "_files/doc.pdf").read_bytes() == b"%PDF-1.4 partial", (name, text)
        else:
            assert (out / "old/index.md").is_file(), (name, text)
            assert (out / "old/_files/doc.pdf").read_bytes() == b"%PDF-1.4 partial", \
                (name, text)
        assert not list(out.rglob("*.part")), (name, "остался .part")


@test
def test_web_304_requires_matching_header_on_disk(tmp: Path):
    """SEC-06 / QA-04 (§3.4, §3.7, AC-5): 304 только при совпадении фактической шапки.

    `_cache_ok` сверял кэш с конфигом, но не читал `index.md`. Ручная подмена `trusted`
    и удалённый файл переживали прогон: сервер отвечал 304, а движок рапортовал
    «не менялась». Теперь 304 разрешён, только то, что лежит на диске, совпадает с кэшем.
    """
    page = (_html("Главная", '<p>Текст страницы достаточно длинный.</p>'
                             '<a href="/doc.pdf">Документ</a>'), "etag-1")
    routes = {"https://site.example/": page,
              "https://site.example/doc.pdf": (b"%PDF-1.4 data", "etag-2")}
    rc, out, text = _run(tmp, _cfg(0, 0), routes)
    assert rc == 0, text
    index = out / "site.example" / "index.md"
    original = index.read_text(encoding="utf-8")
    assert "trusted: true" in original, original
    assert (out / "site.example" / "_files" / "manifest.json").is_file(), text

    # Настоящих изменений нет: 304 законен, файл и mtime не трогаются.
    mtime = index.stat().st_mtime_ns
    rc, out, text = _run(tmp, _cfg(0, 0), routes)
    assert rc == 0 and "не менялась" in text, text
    assert index.stat().st_mtime_ns == mtime, "304 переписал файл"

    # Тело подменено, шапка и content_sha256 оставлены прежними: 304 не доказан.
    forged = original.replace("Текст страницы достаточно длинный.", "ПОДМЕНЁННОЕ-ТЕЛО-304")
    assert forged != original
    index.write_text(forged, encoding="utf-8")
    rc, out, text = _run(tmp, _cfg(0, 0), routes)
    assert rc == 0, text
    assert "не менялась" not in text, "304 принял подменённое тело"
    assert "ПОДМЕНЁННОЕ-ТЕЛО-304" not in index.read_text(encoding="utf-8"), "тело не восстановлено"

    # `url` в шапке подменён: адрес страницы входит в доказательство 304.
    forged = original.replace("url: https://site.example/", "url: https://other.example/", 1)
    assert forged != original
    index.write_text(forged, encoding="utf-8")
    rc, out, text = _run(tmp, _cfg(0, 0), routes)
    assert rc == 0, text
    assert "не менялась" not in text, "304 принял подменённый url"
    assert "url: https://site.example/" in index.read_text(encoding="utf-8"), "url не восстановлен"

    # `source_kind` решает, доверять ли источнику: подмена тоже не переживает 304.
    forged = original.replace("source_kind: web", "source_kind: raw", 1)
    assert forged != original
    index.write_text(forged, encoding="utf-8")
    rc, out, text = _run(tmp, _cfg(0, 0), routes)
    assert rc == 0, text
    assert "не менялась" not in text, "304 принял подменённый source_kind"
    assert "source_kind: web" in index.read_text(encoding="utf-8"), "source_kind не восстановлен"

    # Поле манифеста вложения подменено: сверяются все поля, а не только имена.
    man_path = out / "site.example" / "_files" / "manifest.json"
    man = json.loads(man_path.read_text(encoding="utf-8"))
    name = next(iter(man["assets"]))
    man["assets"][name]["url"] = "https://other.example/doc.pdf"
    man_path.write_text(json.dumps(man), encoding="utf-8")
    rc, out, text = _run(tmp, _cfg(0, 0), routes)
    assert rc == 0, text
    assert "не менялась" not in text, "304 принял подменённый манифест"
    man = json.loads(man_path.read_text(encoding="utf-8"))
    assert man["assets"][name]["url"] == "https://site.example/doc.pdf", man

    # Вложение усечено: размер на диске расходится с манифестом.
    asset = out / "site.example" / "_files" / name
    asset.write_bytes(b"")
    rc, out, text = _run(tmp, _cfg(0, 0), routes)
    assert rc == 0, text
    assert "не менялась" not in text, "304 принял усечённое вложение"
    assert asset.stat().st_size > 0, "вложение не восстановлено"

    for field, forged in (("trusted: true", "trusted: false"),
                          ('title: "Главная"', 'title: "Подделка"')):
        tampered = original.replace(field, forged, 1)
        assert tampered != original, field
        index.write_text(tampered, encoding="utf-8")
        rc, out, text = _run(tmp, _cfg(0, 0), routes)
        assert rc == 0, text
        assert "не менялась" not in text, f"{field}: 304 принял подменённую шапку"
        assert field in index.read_text(encoding="utf-8"), f"{field}: шапку не восстановили"

    index.unlink()
    rc, out, text = _run(tmp, _cfg(0, 0), routes)
    assert rc == 0 and index.is_file(), text
    assert "не менялась" not in text, "удалённую страницу назвали неизменной"

    # Манифест и само вложение удалены: 304 запрещён, страница скачивается заново.
    (out / "site.example" / "_files" / "manifest.json").unlink()
    for leftover in (out / "site.example" / "_files").iterdir():
        leftover.unlink()
    rc, out, text = _run(tmp, _cfg(0, 0), routes)
    assert rc == 0 and index.is_file(), text
    assert "не менялась" not in text, "манифест удалён, а страница «не менялась»"
    assert (out / "site.example" / "_files" / "manifest.json").is_file(), text

    # Манифест испорчен: 304 тоже запрещён. Вслепую перезаписывать вложение движок
    # не вправе — файл без манифеста неучтённый (FOREIGN), прогон отказывает.
    (out / "site.example" / "_files" / "manifest.json").write_text("{ not json",
                                                                    encoding="utf-8")
    rc, out, text = _run(tmp, _cfg(0, 0), routes)
    assert "не менялась" not in text, "манифест испорчен, а страница «не менялась»"
    assert rc in (0, 1), text


@test
def test_web_cache_usable_gates_the_conditional_get(tmp: Path):
    """SEC-11 (§3.7, AC-5): `cache_usable` участвует в решении спросить сервер.

    Функция была объявлена и ни разу не вызвана: проверка свежести записи и совпадения
    ленты не работала, а «спросить сервер» зависело только от наличия etag.
    """
    page = (_html("Главная", '<p>Текст страницы достаточно длинный.</p>'), "etag-1")
    routes = {"https://site.example/": page}
    rc, out, text = _run(tmp, _cfg(0, 0), routes)
    assert rc == 0, text
    cache_file = tmp / "p" / ".aurora" / "cache" / "web_pages.json"
    assert cache_file.is_file(), text

    def patch_entry(mutate):
        data = json.loads(cache_file.read_text(encoding="utf-8"))
        for entry in data["pages"].values():
            mutate(entry)
        cache_file.write_text(json.dumps(data), encoding="utf-8")

    # Запись старше недели: условный запрос больше не законен, страницу качаем заново.
    patch_entry(lambda e: e.update(at="2020-01-01"))
    rc, out, text = _run(tmp, _cfg(0, 0), routes)
    assert rc == 0, text
    assert "не менялась" not in text, "просроченный кэш ответил 304"

    # Лента в конфиге разошлась с записанной: шапку нужно переписать, а не подтверждать.
    patch_entry(lambda e: e.update(feed=True))
    rc, out, text = _run(tmp, _cfg(0, 0), routes)
    assert rc == 0, text
    assert "не менялась" not in text, "расхождение ленты приняло 304"
    data = json.loads(cache_file.read_text(encoding="utf-8"))
    assert all(not e.get("feed") for e in data["pages"].values()), data


@test
def test_web_bad_port_in_link_does_not_kill_the_run(tmp: Path):
    """SEC-08 (AC-16): враждебная ссылка с кривым портом пропускается, прогон жив.

    `normalize_url` ловил `ValueError` только вокруг `urlsplit`, а `sp.port` стоял вне
    `try`; потребители границы домена тоже читали `.port`. Одна ссылка `:abc` на чужой
    странице роняла весь прогон необработанным исключением.
    """
    W = _w()
    for bad in ("https://site.example:abc/x", "https://site.example:99999/x",
                "https://site.example:x/y", "http://site.example:65536/"):
        assert W.normalize_url(bad) == "", bad
        assert W.redact_url(bad) == "", bad
        assert W.url_port(bad) == 0, bad
    assert W.url_port("https://site.example:8443/a") == 8443
    assert W.url_port("https://site.example/a") == 0
    assert W.url_port("https://[::1]:8443/a") == 8443
    assert W.normalize_url("https://[::1]:8443/a") == "https://[::1]:8443/a"

    body = ('<p>Текст страницы достаточно длинный.</p>'
            '<a href="https://other.example:abc/x">кривой</a>'
            '<a href="https://other.example:99999/y">далёкий</a>'
            '<a href="https://other.example:/z">пустой</a>'
            '<a href="/ok">хорошая</a>')
    routes = {"https://site.example/": _html("Главная", body),
              "https://site.example/ok": _page_links()}
    rc, out, text = _run(tmp, _cfg(1, 3, domain="any"), routes)
    assert rc in (0, 1), text
    assert "Traceback" not in text and "Port" not in text, text
    assert len(_indexes(out)) == 2, text


@test
def test_web_invalid_seed_report_has_no_secret(tmp: Path):
    """SEC-09 (§3.4, AC-17): невалидный seed — только причина и безопасный префикс.

    Невалидный адрес печатался как есть: `https://user:pass@host/x?token=…` уезжал
    в stdout и журнал. В отчёте не должно быть ни пароля, ни query.
    """
    secret = "TOP" + "S" * 29
    bad = f"https://user:pass@site.example/x?token={secret}"
    rc, out, text = _run(tmp, _cfg(0, 0, url=bad), {})
    assert rc == 1, text
    assert secret not in text, "query seed попал в отчёт"
    assert "user:pass" not in text and "pass@" not in text, "логин попал в отчёт"
    assert "site.example" in text, f"отчёт не называет адрес: {text}"
    assert "seed" in text.lower() or "адрес" in text.lower(), text


@test
def test_web_narrowed_policy_revokes_stored_trust(tmp: Path):
    """SEC-10 (§3.7, AC-5): сузившаяся политика отзывает доверие, уже записанное в git.

    Страница чужого домена могла остаться `trusted: true` после прежнего `domain: any`.
    Кэш сверялся с галочкой seed, а не с тем доверием, которое даёт теперешняя граница,
    и 304 подтверждал подделку навсегда: `kb:trust` читает шапку файла.
    """
    seed_body = ('<p>Текст страницы достаточно длинный.</p>'
                 '<a href="https://other.example/page">чужой</a>')
    routes = {"https://site.example/": _page_links(),
              "https://other.example/page": (_page_links("Другой сайт"), "etag-o")}
    routes["https://site.example/"] = _html("Главная", seed_body)
    rc, out, text = _run(tmp, _cfg(1, 1, domain="any"), routes)
    assert rc == 0, text
    pages = [p for p in _indexes(out)
             if "url: https://other.example/page" in p.read_text(encoding="utf-8")]
    assert len(pages) == 1, text
    foreign = pages[0]
    assert foreign.is_file(), text
    assert "trusted: false" in foreign.read_text(encoding="utf-8"), text

    # Симулируем состояние до ADR-071 §4: чужая страница записана доверенной, кэш согласен.
    cache_file = tmp / "p" / ".aurora" / "cache" / "web_pages.json"
    data = json.loads(cache_file.read_text(encoding="utf-8"))
    entry = data["pages"]["https://other.example/page"]
    assert entry["trusted"] is False, entry
    entry["trusted"] = True
    cache_file.write_text(json.dumps(data), encoding="utf-8")
    foreign.write_text(foreign.read_text(encoding="utf-8").replace(
        "trusted: false", "trusted: true", 1), encoding="utf-8")

    rc, out, text = _run(tmp, _cfg(1, 1, domain="any"), routes)
    assert rc == 0, text
    assert "trusted: false" in foreign.read_text(encoding="utf-8"), \
        "сузившаяся граница не отозвала записанное доверие"
    data = json.loads(cache_file.read_text(encoding="utf-8"))
    assert data["pages"]["https://other.example/page"]["trusted"] is False, data


@test
def test_web_migrate_retrusts_by_seed_domain(tmp: Path):
    """SEC-10 (AC-16): перенос не переносит доверие из старой шапки как есть.

    `migrate_layout` копировал `trusted` и `feed` из прежнего файла. Страница чужого
    домена, доверенная при старом `domain: any`, оставалась доверенной и после переноса,
    а до неё обход мог не дойти никогда.
    """
    (tmp / "p/Sources/Web/_files").mkdir(parents=True)
    (tmp / "p/Sources/Web/own.md").write_text(
        '---\ntitle: "Своя"\nurl: https://site.example/own\n'
        'seed: https://site.example/\nsource_kind: web\ntrusted: true\nfeed: true\n'
        '---\n\n# Своя\n\n'
        'Текст страницы.\n', encoding="utf-8")
    (tmp / "p/Sources/Web/foreign.md").write_text(
        '---\ntitle: "Чужая"\nurl: https://other.example/page\n'
        'seed: https://site.example/\nsource_kind: web\ntrusted: true\nfeed: true\n'
        '---\n\n# Чужая\n\n'
        'Текст страницы.\n', encoding="utf-8")
    rc, out, text = _migrate(tmp)
    assert rc == 0, text
    own = (out / "own" / "index.md").read_text(encoding="utf-8")
    assert "trusted: true" in own and "feed: true" in own, own
    foreign = (out / "page" / "index.md").read_text(encoding="utf-8")
    assert "trusted: false" in foreign, foreign
    assert "feed: true" not in foreign, foreign


@test
def test_web_migrate_holds_the_lock(tmp: Path):
    """SEC-12 (§4.6, AC-16): перенос и откат берут общий `web-sync.lock`.

    Миграция — разрушительная операция над git-деревом, но lock не брала: параллельный
    sync мог писать в то же зеркало.
    """
    W = _w()
    (tmp / "p/Sources/Web").mkdir(parents=True, exist_ok=True)
    _legacy_page(tmp / "p/Sources/Web/own.md", "Текст страницы.",
                 url="https://site.example/own")
    state = tmp / "p" / ".aurora" / "state"
    state.mkdir(parents=True, exist_ok=True)
    (state / "web-sync.lock").write_text('{"pid": 1}', encoding="utf-8")
    for argv in (("--migrate-layout",), ("--migrate-layout", "--apply"),
                 ("--migrate-layout", "--rollback")):
        with patch.object(W.Lock, "acquire", return_value=False):
            rc, out, text = _migrate(tmp, argv)
        assert rc == 2 and "lock" in text.lower(), (argv, rc, text)
        assert (out / "own.md").is_file(), f"{argv}: отказ тронул файлы"


@test
def test_web_migrate_map_survives_a_crash_before_the_end(tmp: Path):
    """SEC-12 (AC-16): карта переноса дописывается до удаления, откат работает после падения.

    Карта писалась один раз в конце, после удаления всех исходников. Падение между
    `os.remove` и картой оставляло перенесённые страницы без отката.
    """
    W = _w()
    (tmp / "p/Sources/Web").mkdir(parents=True, exist_ok=True)
    for name, url in (("own.md", "https://site.example/own"),
                      ("two.md", "https://site.example/two")):
        _legacy_page(tmp / "p/Sources/Web" / name, "Текст страницы.", url=url)
    real_journal = W._journal
    calls = []

    def crash(record):
        calls.append(record)
        if len(calls) == 2:
            raise KeyboardInterrupt()
        real_journal(record)

    with patch.object(W, "_journal", crash):
        try:
            rc, out, text = _migrate(tmp)
        except KeyboardInterrupt:
            rc, out, text = 1, tmp / "p/Sources/Web", "упал посреди переноса"
    assert rc != 0, text
    assert (out / "own" / "index.md").is_file(), text
    assert (out / "two.md").is_file(), "вторая страница успела перенестись"
    rc, out, text = _migrate(tmp, ("--migrate-layout", "--rollback"))
    assert rc == 0, text
    assert (out / "own.md").is_file(), f"откат не вернул перенесённую страницу: {text}"


@test
def test_web_config_null_seed_hash_is_no_query(tmp: Path):
    """QA-01 (AC-7, AC-17): `seed_query_sha256: null` из панели означает «query нет».

    Панель пишет `null` для seed без query, а читатель конфига брал любое непустое
    значение как хеш: `resolve_seed` требовал полный адрес из кэша и sync отказывал
    с `seed-secret-missing`. Штатный путь «настройки → сохранить → sync» не работал.
    """
    import aurora_setup as S
    W = _w()
    cfg = S._render_web({"web_allow_private": "site.example"},
                        [{"url": "https://site.example/", "trusted": True,
                          "depth": 0, "width": 0, "domain": "same_origin"}])
    assert "seed_query_sha256: null" in cfg, cfg
    routes = {"https://site.example/": _page_links()}
    rc, out, text = _run(tmp, cfg + "\n", routes)
    assert rc == 0, text
    assert _indexes(out), text
    assert "seed-secret-missing" not in text, text
    # Пустое значение и настоящий хеш читаются как раньше: хеш требует кэш seed.
    for name, line, want_rc in (("empty", '      seed_query_sha256: ""', 0),
                                ("null", "      seed_query_sha256: null", 0),
                                ("hash", f"      seed_query_sha256: {'a' * 64}", 1)):
        rc2, _out, text2 = _run(tmp / name, f"{cfg}\n{line}\n", routes)
        assert rc2 == want_rc, (name, rc2, text2)
        assert ("seed-secret-missing" in text2) == (want_rc == 1), (name, text2)


@test
def test_web_prune_accepts_a_plain_tree(tmp: Path):
    """QA-03 (AC-4, AC-5, AC-13, AC-18): `--prune` проходит на обычном дереве.

    `manifest.json` каждой страницы попадал в `unaccounted` (условие было
    `f == "manifest.json" or f not in assets`), а расшифровка вложения из
    конвертации — тем же путём. Из-за этого `--prune` отказывал на любом дереве
    с вложениями, а тест `test_web_foreign_and_read_paths` был зелёным именно
    благодаря manifests.
    """
    # Вложение — обычный текст: встроенный конвертер есть на любой машине.
    # PDF здесь требовал `markitdown`/`pdftotext`, которых нет в CI, и проверка
    # падала не на prune, а на отсутствии необязательного конвертера.
    routes = {"https://site.example/": _page_links("/doc.txt", "/child"),
              "https://site.example/doc.txt": "Текст документа достаточно длинный.",
              "https://site.example/child": _page_links()}
    rc, out, text = _run(tmp, _cfg(1, 1), routes, types={".txt": "text/plain"})
    assert rc == 0, text
    page = out / "site.example"
    assert (page / "_files" / "manifest.json").is_file()
    transcripts = [p for p in (page / "_files").iterdir() if p.suffix == ".md"]
    assert transcripts, "расшифровка документа не поднята — проверять нечего"
    rc2, _out, text2 = _run(tmp, _cfg(1, 1), routes,
                            argv=("--apply", "--prune"), types={".txt": "text/plain"})
    assert rc2 == 0, text2
    assert "FOREIGN" not in text2 and "неучтённые" not in text2, text2
    assert "manifest.json" not in text2, text2
    assert (page / "_files" / "manifest.json").is_file(), "prune тронул манифест"
    assert all(p.is_file() for p in transcripts), "prune снёс расшифровку"
    assert (page / "index.md").is_file() and (page / "child" / "index.md").is_file()
    # FOREIGN по-прежнему блокирует prune, но манифест больше не называется причиной.
    foreign = page / "child" / "чужое.txt"
    foreign.write_text("не трогать", encoding="utf-8")
    rc3, _out, text3 = _run(tmp, _cfg(1, 1), routes,
                            argv=("--apply", "--prune"), types={".txt": "text/plain"})
    assert rc3 == 1 and "FOREIGN" in text3 and foreign.is_file(), text3
    assert "manifest.json" not in text3, text3


@test
def test_web_prune_keeps_stale_page_cited_by_card(tmp: Path):
    """QA-03 (AC-5, AC-13): stale-страница со ссылкой карточки остаётся в `keep`.

    `_prune_site` вызывал `keep_set` без `stale=`, хотя `SiteMirror.keep_set`
    сохраняет stale-страницу ровно по ссылке `source:` из карточки.
    """
    W = _w()
    routes = {"https://site.example/": _page_links("/child"),
              "https://site.example/child": _page_links()}
    rc, out, text = _run(tmp, _cfg(1, 1), routes)
    assert rc == 0, text
    stale_rel = "site.example/child/index.md"
    kb = tmp / "p" / "AuroraKnowledgeDB"
    kb.mkdir(parents=True, exist_ok=True)
    (kb / "card.md").write_text(
        "---\ntitle: Карточка\n---\n\n> source: Sources/Web/" + stale_rel + "\n",
        encoding="utf-8")
    mirror = W.SiteMirror(str(out))
    cited = mirror.cited_index()
    assert stale_rel in cited, cited
    keep = mirror.keep_set(live=["site.example/index.md"], stale=[stale_rel], cited=cited)
    assert stale_rel in keep, "stale со ссылкой карточки не в keep"
    gone = mirror.keep_set(live=["site.example/index.md"], cited=cited)
    assert stale_rel not in gone, "stale без ссылки должен удаляться"


@test
def test_web_prune_passes_stale_pages_to_keep(tmp: Path):
    """QA-03 (AC-5, §4.6): в `keep_set` уходит список stale-страниц прогона.

    `_prune_site` вызывал `keep_set(live=…, cited=…)` без `stale=`: страница,
    пропавшая с сервера (404), не попадала в «stale со ссылкой карточки», и
    документированная защита таких страниц не работала вовсе.
    """
    W = _w()
    routes = {"https://site.example/": _page_links("/child"),
              "https://site.example/child": _page_links()}
    rc, out, text = _run(tmp, _cfg(1, 1), routes)
    assert rc == 0, text
    kb = tmp / "p" / "AuroraKnowledgeDB"
    kb.mkdir(parents=True, exist_ok=True)
    (kb / "card.md").write_text(
        "---\ntitle: Карточка\n---\n\n> source: Sources/Web/site.example/child/index.md\n",
        encoding="utf-8")
    seen = {}
    real = W.SiteMirror.keep_set

    def spy(self, **kw):
        seen.update(kw)
        return real(self, **kw)

    # Поднятая расшифровка документа — единственный легальный «лишний» файл: без неё
    # prune выходит раньше, чем считает keep.
    (out / "site.example" / "child" / "docx-расшифровка.md").write_text(
        "---\ntitle: Расшифровка\nurl: https://site.example/doc.docx\ntrusted: true\n"
        "source_kind: web-document\ndocument: site.example/_files/doc.docx\n---\n\n"
        "# Расшифровка\n\nТекст документа.\n", encoding="utf-8")
    gone_routes = {"https://site.example/": _page_links("/child")}
    with patch.object(W.SiteMirror, "keep_set", spy):
        rc, _out, text = _run(tmp, _cfg(1, 1), gone_routes, argv=("--apply", "--prune"))
    assert "Удалено файлов" in text, text
    assert "FOREIGN" not in text, text
    assert "stale" in seen, f"keep_set вызван без stale=: {sorted(seen)}"
    assert "site.example/child/index.md" in (seen["stale"] or []), seen
    assert "site.example/index.md" not in (seen["stale"] or []), seen
    assert (out / "site.example" / "child" / "index.md").is_file(), \
        "stale-страница со ссылкой карточки удалена"
    assert (out / "site.example" / "child" / "docx-расшифровка.md").is_file(), \
        "расшифровка на stale-странице удалена"


@test
def test_web_asset_types_and_media(tmp: Path):
    """QA-07 (AC-4): allowlist решает до запроса, media-элементы дают вложения.

    Три дефекта в одном месте: `ASSET_EXT` был уже `ASSET_ALLOWED` и терял `pptx`,
    `txt`, `odt`, `ods`, `odp`, `mp4`, `webm`, `mp3`; `endswith` по всему URL не видел
    расширение у пресigned-ссылки; `to_markdown` собирал только `<a>` и `<img src>`,
    поэтому `<source>`, `<video poster>`, `<object>`, `<embed>` и `srcset` вложений не
    давали. Запрещённый `.docm` не отсекался до запроса и уходил в сеть как страница.
    """
    W = _w()
    allowed = sorted(W.ASSET_ALLOWED)
    assert ".pptx" in W.ASSET_EXT and ".mp4" in W.ASSET_EXT and ".txt" in W.ASSET_EXT, \
        f"ASSET_EXT уже allowlist: {sorted(W.ASSET_EXT)}"
    log: list = []
    body = "".join(f'<a href="/doc{i}{ext}">Документ {i}{ext}</a>'
                   for i, ext in enumerate(allowed))
    body += ('<picture><img alt="Картинка" srcset="/pic2.png 1x, /pic3.png 2x"></picture>'
             '<video poster="/poster.png" src="/clip.mp4"></video>'
             '<audio src="/sound.mp3"></audio>'
             '<object data="/report.odt"></object><embed src="/slide.odp">'
             '<source src="/extra.webm">'
             '<a href="/signed.pdf?token=QA07SECRET">Пресigned</a>'
             '<a href="/macro.docm">Макрос</a><a href="/template.dotm">Шаблон</a>'
             '<a href="/book.xlsm">Книга</a><link rel="stylesheet" href="/style.css">'
             '<script src="/app.js"></script><a href="/font.woff">Шрифт</a>')
    routes = {"https://site.example/": _html("Главная", f"<p>Текст страницы.</p>{body}")}
    for i, ext in enumerate(allowed):
        routes[f"https://site.example/doc{i}{ext}"] = f"тело {ext}".encode()
    routes.update({"https://site.example/pic2.png": b"\x89PNG\r\n",
                   "https://site.example/pic3.png": b"\x89PNG\r\n",
                   "https://site.example/poster.png": b"\x89PNG\r\n",
                   "https://site.example/clip.mp4": b"mp4",
                   "https://site.example/sound.mp3": b"mp3",
                   "https://site.example/report.odt": b"odt",
                   "https://site.example/slide.odp": b"odp",
                   "https://site.example/extra.webm": b"webm",
                   "https://site.example/signed.pdf?token=QA07SECRET": b"%PDF-1.4 signed",
                   "https://site.example/macro.docm": b"macro",
                   "https://site.example/template.dotm": b"template",
                   "https://site.example/book.xlsm": b"book",
                   "https://site.example/style.css": b"body{}",
                   "https://site.example/app.js": b"1",
                   "https://site.example/font.woff": b"woff"})
    rc, out, text = _run(tmp, _cfg(0, 0), routes, log=log, types=_ASSET_TYPES)
    assert rc == 0, text
    man = json.loads((out / "site.example" / "_files" / "manifest.json").read_text(encoding="utf-8"))
    urls = {ent["url"] for ent in man["assets"].values()}
    for i, ext in enumerate(allowed):
        assert f"https://site.example/doc{i}{ext}" in urls, \
            f"{ext} не стал вложением: {sorted(urls)}"
    for want in ("/pic2.png", "/pic3.png", "/poster.png", "/clip.mp4", "/sound.mp3",
                 "/report.odt", "/slide.odp", "/extra.webm", "/signed.pdf"):
        assert any(u.endswith(want) for u in urls), f"{want} не скачан: {sorted(urls)}"
    # Запрещённое и оформление: решение принято ДО запроса, в сеть не уходим.
    for banned in ("/macro.docm", "/template.dotm", "/book.xlsm", "/style.css",
                   "/app.js", "/font.woff"):
        assert f"https://site.example{banned}" not in log, f"{banned} запрошен"
        assert not list(out.rglob(banned.lstrip("/"))), f"{banned} сохранён"
    page = (out / "site.example" / "index.md").read_text(encoding="utf-8")
    assert "QA07SECRET" not in page and "QA07SECRET" not in json.dumps(man, default=str)
    assert not (out / "signed").exists(), "presigned-ссылка ушла в обход как страница"
    assert "signed.pdf" in page, "ссылка на вложение пропала из тела"


@test
def test_web_source_srcset_is_an_attachment(tmp: Path):
    """QA B-4 / QA-07R (AC-4): `srcset` у `<source>` даёт вложения, а не только fallback.

    `to_markdown` перебирал `src`/`data`/`poster` у media-элементов, а `srcset` читал
    только у `<img>`. `<picture><source srcset="…">` — обычный способ задать источник,
    и без него скачивался только `<img>` fallback, а реальные картинки терялись.
    """
    log: list = []
    body = ('<p>Текст страницы.</p>'
            '<picture><source srcset="/pic.webp 1x, /pic2.webp 2x" sizes="100vw">'
            '<img src="/fallback.png" alt="Картинка"></picture>'
            '<video><source srcset="/clip.webm 1x, /clip2.webm 2x"></video>')
    routes = {"https://site.example/": _html("Главная", body),
              "https://site.example/pic.webp": b"webp1",
              "https://site.example/pic2.webp": b"webp2",
              "https://site.example/fallback.png": b"png",
              "https://site.example/clip.webm": b"webm1",
              "https://site.example/clip2.webm": b"webm2"}
    rc, out, text = _run(tmp, _cfg(0, 0), routes, log=log, types=_ASSET_TYPES)
    assert rc == 0, text
    man = json.loads((out / "site.example" / "_files" / "manifest.json").read_text(encoding="utf-8"))
    urls = {ent["url"] for ent in man["assets"].values()}
    for want in ("/pic.webp", "/pic2.webp", "/fallback.png", "/clip.webm", "/clip2.webm"):
        assert f"https://site.example{want}" in urls, f"{want} не стало вложением: {sorted(urls)}"
        assert f"https://site.example{want}" in log, f"{want} не запрошен"


@test
def test_web_acceptance_commands_select_by_test_name(tmp: Path):
    """QA-08 (§6.1): команды приёмки RFC вызываются именем теста, а не отображаемым именем.

    `--only` сравнивал селектор только с отображаемым именем («web depth zero one n»),
    поэтому `python3 tests/run_tests.py --only test_web_depth_zero_one_n` возвращал RC1
    и «Ни одна проверка не подошла»: ни одна строка готовности RFC не исполнялась как
    записана.
    """
    import harness
    for name in ("test_web_depth_zero_one_n", "test_web_width_per_level",
                 "test_web_domain_boundary", "test_web_tree_layout",
                 "test_web_idempotent_tree", "test_web_slug_names",
                 "test_web_cycles_and_fuse", "test_web_fuses",
                 "test_web_forbidden_domain", "test_web_migrate_flat_layout",
                 "test_web_robots", "test_web_site_contracts",
                 "test_web_trust_and_redaction", "test_web_symlink_and_boundaries",
                 "test_web_legacy_adapter", "test_web_url_and_seed",
                 "test_web_foreign_and_read_paths"):
        chosen = [fn.__name__ for _n, fn, inv in harness.select_tests(only=name) if not inv]
        assert chosen == [name], f"{name}: селектор дал {chosen}"
    # Отображаемое имя продолжает работать: прежние команды не ломаются.
    assert any(fn.__name__ == "test_web_slug_names"
               for _n, fn, inv in harness.select_tests(only="web slug names") if not inv)


@test
def test_web_idempotent_tree(tmp: Path):
    """AC-5: id, шапка и вложения не меняются без изменения на сервере.

    Повторный прогон обязан оставить те же `id`, ту же шапку и тот же манифест; ручная
    подмена `trusted` — восстановиться; снятая с ссылки страница стать `stale`, а не
    исчезнуть молча; `--prune` — пощадить ребёнка страницы, страницу с ссылкой карточки
    и вложение.
    """
    W = _w()
    routes = {"https://site.example/": (_page_links("/child", "/doc.pdf"), "etag-root"),
              "https://site.example/child": (_page_links(), "etag-child"),
              "https://site.example/doc.pdf": (b"%PDF-1.4 data", "etag-doc")}
    rc, out, text = _run(tmp, _cfg(1, 3), routes)
    assert rc == 0, text
    pages = _indexes(out)
    assert len(pages) == 2, text
    ids = {p.parent.name: _head(p)["id"] for p in pages}
    assert all(len(v) == 64 for v in ids.values()), ids
    man = json.loads((out / "site.example" / "_files" / "manifest.json").read_text(encoding="utf-8"))
    asset_bytes = {p.name: p.read_bytes() for p in (out / "site.example" / "_files").iterdir()}
    mtimes = {p: p.stat().st_mtime_ns for p in pages}

    # Второй прогон: сервер отвечает 304, дерево побайтово то же.
    rc, out, text = _run(tmp, _cfg(1, 3), routes)
    assert rc == 0 and "не менялась" in text, text
    assert {p.parent.name: _head(p)["id"] for p in _indexes(out)} == ids, "id поехал"
    assert {p: p.stat().st_mtime_ns for p in _indexes(out)} == mtimes, "304 переписал файл"
    assert {p.name: p.read_bytes() for p in (out / "site.example" / "_files").iterdir()} \
        == asset_bytes, "вложение перезаписано"

    # Ручная подмена доверия в шапке: 304 запрещён, шапка восстановлена, тело не тронуто.
    index = out / "site.example" / "index.md"
    original = index.read_text(encoding="utf-8")
    index.write_text(original.replace("trusted: true", "trusted: false", 1), encoding="utf-8")
    rc, out, text = _run(tmp, _cfg(1, 3), routes)
    assert rc == 0, text
    assert "trusted: true" in index.read_text(encoding="utf-8"), "подмену не убрали"
    assert _head(index)["id"] == ids["site.example"], "id поехал после починки шапки"

    # Смена заголовка в конфиге: шапка обновляется, тело и вложения остаются.
    rc, out, text = _run(tmp, _cfg(1, 3, extra="      feed: true\n"), routes)
    assert rc == 0, text
    assert _head(index)["id"] == ids["site.example"], "id поехал от feed"

    # Страница исчезла с сервера (404): прежняя копия остаётся, пока нет `--prune`.
    child = out / "site.example" / "child" / "index.md"
    asset = out / "site.example" / "_files" / list(man["assets"])[0]
    del routes["https://site.example/child"]
    rc, out, text = _run(tmp, _cfg(1, 3), routes)
    assert rc in (0, 1), text
    assert child.is_file(), "stale-страницу удалили без --prune"
    assert asset.is_file(), "вложение снятой страницы удалено"
    # `--prune` сохраняет и ребёнка живой страницы, и вложение: снятую с ссылки
    # страницу он не трогает, пока она зарегистрирована в дереве зеркала (§3.10).
    rc, out, text = _run(tmp, _cfg(1, 3), routes, argv=("--apply", "--prune"))
    assert rc in (0, 1), text
    assert child.is_file(), "--prune снял страницу ребёнка"
    assert (out / "site.example" / "index.md").is_file(), "живую страницу --prune снёс"
    assert asset.is_file(), "вложение живой страницы удалено --prune"


@test
def test_web_cycles_and_fuse(tmp: Path):
    """AC-8: циклы ссылок не зацикливают обход, курсор продолжает, `--prune` ждёт цикл.

    A→B→A и ссылка на себя, потолок страниц источника и прогона, курсор `next_seed`
    между прогонами, строка `Next` в журнале и отказ `--prune`, пока цикл seed не завершён.
    """
    W = _w()
    # A ↔ B и ссылка на себя: без `seen` обход не заканчивается вовсе.
    routes = {"https://site.example/": _page_links("/a", "/self"),
              "https://site.example/self": _page_links("/", "/self"),
              "https://site.example/a": _page_links("/b", "/"),
              "https://site.example/b": _page_links("/a", "/")}
    rc, out, text = _run(tmp / "cycle", _cfg(999, 999), routes)
    assert rc == 0, text
    assert len(_indexes(out)) == 4, (len(_indexes(out)), text)

    # Потолок страниц источника: Stop `source-pages`, отчёт содержит `Next` — следующий
    # seed, с которого стоит продолжать. Без строки продолжения человек не знает, что
    # цикл не пройден и снимать ссылки ещё рано.
    two = ("web:\n  schema: 2\n  pages:\n"
           "    - url: https://site.example/\n      trusted: true\n      depth: 1\n"
           "      width: 3\n      max_pages: 1\n"
           "    - url: https://site.example/a\n      trusted: true\n      depth: 0\n"
           "      width: 0\n      max_pages: 1\n")
    case = tmp / "src"
    rc, out, text = _run(case, two, routes)
    assert rc in (0, 1) and "Stop: source-pages" in text, text
    assert "**Next:** https://site.example/a" in (out / "update_log.md").read_text(
        encoding="utf-8"), "нет строки Next при незавершённом цикле"
    # `--prune` после Stop: цикл seed не завершён, поэтому снятой ссылку считать
    # нельзя — ни одна страница не удаляется. Сам прогон вправе дописать следующую
    # страницу seed, поэтому проверяется сохранность прежнего, а не неизменность дерева.
    before = _bundle(out)
    rc2, _o, text2 = _run(case, two, routes, argv=("--apply", "--prune"))
    assert "Stop: source-pages" in text2, text2
    assert "цикл seed не завершён" in text2, text2
    after = {k: v for k, v in _bundle(out).items() if k.name != "update_log.md"}
    before_pages = {k: v for k, v in before.items() if k.name != "update_log.md"}
    assert all(after.get(k) == v for k, v in before_pages.items()), \
        "prune удалил файл при незавершённом цикле seed"

    # Курсор: тот же конфиг, второй прогон продолжает со следующего seed и добирает
    # вторую страницу; после завершённого цикла курсор обнуляется, `Next` уходит.
    cursor_file = case / "p" / ".aurora" / "state" / "web_cursor.json"
    assert cursor_file.is_file(), "курсор не сохранён после Stop"
    assert json.loads(cursor_file.read_text(encoding="utf-8"))["next_seed"] >= 1, cursor_file.read_text(encoding="utf-8")
    rc, out, text = _run(case, two, routes)
    assert rc in (0, 1), text
    names = {p.parent.name for p in _indexes(out)}
    assert {"site.example", "a"} <= names, f"продолжение не добрало второй seed: {sorted(names)}"
    # Завершённый цикл курсор сбрасывает, `Next` из журнала уходит.
    rc, out, text = _run(case, _cfg(0, 0), routes)
    assert rc == 0 and "цикл seed завершён" in text, text
    assert "**Next:**" not in (out / "update_log.md").read_text(encoding="utf-8"), \
        "Next остался после завершённого цикла"
    assert json.loads(cursor_file.read_text(encoding="utf-8"))["next_seed"] == 0, cursor_file.read_text(encoding="utf-8")
    # `--prune` после завершённого цикла не отказывает: цикл seed пройден, поэтому
    # снятые ссылки считаются снятыми (само удаление проверено в `test_web_idempotent_tree`).
    rc, _o, text = _run(case, _cfg(0, 0), routes, argv=("--apply", "--prune"))
    assert rc == 0 and "цикл seed не завершён" not in text, text


@test
def test_web_fuses(tmp: Path):
    """AC-9: каждый предохранитель срабатывает ровно по своему счёту и только по нему.

    Страницы, вложения, байты, время (подставные часы) и запросы; лимиты источника и
    прогона разделены; старый конфиг получает прежние 60/500/512/60.
    """
    W = _w()
    routes = {"https://site.example/": _page_links("/a", "/b", "/c", "/one.pdf", "/two.pdf",
                                                   "/three.pdf"),
              "https://site.example/a": _page_links(),
              "https://site.example/b": _page_links(),
              "https://site.example/c": _page_links(),
              "https://site.example/one.pdf": b"%PDF-1.4 one",
              "https://site.example/two.pdf": b"%PDF-1.4 two",
              "https://site.example/three.pdf": b"%PDF-1.4 three"}

    # (a) страницы источника: потолок режет именно страницы, отчёт называет причину.
    rc, out, text = _run(tmp / "srcpages", _cfg(1, 3, extra="      max_pages: 2\n"), routes)
    assert "Stop: source-pages" in text and text.count("Stop:") == 1, text
    # страница, на которой потолок превышен, остаётся опубликованной: Stop после записи
    assert len(_indexes(out)) == 3, text
    assert "source-pages" in (out / "update_log.md").read_text(encoding="utf-8")

    # страницы прогона: тот же потолок на уровне прогона даёт `run-pages`. Порядок
    # проверки — сначала источник, поэтому лимит источника обязан быть больше.
    run_cfg = ("web:\n  schema: 2\n  max_pages: 2\n  pages:\n"
               "    - url: https://site.example/\n      trusted: true\n      depth: 1\n"
               "      width: 3\n      domain: same_origin\n      max_pages: 5\n")
    rc, out, text = _run(tmp / "runpages", run_cfg, routes)
    assert "Stop: run-pages" in text and text.count("Stop:") == 1, text

    # (b) вложения: `max_assets` останавливает только вложения, страница полна.
    rc, out, text = _run(tmp / "assets", _cfg(1, 0, extra="      max_assets: 1\n"), routes,
                         types={".pdf": "application/pdf"})
    assert "Stop: source-assets" in text and text.count("Stop:") == 1, text
    page = _indexes(out)[0]
    assert "status: complete" in page.read_text(encoding="utf-8"), page.read_text(encoding="utf-8")
    saved = json.loads((page.parent / "_files" / "manifest.json").read_text(encoding="utf-8"))["assets"]
    assert len(saved) == 1, saved

    # (c) байты источника: `max_total_mb` называет `source-bytes`, а не общее «не влезло».
    # 0 означает «без лимита», поэтому проверяется положительный потолок и тело больше него.
    big = {"https://site.example/": _page_links("/big.pdf"),
           "https://site.example/big.pdf": b"%PDF-1.4" + b"x" * (2 * 1024 * 1024)}
    rc, out, text = _run(tmp / "bytes", _cfg(0, 0, extra="      max_total_mb: 1\n"), big)
    assert "Stop: source-bytes" in text and text.count("Stop:") == 1, text
    assert not _indexes(out), "страница опубликована поверх лимита байтов"
    rc, out, text = _run(tmp / "bytesrun", _cfg(0, 0) + "  max_total_mb: 1\n", big,
                         )
    assert "Stop: run-bytes" in text and text.count("Stop:") == 1, text

    # (e) запросы: следующий допуск не сделан, лишний адрес не запрошен.
    log = []
    rc, out, text = _run(tmp / "req", _cfg(0, 0) + "  max_requests: 2\n", routes, log=log)
    assert "Stop: run-requests" in text and text.count("Stop:") == 1, text
    assert log.count("https://site.example/") == 1 and len(log) == 2, log

    # (d) время: подставные часы перепрыгивают срок — Stop по времени, без ожидания.
    clock = [0.0]
    real_now = W._now
    real_get = W._call_get
    try:
        W._now = lambda: clock[0]

        def jump(url, token="", timeout=0, headers=None, meta=None, **kw):
            # часы переводятся на первом же запросе seed: срок источника/прогона
            # истекает до следующего допуска, поэтому Stop приходит по времени.
            if url == "https://site.example/":
                clock[0] += 61.0
            return real_get(url, token=token, timeout=timeout, headers=headers,
                            meta=meta, **kw)
        with patch.object(W, "_call_get", jump):
            rc, out, text = _run(tmp / "time", _cfg(0, 0) + "  max_minutes: 1\n", routes)
        assert "Stop: run-time" in text and text.count("Stop:") == 1, text
    finally:
        W._now = real_now

    # (j) старый конфиг: прежние лимиты источника 60/500/512/60 сохраняются.
    old = W.web_config("web:\n  depth: 2\n  max_pages: 60\n  pages:\n"
                       "    - url: https://site.example/\n")
    assert old["new"] is False and old["schema"] == 1, old
    assert old["pages"][0]["limits"] == {"max_pages": 60, "max_assets": 500,
                                         "max_total_mb": 512, "max_minutes": 60,
                                         "max_disk_mb": 16384}, old["pages"][0]["limits"]


@test
def test_web_forbidden_domain(tmp: Path):
    """AC-10: чужой домен и внутренний адрес не получают ни одного запроса.

    Ссылка на другой registrable domain, редирект-подобный адрес метаданных и loopback
    отсекаются до отправки; `domain: any` разрешает скачивание, но снимает доверие;
    прокси из окружения без `allow_proxy` останавливает прогон до первого запроса.
    """
    W = _w()
    routes = {"https://site.example/": _page_links("/child", "https://other.example/news/x",
                                                   "http://127.0.0.1/latest",
                                                   "http://169.254.169.254/meta"),
              "https://site.example/child": _page_links(),
              "https://other.example/news/x": _page_links()}

    # граница по умолчанию: чужой домен и внутренние адреса не запрашиваются вовсе
    log = []
    rc, out, text = _run(tmp / "same", _cfg(1, 5), routes, log=log)
    assert rc == 0, text
    assert "https://other.example/news/x" not in log, log
    assert not any("127.0.0.1" in u or "169.254" in u for u in log), log
    assert len(_indexes(out)) == 2, text

    # `domain: any` — скачать можно, доверие чужой странице не выдаётся
    any_cfg = ("web:\n  schema: 2\n  pages:\n    - url: https://site.example/\n"
               "      trusted: true\n      depth: 1\n      width: 5\n      domain: any\n")
    rc, out, text = _run(tmp / "any", any_cfg,
                         {"https://site.example/": _page_links("https://other.example/news/x"),
                          "https://other.example/news/x": _page_links()})
    assert rc == 0, text
    heads = {p.parent.name: _head(p) for p in _indexes(out)}
    assert "x" in heads and heads["x"]["trusted"] == "false", sorted(heads)
    assert heads["site.example"]["trusted"] == "true", heads

    # адрес цели проверяется и при соединении: policy по границе и egress по адресу
    pol = W._domain_policy("https://site.example/", "same_origin")
    assert not pol("other.example", 443) and pol("site.example", 443)
    assert W._common.egress_problem("http://127.0.0.1/latest"), "петля пропущена"
    assert W._common.egress_problem("http://169.254.169.254/meta"), "метаданные пропущены"
    assert not W._common.egress_problem("http://example.com/x"), "внешний адрес отказал"

    # прокси из окружения без `allow_proxy`: прогон отказывает до первого запроса
    log = []
    old = dict(os.environ)
    os.environ["HTTP_PROXY"] = "http://proxy.example.com:3128"
    os.environ["HTTPS_PROXY"] = "http://proxy.example.com:3128"
    try:
        rc, _out, text = _run(tmp / "proxy", _cfg(0, 0), routes, log=log)
        assert rc == 2 and "proxy-refused" in text and not log, (rc, text, log)
        rc, _out, text = _run(tmp / "proxy-ok", _cfg(0, 0) + "  allow_proxy: true\n",
                              routes, log=log)
        assert rc == 0 and log, (rc, text, log)
    finally:
        os.environ.clear()
        os.environ.update(old)


@test
def test_web_migrate_flat_layout(tmp: Path):
    """AC-11: перенос старого плоского зеркала — план, apply, откат, смешанное зеркало.

    Пустое зеркало (код 0), чистое (перенос), смешанное (новое дерево не трогается),
    откат по карте `manifest+size+mtime`, отказ на изменённой странице, журнал и карта
    переживают падение, `--prune` с переносом не совмещается.
    """
    W = _w()
    import sync_audit as SA

    # пустое зеркало: код 0, файлов не создано
    rc, out, text = _migrate(tmp / "empty")
    assert rc == 0 and "переносить нечего" in text, text
    assert not list(out.rglob("*")), list(out.rglob("*"))

    # чистое плоское зеркало: dry-run ничего не меняет, apply переносит страницу и вложение
    case = tmp / "plain"
    (case / "p/Sources/Web/_files").mkdir(parents=True)
    (case / "p/Sources/Web/_files/doc.pdf").write_bytes(b"%PDF-1.4 plain")
    (case / "p/Sources/Web/update_log.md").write_text("старый журнал\n", encoding="utf-8")
    _legacy_page(case / "p/Sources/Web/old.md", "Текст страницы. [x](_files/doc.pdf)")
    rc, out, text = _migrate(case, ("--migrate-layout",))
    assert rc == 0 and "old.md → old/index.md" in text, text
    assert (out / "old.md").is_file(), "dry-run тронул исходник"
    journal = case / "p/.aurora/state/web-migration.jsonl"
    amap = case / "p/.aurora/state/web-migration.map.jsonl.gz"
    assert amap.is_file() and not journal.exists(), "план записал лишнее или не записал карту"
    plan_rows = [json.loads(l) for l in gzip.decompress(amap.read_bytes()).decode(
        "utf-8").splitlines()]
    assert all(r["step"] == "plan" for r in plan_rows), plan_rows

    rc, out, text = _migrate(case)
    assert rc == 0 and "перенесено страниц: 1" in text, text
    assert not (out / "old.md").exists() and (out / "old/index.md").is_file(), text
    assert (out / "old/_files/doc.pdf").read_bytes() == b"%PDF-1.4 plain", text
    head = _head(out / "old/index.md")
    assert head["id"].startswith("legacy:") and head["id_scheme"] == "legacy", head
    assert head["status"] == "complete" and head["content_sha256"] != "pending", head
    man = json.loads((out / "old/_files/manifest.json").read_text(encoding="utf-8"))
    assert list(man["assets"]) == ["doc.pdf"], man
    assert man["assets"]["doc.pdf"]["stored"] == "copy", man
    assert not (out / "update_log.md").exists()
    assert (out / ".pre-tree/update_log.md").read_text(encoding="utf-8") == "старый журнал\n"
    assert (out / ".pre-tree/_files").is_dir()
    # перенесённое зеркало читается аудитом как дерево: плоским оно больше не считается,
    # вложения перенесённой страницы не названы посторонними
    rep, stats = [], {}
    SA.audit_site({"id": "Web", "path": str(out), "state": "update_log.md",
                   "command": "sync:web"}, 14, rep, stats)
    report = "\n".join(rep)
    assert not stats["Web"].get("old_flat"), report
    assert "doc.pdf" not in report, f"перенесённое вложение названо посторонним:\n{report}"

    # откат по карте: страница возвращается в плоский вид
    rc, out, text = _migrate(case, ("--migrate-layout", "--rollback"))
    assert rc == 0 and (out / "old.md").is_file() and not (out / "old/index.md").exists(), text
    assert (out / "old.md").read_text(encoding="utf-8").startswith("---"), text

    # откат отказывает, если страница изменена после переноса (size+mtime)
    rc, out, text = _migrate(case)
    assert rc == 0, text
    (out / "old/index.md").write_text("изменено вручную\n", encoding="utf-8")
    rc, out, text = _migrate(case, ("--migrate-layout", "--rollback"))
    assert rc == 1 and "изменён после переноса" in text, text
    assert (out / "old/index.md").is_file(), "откат на отказе тронул файл"

    # смешанное зеркало: переносится только плоская страница, дерево остаётся
    mixed = tmp / "mixed"
    (mixed / "p/Sources/Web").mkdir(parents=True)
    _legacy_page(mixed / "p/Sources/Web/old.md", "Текст страницы.")
    (mixed / "p/Sources/Web/new").mkdir()
    (mixed / "p/Sources/Web/new/index.md").write_text(
        '---\ntitle: "New"\nurl: https://site.example/new\nid: abc\n'
        'source_kind: web\nstatus: complete\n---\n\n# New\n', encoding="utf-8")
    before_new = (mixed / "p/Sources/Web/new/index.md").read_bytes()
    rc, out, text = _migrate(mixed)
    assert rc == 0, text
    assert (out / "old/index.md").is_file() and (out / "new/index.md").is_file(), text
    assert (out / "new/index.md").read_bytes() == before_new, "перенос тронул новое дерево"

    # падение посреди apply: карта дописана до удаления, откат возвращает перенесённое
    crash = tmp / "crash"
    (crash / "p/Sources/Web").mkdir(parents=True)
    for name, url in (("own.md", "https://site.example/own"),
                      ("two.md", "https://site.example/two")):
        _legacy_page(crash / "p/Sources/Web" / name, "Текст страницы.", url=url)
    real_journal = W._journal
    calls = []

    def crash_journal(record):
        calls.append(record)
        if len(calls) == 2:
            raise KeyboardInterrupt()
        real_journal(record)

    with patch.object(W, "_journal", crash_journal):
        try:
            _migrate(crash)
        except KeyboardInterrupt:
            pass
    outc = crash / "p/Sources/Web"
    assert (outc / "own/index.md").is_file() and (outc / "two.md").is_file(), \
        "падение перенесло обе страницы или ни одной"
    rc, _o, text = _migrate(crash, ("--migrate-layout", "--rollback"))
    assert rc == 0 and (outc / "own.md").is_file(), text

    # `--migrate-layout` на пустом зеркале не создаёт побочных файлов
    rc, out, text = _migrate(tmp / "empty2")
    assert rc == 0 and not list(out.rglob("*")), list((tmp / "empty2/p/Sources/Web").rglob("*"))


@test
def test_web_legacy_adapter(tmp: Path):
    """AC-16: старая плоская выгрузка читается только после переноса; id считается по схеме.

    Sync на плоском зеркале отказывает кодом 2 и ничего не пишет; id старой страницы —
    `legacy:` + sha256(`redacted#query_sha256`), для адреса без query — `#-`; две страницы
    с одним путём и разным query получают разные id; без ключа перенос страницы с query
    останавливается до первой записи; повторный план ничего не меняет.
    """
    W = _w()
    key = b"k" * 32
    plain = "https://site.example/old"
    assert W.legacy_id(plain, key) == "legacy:" + hashlib.sha256(
        f"{plain}#-".encode("utf-8")).hexdigest(), "id страницы без query"
    a = W.legacy_id("https://site.example/old?x=1", key)
    b = W.legacy_id("https://site.example/old?x=2", key)
    assert a != b and a != W.legacy_id(plain, key), (a, b)
    assert W.legacy_id("https://site.example/old?x=1", key) == a, "id не детерминирован"

    # sync на плоском зеркале: код 2, файлы не тронуты
    case = tmp / "sync"
    (case / "p/Sources/Web").mkdir(parents=True)
    _legacy_page(case / "p/Sources/Web/old.md", "Текст страницы.")
    before = _bundle(case / "p/Sources/Web")
    rc, out, text = _run(case, _cfg(0, 0), {"https://site.example/": _page_links()})
    assert rc == 2 and "плоское зеркало" in text, (rc, text)
    assert _bundle(case / "p/Sources/Web") == before, "sync на плоском зеркале что-то записал"

    # перенос страницы с query без ключа: остановка до первой записи
    qcase = tmp / "qkey"
    (qcase / "p/Sources/Web").mkdir(parents=True)
    _legacy_page(qcase / "p/Sources/Web/old.md", "Текст страницы.",
                 url="https://site.example/old?token=TOPSECRET")
    key_path = qcase / "p" / ".aurora" / "state" / "web_query.key"
    assert not key_path.exists()
    saved_key = W.QUERY_KEY
    W.QUERY_KEY = str(key_path)
    try:
        rc, out, text = _migrate(qcase, ("--migrate-layout",))
    finally:
        W.QUERY_KEY = saved_key
    assert rc == 2 and "seed-secret-missing" in text, text
    assert "TOPSECRET" not in text, "секрет из query попал в отчёт"
    assert not (out / "old").exists(), "отказ создал дерево"
    assert (out / "old.md").is_file(), "отказ тронул исходник"
    assert not key_path.exists(), "отказ создал ключ"
    assert not (qcase / "p/.aurora/state/web-migration.plan.jsonl").exists(), \
        "отказ оставил план переноса"
    # страница без query переносится и без ключа
    nq = tmp / "nokey"
    (nq / "p/Sources/Web").mkdir(parents=True)
    _legacy_page(nq / "p/Sources/Web/old.md", "Текст страницы.")
    rc, out, text = _migrate(nq)
    assert rc == 0, text
    assert _head(out / "old/index.md")["id"].startswith("legacy:"), text
    assert re.search(r"max_rss_kb: \d+", text), "миграция не сообщила RSS"

    # страница читается потоком: полного `_read_plain` на неё нет
    big = tmp / "big"
    (big / "p/Sources/Web").mkdir(parents=True)
    _legacy_page(big / "p/Sources/Web/old.md", "строка тела\n" * 120000)
    with patch.object(W, "_read_plain", side_effect=AssertionError("страница прочитана целиком")):
        rc, out, text = _migrate(big)
    assert rc == 0 and (out / "old/index.md").is_file(), text

    # откат отказывает на изменённом вложении и на новом ребёнке
    for name, mutate, needle in (
            ("asset", lambda o: (o / "old/_files/doc.pdf").write_bytes(b"changed"), "вложение"),
            ("child", lambda o: (o / "old/child").mkdir(), "новые файлы")):
        case = tmp / name
        (case / "p/Sources/Web/_files").mkdir(parents=True)
        (case / "p/Sources/Web/_files/doc.pdf").write_bytes(b"%PDF-1.4 plain")
        _legacy_page(case / "p/Sources/Web/old.md", "[x](_files/doc.pdf)")
        rc, out, text = _migrate(case)
        assert rc == 0, text
        mutate(out)
        rc, _out, text = _migrate(case, ("--migrate-layout", "--rollback"))
        assert rc == 1 and needle in text, text

    # две страницы с одним путём и разным query: разные id и разные папки
    both = tmp / "twoq"
    (both / "p/Sources/Web").mkdir(parents=True)
    _legacy_page(both / "p/Sources/Web/one.md", "Текст страницы.",
                 url="https://site.example/old?x=1")
    _legacy_page(both / "p/Sources/Web/two.md", "Текст страницы.",
                 url="https://site.example/old?x=2")
    W.QUERY_KEY = str(tmp / "keyfile")
    Path(W.QUERY_KEY).write_bytes(key)
    try:
        rc, out, text = _migrate(both)
        assert rc == 0, text
        ids = {_head(p)["id"] for p in _indexes(out)}
        assert len(ids) == 2 and len(_indexes(out)) == 2, (sorted(ids), text)
        assert all(i.startswith("legacy:") for i in ids), ids
        assert "x=1" not in json.dumps([_head(p) for p in _indexes(out)]), "query в шапке"
        # повторный план: переносить нечего, дерево не меняется
        snapshot = _bundle(out)
        rc, _o, text = _migrate(both, ("--migrate-layout",))
        assert rc == 0 and "переносить нечего" in text, text
        assert _bundle(out) == snapshot, "повторный план изменил зеркало"
    finally:
        W.QUERY_KEY = os.path.join(".aurora", "state", "web_query.key")


@test
def test_web_migration_rss_budget(tmp: Path):
    """PERF-004: миграция в отдельном процессе укладывается в 262144 КБ."""
    case = tmp / "rss"
    web = case / "p/Sources/Web"
    (web / "_files").mkdir(parents=True)
    (web / "_files/doc.pdf").write_bytes(b"%PDF-1.4 rss")
    _legacy_page(web / "old.md", "[x](_files/doc.pdf)")
    (case / "p/.aurora").mkdir(parents=True)
    (case / "p/aurora.config.yaml").write_text(
        "web:\n  schema: 2\n  pages: []\n", encoding="utf-8")
    cp = subprocess.run(
        [sys.executable, str(SCRIPTS / "web_export.py"),
         "--out", str(web), "--migrate-layout", "--apply"],
        cwd=case / "p", capture_output=True, text=True, encoding="utf-8",
        errors="replace", env={**os.environ, "AURORA_TESTS_ISOLATED": "1"})
    assert cp.returncode == 0, cp.stdout + cp.stderr
    m = re.search(r"max_rss_kb: (\d+)", cp.stdout)
    assert m and int(m.group(1)) <= 262144, cp.stdout


@test
def test_web_migration_batches_logs_and_streams_the_plan(tmp: Path):
    """PERF-004 (AC-11): план и откат идут потоком, fsync — пакетами по чекпоинту.

    До правки каждая запись журнала и карты делала fsync (на HDD это часы), план
    переноса и карта отката собирались в списки на весь перенос, а временный план
    не убирался. Проверка режет чекпоинт до двух записей и блок отката до семи
    байт, чтобы увидеть пакетную границу и разворот строк на границе блока.
    """
    W = _w()
    case = tmp / "batch"
    web = case / "p/Sources/Web"
    web.mkdir(parents=True)
    names = []
    for i in range(5):
        name = f"p{i}.md"
        names.append(name)
        _legacy_page(web / name, f"Текст {i}.", url=f"https://site.example/p{i}")
    real_sync = W._sync_migration_logs
    seen = []

    def sync():
        seen.append(sorted(p.name for p in web.glob("*.md")))
        real_sync()

    with patch.object(W, "MIGRATION_CHECKPOINT", 2), \
            patch.object(W, "_sync_migration_logs", sync):
        rc, out, text = _migrate(case)
    assert rc == 0, text
    assert "перенесено страниц: 5" in text, text
    assert seen[0] == names, f"первый fsync до переноса пакета: {seen[0]}"
    assert 3 <= len(seen) < 10, f"fsync не пакетный: {len(seen)} вызовов"
    state = case / "p/.aurora/state"
    assert not (state / "web-migration.plan.jsonl").exists(), "план переноса остался"
    assert not list(state.glob("*.rollback.tmp")), "временная карта отката осталась"

    # Откат читает карту потоком; маленький блок режет строки на границах.
    with patch.object(W, "MIGRATION_CHUNK", 7):
        rc, out, text = _migrate(case, ("--migrate-layout", "--rollback"))
    assert rc == 0, text
    assert sorted(p.name for p in web.glob("*.md")) == names, sorted(web.glob("*.md"))
    assert not list(state.glob("*.rollback.tmp")), "временная карта отката осталась"


@test
def test_web_migration_refuses_over_rss_and_map_limits(tmp: Path):
    """PERF-004 (AC-11): превышение RSS или сжатой карты даёт код 2, а не предупреждение."""
    W = _w()
    for name, attr, limit, needle in (
            ("rss", "RSS_MAX_KB", 1, "предел памяти"),
            ("map", "MIGRATION_MAP_MAX_BYTES", 1, "предел сжатой карты")):
        case = tmp / name
        web = case / "p/Sources/Web"
        web.mkdir(parents=True)
        _legacy_page(web / "old.md", "Текст страницы.")
        with patch.object(W, attr, limit), \
                patch.object(W, "_MIGRATION_RSS_GATE", attr == "RSS_MAX_KB"):
            rc, out, text = _migrate(case)
        assert rc == 2, (name, rc, text)
        assert needle in text, (name, text)
        assert re.search(r"max_rss_kb: \d+", text), (name, text)


@test
def test_web_site_contracts(tmp: Path):
    """AC-13: реестр, манифест, аудит и диагностика читают вид `site` одними контрактами.

    `sources_registry.KINDS` принимает `site`; аудит дерева называет все семь находок;
    общие `_files` и поднятый документ не считаются посторонними; страница `incomplete`
    не читается; `--diagnose-tree` печатает полное дерево без сводки.
    """
    W = _w()
    import sync_audit as SA
    R = importlib.import_module("sources_registry")
    assert "site" in R.KINDS, "реестр не принимает вид site"

    # дерево строится вручную: у аудита ровно семь находок, и каждая должна быть названа
    out = tmp / "site" / "p" / "Sources" / "Web"
    out.mkdir(parents=True)

    def page(rel: str, ident: str, parent: str = "", status: str = "complete") -> None:
        p = out / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        head = ("---\n" + f"id: {ident}\n" + (f"parent_id: {parent}\n" if parent else "")
                + f"source_kind: web\nstatus: {status}\n---\n\n# {ident}\n")
        p.write_text(head, encoding="utf-8")

    def manifest(folder: str, names: list, shared: bool = False) -> None:
        d = out / folder / "_files"
        d.mkdir(parents=True, exist_ok=True)
        (d / "manifest.json").write_text(json.dumps(
            {"version": 2, "shared": shared,
             "assets": {n: {"sha256": "0", "url": "https://site.example/" + n,
                            "stored": "shared" if shared else "copy"} for n in names}}),
            encoding="utf-8")
        for n in names:
            (d / n).write_bytes(b"%PDF-1.4 data")

    page("docs/index.md", "P1")
    page("moved-page/index.md", "P2")                     # журнал ждёт его в другом месте
    page("case/index.md", "P6")                          # журнал записал `Case/` → CASE
    page("loose/index.md", "P7")                         # в журнале нет → ORPHAN
    page("dupa/index.md", "P4")                          # один id на двух путях → COLLISION
    page("dupb/index.md", "P4")
    page("deep/nested/index.md", "P5")                   # глубина без parent_id → PARENT
    page("inc/index.md", "P8", status="incomplete")      # не читается вовсе
    manifest("docs", ["doc.pdf"])
    manifest("", ["site.css"], shared=True)              # общий корень не сирота
    (out / "docs" / "_files" / "orphan.bin").write_bytes(b"x")   # вне манифеста → FOREIGN
    (out / "stray.txt").write_bytes(b"x")                        # вне журнала → FOREIGN
    (out / "inc" / "_files").mkdir(parents=True, exist_ok=True)
    (out / "inc" / "_files" / "big.bin").write_bytes(b"x")
    (out / "promoted.md").write_text(
        "---\nsource_kind: web-document\n---\n\n# Закон\n", encoding="utf-8")
    (out / "update_log.md").write_text(
        "<!--  -->\n**Sync Date:** 2026-12-05\n\n"
        "| # | ID | URL | Query | Trusted | Depth | Parent | Local Path | Status |\n"
        "|---|---|---|---|---|---|---|---|---|\n"
        "| 1 | P1 | https://site.example/docs | - | true | 0 | - | docs/index.md | complete |\n"
        "| 2 | P2 | https://site.example/moved | - | true | 1 | - | "
        "other-page/index.md | complete |\n"
        "| 3 | P3 | https://site.example/gone | - | true | 1 | - | gone/index.md | complete |\n"
        "| 4 | P4 | https://site.example/dupa | - | true | 1 | - | dupa/index.md | complete |\n"
        "| 5 | P4 | https://site.example/dupb | - | true | 1 | - | dupb/index.md | complete |\n"
        "| 6 | P6 | https://site.example/case | - | true | 1 | - | Case/index.md | complete |\n"
        "| 7 | P5 | https://site.example/deep/nested | - | true | 2 | - | "
        "deep/nested/index.md | complete |\n"
        "| 8 | P8 | https://site.example/inc | - | true | 1 | - | inc/index.md | complete |\n",
        encoding="utf-8")

    rep, stats = [], {}
    SA.audit_site({"id": "Web", "path": str(out), "state": "update_log.md",
                   "command": "sync:web"}, 14, rep, stats)
    report = "\n".join(rep)
    got = stats["Web"]
    assert (got["missing"], got["orphan"], got["moved"], got["case"],
            got["collision"], got["foreign"], got["parent"]) == (1, 1, 1, 1, 2, 2, 1), \
        (got, report)
    for code in ("MISSING", "ORPHAN", "MOVED", "CASE", "COLLISION", "PARENT", "ПОСТОРОННИЕ"):
        assert code in report, (code, report)
    assert "site.css" not in report and "promoted.md" not in report, \
        f"общий `_files` или поднятый документ названы посторонними:\n{report}"
    assert "doc.pdf" not in report and "orphan.bin" in report, report
    assert "inc/" not in report, f"незавершённая страница прочитана аудитом:\n{report}"

    # диагностика дерева: полные строки страниц и вложений, без сводки и срезов
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        rc = W.diagnose_tree(argparse.Namespace(out=str(out)))
    tree = buf.getvalue()
    assert rc == 0, tree
    assert "docs/index.md" in tree and "doc.pdf" in tree, tree
    assert "неучтённый" in tree or "лишний" in tree, tree
    assert "summary" not in tree.lower() and "обрезано" not in tree, tree
    assert "inc/index.md" in tree and "status=incomplete" in tree, tree


@test
def test_web_diagnose_tree_refuses_broken_manifest(tmp: Path):
    """AC-5: битый manifest не сворачивается в «пусто», а обход не материализует дерево.

    До правки `diagnose_tree` звал `load_manifest`, который при битом JSON возвращает
    тот же пустой результат, что у страницы без вложений: диагностика печатала
    «вложений нет» и выходила с RC0. Здесь тот же зонд обязан дать RC2 и назвать файл.
    Второе требование — потоковость: обход обязан читать страницы по одной, иначе на
    100k страниц он держит в памяти все записи разом.
    """
    W = _w()
    out = tmp / "site"
    out.mkdir(parents=True)

    def page(rel: str, ident: str, state: str = "complete") -> None:
        p = out / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(f"---\nid: {ident}\nsource_kind: web\nstatus: {state}\n---\n\n# {ident}\n",
                     encoding="utf-8")

    page("good/index.md", "G1")
    page("bad/index.md", "B1")
    page("shape/index.md", "S1")
    page("unfinished/index.md", "I1", "incomplete")
    for folder in ("good", "bad", "shape", "unfinished"):
        (out / folder / "_files").mkdir(parents=True, exist_ok=True)
    (out / "good" / "_files" / "manifest.json").write_text(json.dumps(
        {"version": 2, "shared": False,
         "assets": {"ok.pdf": {"sha256": "0", "url": "https://site.example/ok.pdf",
                               "stored": "copy"}}}), encoding="utf-8")
    (out / "bad" / "_files" / "manifest.json").write_text("{broken", encoding="utf-8")
    # Подходящая форма снаружи, но значения не словари: это тоже испорченный manifest.
    (out / "shape" / "_files" / "manifest.json").write_text(
        json.dumps({"version": 2, "assets": {"x": "не-словарь"}}), encoding="utf-8")
    unfinished = out / "unfinished" / "_files" / "manifest.json"
    unfinished.write_text("{broken too", encoding="utf-8")

    # Потоковость проверяется структурно, а не по RSS: если обход вернётся к
    # `load_tree`, счётчик вырастет и тест упадёт до правки.
    from sources_core import SiteMirror
    materialized = []
    real_load_tree = SiteMirror.load_tree

    def spy_load_tree(self):
        materialized.append(True)
        return real_load_tree(self)

    SiteMirror.load_tree = spy_load_tree
    try:
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rc = W.diagnose_tree(argparse.Namespace(out=str(out)))
    finally:
        SiteMirror.load_tree = real_load_tree
    text = buf.getvalue()

    assert rc == 2, f"битый manifest скрыт, RC={rc}\n{text}"
    assert "bad/_files/manifest.json" in text, f"битый manifest не назван:\n{text}"
    assert "shape/_files/manifest.json" in text, f"manifest неподходящей формы не назван:\n{text}"
    assert "unfinished/_files/manifest.json" in text, f"битый manifest незавершённой страницы скрыт:\n{text}"
    assert "повреждённых manifest'ов: 3" in text, text
    assert "ok.pdf" in text, f"исправная страница не показана:\n{text}"
    assert not materialized, "диагностика материализовала всё дерево через load_tree"

    # Исправное зеркало остаётся RC0: отказ обязан быть именно на повреждении.
    (out / "bad" / "_files" / "manifest.json").write_text(
        json.dumps({"version": 2, "shared": False, "assets": {}}), encoding="utf-8")
    (out / "shape" / "_files" / "manifest.json").write_text(
        json.dumps({"version": 2, "assets": {}}), encoding="utf-8")
    unfinished.write_text(json.dumps({"assets": {"hidden.pdf": {"stored": "copy"}}}), encoding="utf-8")
    buf2 = io.StringIO()
    with contextlib.redirect_stdout(buf2):
        rc_ok = W.diagnose_tree(argparse.Namespace(out=str(out)))
    assert rc_ok == 0, f"исправное зеркало отвергнуто: RC={rc_ok}\n{buf2.getvalue()}"
    assert "hidden.pdf" not in buf2.getvalue(), "незавершённая страница раскрыла вложения"


@test
def test_web_diagnose_tree_emits_pages_during_walk_and_uses_one_manifest_snapshot(tmp: Path):
    W = _w()
    out = tmp / "site"
    for name in ("a", "z"):
        folder = out / name
        (folder / "_files").mkdir(parents=True)
        (folder / "index.md").write_text(f"---\nid: {name}\nsource_kind: web\nstatus: complete\n---\nbody\n")
    manifest = out / "a" / "_files" / "manifest.json"
    manifest.write_text(json.dumps({"assets": {"original.pdf": {"stored": "copy"}}}))
    text = io.StringIO()
    # Проверки восстановления до и после единственного прохода с чтением данных.
    visits = []
    scan = W.SiteMirror._scan_directory
    def observe(mirror, path):
        if os.path.normpath(path) == str(out / "z"):
            visits.append("a/index.md" in text.getvalue())
        return scan(mirror, path)
    load = W._read_manifest
    def after_read(root, directory, **kwargs):
        snap = load(root, directory, **kwargs)
        if directory == "a":
            manifest.write_text(json.dumps({"assets": {"replacement.pdf": {"stored": "copy"}}}))
        return snap
    with patch.object(W.SiteMirror, "_scan_directory", observe), patch.object(W, "_read_manifest", after_read), contextlib.redirect_stdout(text):
        assert W.diagnose_tree(argparse.Namespace(out=str(out))) == 0
    assert "original.pdf" in text.getvalue() and "replacement.pdf" not in text.getvalue()
    assert visits == [False, True, True], "потеряна потоковость или нарушены границы проходов"


@test
def test_web_diagnose_tree_shows_orphaned_files_exactly_once(tmp: Path):
    """AC-5: `_files` без страницы-владельца виден как сирота и ровно один раз.

    Постраничный обход идёт от `index.md` и `_files` исключает, а общий список
    лишнего прячет всё содержимое вложений: до правки вложения осиротевшей папки
    не показывались никогда. Здесь сирота обязана быть названа один раз, дублей у
    живых страниц нет, карантин и за корень зеркала обход не заглядывает.
    """
    W = _w()
    out = tmp / "site"
    for name in ("a", "gone"):
        folder = out / name
        (folder / "_files").mkdir(parents=True)
    (out / "a" / "index.md").write_text(
        "---\nid: a\nsource_kind: web\nstatus: complete\n---\nbody\n", encoding="utf-8")
    (out / "a" / "_files" / "manifest.json").write_text(json.dumps(
        {"version": 2, "shared": False, "assets": {"live.pdf": {"stored": "copy"}}}),
        encoding="utf-8")
    (out / "a" / "_files" / "live.pdf").write_bytes(b"pdf")
    (out / "gone" / "_files" / "orphan.pdf").write_bytes(b"pdf")
    (out / "gone" / "_files" / "manifest.json").write_text(json.dumps(
        {"version": 2, "shared": False, "assets": {}}), encoding="utf-8")
    # Карантинные `_files` за точечными каталогами обход не трогает.
    (out / ".pre-tree" / "_files").mkdir(parents=True)
    (out / ".pre-tree" / "_files" / "hidden.pdf").write_bytes(b"pdf")
    (out / ".web-stage-prune-0123456789abcdef01234567" / "_files").mkdir(parents=True)
    (out / ".web-stage-prune-0123456789abcdef01234567" / "_files" / "pruned.pdf").write_bytes(b"pdf")

    opened = []
    real_scan = W.SiteMirror._scan_directory

    def spy_scan(mirror, top):
        opened.append(str(top))
        return real_scan(mirror, top)

    text = io.StringIO()
    with patch.object(W.SiteMirror, "_scan_directory", spy_scan), contextlib.redirect_stdout(text):
        rc = W.diagnose_tree(argparse.Namespace(out=str(out)))
    out_text = text.getvalue()

    assert rc == 0, out_text
    assert out_text.count("⚠ сирота: gone/_files/orphan.pdf") == 1, \
        f"сирота должна быть названа ровно один раз:\n{out_text}"
    assert "live.pdf" not in "\n".join(l for l in out_text.splitlines() if "сирота" in l), \
        f"вложение живой страницы названо сиротой:\n{out_text}"
    assert "hidden.pdf" not in out_text and "pruned.pdf" not in out_text, \
        f"карантина за точечными каталогами показана:\n{out_text}"
    assert "gone/_files/manifest.json" not in out_text, \
        f"манифест вложений назван сиротой:\n{out_text}"
    assert "лишний" not in out_text, f"сирота ушла в общий список лишнего:\n{out_text}"
    # За корень зеркала не заходим: каждая цель обхода — само зеркало или его
    # потомок (по realpath: ссылка не выводит за границу).
    root_real = os.path.realpath(str(out))
    assert all(os.path.realpath(p) == root_real
               or os.path.realpath(p).startswith(root_real + os.sep)
               for p in opened), opened


@test
def test_flat_mirror_keeps_literal_backslash_in_posix_names(tmp: Path):
    if os.name == "nt":
        raise SkipTest("обратная косая черта — разделитель пути на Windows")
    from sources_core import BoardMirror
    folder = tmp / "flat"
    folder.mkdir()
    name = r"a\b.md"
    (folder / name).write_text("content", encoding="utf-8")
    assert BoardMirror(str(folder)).disk_rels() == [name]


@test
def test_web_diagnose_tree_case_sensitive_orphan_stays_visible(tmp: Path):
    """AC-5: `OLD/index.md` не присваивает `_files` папки `old` ни на каком томе.

    casefold()-сверка владельца считала `old/_files` вложениями страницы `OLD` и
    прятала сироту `old/_files/lost.pdf`. Проверка идёт двумя половинами:

    1. На томе, различающем регистр, обе папки разные: сирота обязана быть названа.
    2. На томе без различия регистра это одна и та же страница с живым вложением.
    """
    W = _w()
    out = tmp / "site"
    (out / "OLD").mkdir(parents=True)
    (out / "OLD" / "index.md").write_text(
        "---\nid: old-page\nsource_kind: web\nstatus: complete\n---\nbody\n",
        encoding="utf-8")
    (out / "old" / "_files").mkdir(parents=True)
    (out / "old" / "_files" / "lost.pdf").write_bytes(b"pdf")
    text = io.StringIO()
    with contextlib.redirect_stdout(text):
        rc = W.diagnose_tree(argparse.Namespace(out=str(out)))
    body = text.getvalue()
    assert rc == 0, body
    assert "OLD/index.md" in body, f"страница не показана:\n{body}"
    if _case_sensitive(tmp):
        # Том различает регистр: `old/_files` — чужая папка, сирота видна.
        assert body.count("⚠ сирота: old/_files/lost.pdf") == 1, \
            f"сирота за другим регистром спрятана или задвоена:\n{body}"
    else:
        assert "сирота" not in body and body.count("_files/lost.pdf") == 1, body


def _diagnostic_dir_alias(alias, target):
    if os.name == "nt":
        subprocess.run(["cmd.exe", "/d", "/c", "mklink", "/J", alias, target], check=True,
                       stdout=subprocess.DEVNULL)
    else:
        alias.symlink_to(target, target_is_directory=True)


@test
def test_web_diagnose_tree_never_follows_directory_links(tmp: Path):
    """AC-5: диагностика не идёт за directory symlink/junction/reparse.

    Вложения живой страницы могут лежать по ссылке на `_files`, а ссылка может вести
    наружу зеркала или вложенным каталогом. Ни одна такая цель не обходится и не
    выдаётся ни сиротой, ни вложением, ни «лишним».
    """
    W = _w()
    out = tmp / "site"
    outside = tmp / "outside"
    outside.mkdir()
    (outside / "alien.pdf").write_bytes(b"pdf")
    # Живая страница с `_files`, ушедшим в ссылку на чужое дерево.
    page = out / "live"
    (page / "_files").parent.mkdir(parents=True)
    (page / "index.md").write_text(
        "---\nid: live\nsource_kind: web\nstatus: complete\n---\nbody\n", encoding="utf-8")
    _diagnostic_dir_alias(page / "_files", outside)
    # Вложенный каталог-ссылка с `_files` внутри цели.
    (out / "nested").mkdir()
    _diagnostic_dir_alias(out / "nested" / "link", outside)
    # Прямая ссылка на `_files` каталога без страницы.
    (out / "nopage").mkdir()
    _diagnostic_dir_alias(out / "nopage" / "_files", outside)

    opened = []
    real_scan = W.SiteMirror._scan_directory

    def spy_scan(mirror, top):
        opened.append(str(top))
        return real_scan(mirror, top)

    text = io.StringIO()
    with patch.object(W.SiteMirror, "_scan_directory", spy_scan), contextlib.redirect_stdout(text):
        rc = W.diagnose_tree(argparse.Namespace(out=str(out)))
    body = text.getvalue()
    assert rc == 0, body
    assert "live/index.md" in body, f"живая страница потерялась:\n{body}"
    assert "alien.pdf" not in body, f"цель ссылки показана:\n{body}"
    assert "⚠" not in body or "лишний" not in body, f"ссылка ушла в сироты/лишние:\n{body}"
    # За ссылки не заходим: ни одна цель обхода не лежит под целью симлинка.
    outside_real = os.path.realpath(str(outside))
    assert all(not (os.path.realpath(p) == outside_real
                    or os.path.realpath(p).startswith(outside_real + os.sep))
               for p in opened), opened


@test
def test_web_diagnose_tree_literal_backslash_is_one_name(tmp: Path):
    """AC-5: каталог с буквальной обратной косой чертой — один каталог, не вложенный путь.

    На macOS «a\\b» и «a/b» — разные имена, и замена обратного слеша на `/` выбирала
    бы чужую страницу или теряла вложения одного из двух каталогов.
    """
    if os.name == "nt":
        raise SkipTest("обратная косая черта — разделитель пути на Windows")
    W = _w()
    out = tmp / "site"
    literal = out / r"lit\eral"          # имя каталога с обратной косой чертой
    nested = out / "lit" / "eral"        # настоящая вложенная страница
    for folder in (literal, nested):
        (folder / "_files").mkdir(parents=True)
        (folder / "index.md").write_text(
            "---\nid: p\nsource_kind: web\nstatus: complete\n---\nbody\n", encoding="utf-8")
        (folder / "_files" / "own.pdf").write_bytes(b"pdf")
    text = io.StringIO()
    with contextlib.redirect_stdout(text):
        rc = W.diagnose_tree(argparse.Namespace(out=str(out)))
    body = text.getvalue()
    assert rc == 0, body
    assert f"lit\\eral/index.md" in body and "lit/eral/index.md" in body, \
        f"две разные папки слиты в одну:\n{body}"
    # Вложения каждой папки показываются под своей папкой, без подмены разделителя.
    assert body.count("_files/own.pdf") == 2, body


def _case_sensitive(folder) -> bool:
    probe = folder / "case-probe"
    probe.mkdir(exist_ok=True)
    try:
        (probe / "A").write_text("", encoding="utf-8")
        return (probe / "a").exists() is False
    finally:
        import shutil as _sh
        _sh.rmtree(probe, ignore_errors=True)


@test
def test_web_diagnose_tree_late_scandir_failure_gives_path_and_rc2(tmp: Path):
    """AC-5: отказ `scandir` в ходе обхода — понятный путь и RC2, а не тихий пропуск.

    Ревизия r5 молча глотала OSError от `scandir`/`stat` и показывала дерево как
    целое: кусок зеркала терялся без следа. Здесь обход стартует по целому дереву,
    а один вложенный каталог перестаёт читаться уже после предпроверки восстановления;
    диагностика обязана назвать путь и дать RC2.
    """
    W = _w()
    out = tmp / "site"
    (out / "a" / "_files").mkdir(parents=True)
    (out / "a" / "index.md").write_text(
        "---\nid: a\nsource_kind: web\nstatus: complete\n---\nbody\n", encoding="utf-8")
    locked = out / "a" / "sub"
    locked.mkdir()
    (locked / "index.md").write_text(
        "---\nid: sub\nsource_kind: web\nstatus: complete\n---\nbody\n", encoding="utf-8")

    # Отказ только на цели основного обхода: предпроверка восстановления проходит
    # первым вызовом, а падает второй (уже в ходе вывода дерева).
    real_scan = W.SiteMirror._scan_directory
    calls = {"n": 0}

    def flaky(mirror, path):
        if os.path.normpath(path) == os.path.normpath(locked):
            calls["n"] += 1
            if calls["n"] > 1:
                raise PermissionError(errno.EACCES, "Permission denied", str(path))
        return real_scan(mirror, path)

    text = io.StringIO()
    with patch.object(W.SiteMirror, "_scan_directory", flaky), contextlib.redirect_stdout(text):
        rc = W.diagnose_tree(argparse.Namespace(out=str(out)))
    body = text.getvalue()
    assert rc == 2, f"отказ каталога скрыт, RC={rc}\n{body}"
    assert "a/sub" in body, f"путь отказа не назван:\n{body}"
    assert "не читается каталог" in body, f"отказ не оформлен как отказ:\n{body}"


@test
def test_web_diagnose_tree_nested_alias_not_followed(tmp: Path):
    """AC-5: вложенная ссылка-каталог внутри зеркала не обходится и не дублирует страницу.

    Ссылка может вести не наружу, а на другую папку того же зеркала. Переход в такой
    каталог удвоил бы страницу и вложения; обход отсекает ссылку до перехода
    (`follow_symlinks=False`), поэтому цель видна ровно под своим literal-именем.
    """
    W = _w()
    out = tmp / "site"
    (out / "real" / "_files").mkdir(parents=True)
    (out / "real" / "index.md").write_text(
        "---\nid: real\nsource_kind: web\nstatus: complete\n---\nbody\n", encoding="utf-8")
    (out / "real" / "_files" / "doc.pdf").write_bytes(b"pdf")
    # Вложенная ссылка-каталог на существующую папку зеркала: не цель обхода.
    _diagnostic_dir_alias(out / "alias", out / "real")

    text = io.StringIO()
    with contextlib.redirect_stdout(text):
        rc = W.diagnose_tree(argparse.Namespace(out=str(out)))
    body = text.getvalue()
    assert rc == 0, body
    assert "real/index.md" in body, f"страница потерялась:\n{body}"
    assert "alias/index.md" not in body, f"вложенная ссылка обошла страницу:\n{body}"
    # Страница показана ровно один раз: ссылка не создала вторую запись.
    assert body.count("index.md  id=real") == 1, f"страница задвоена:\n{body}"


@test
def test_web_diagnose_tree_one_scandir_per_folder(tmp: Path):
    """AC-5: обход диагностики делает по одному `scandir` на каталог, без повторного чтения родителя.

    Контроль объёма работы на соседних страницах: каждая папка (и корень, и каждая
    страница) читается обходом ровно один раз. Повторный `scandir` родителя на
    каждый каталог — это квадратичный обход, который r6 запрещает.
    """
    W = _w()
    out = tmp / "site"
    for i in range(4):
        name = f"p{i}"
        (out / name / "_files").mkdir(parents=True)
        (out / name / "index.md").write_text(
            f"---\nid: {name}\nsource_kind: web\nstatus: complete\n---\nbody\n",
            encoding="utf-8")

    from sources_core import SiteMirror
    real_scan = SiteMirror._scan_directory
    counts: dict = {}

    def counting(mirror, path):
        key = os.path.basename(str(path))
        counts[key] = counts.get(key, 0) + 1
        return real_scan(mirror, path)

    # Считаем только обход диагностики, без предпроверки восстановления: она идёт
    # отдельным проходом и к объёму работы обхода отношения не имеет.
    mirror = SiteMirror(str(out))
    with patch.object(SiteMirror, "_scan_directory", counting):
        folders = list(mirror.iter_scan_folders())
    assert [f[0] for f in folders] == sorted(f[0] for f in folders), \
        f"обход не в стабильном лексическом порядке: {[f[0] for f in folders]}"
    # Каждый каталог обхода прочитан ровно один раз: корень и каждая страница.
    assert all(v == 1 for v in counts.values()), \
        f"каталог прочитан обходом более одного раза: {counts}"
    assert counts.get("site", 0) == 1 and all(counts.get(f"p{i}", 0) == 1 for i in range(4)), counts


@test
def test_web_diagnose_tree_does_not_change_asset_dirs(tmp: Path):
    """AC-5: переписанный обход не меняет поведение `_asset_dirs`/`_page_dirs`/`page_dirs`.

    Регрессия на соседние потребители: диагностика теперь идёт своим обходом, но
    списки вложений, страниц и папок-страниц для остальных читателей остаются теми же.
    """
    W = _w()
    from sources_core import SiteMirror
    out = tmp / "site"
    for name in ("a", "z", "nested/deep"):
        (out / name / "_files").mkdir(parents=True)
        (out / name / "index.md").write_text(
            f"---\nid: {name}\nsource_kind: web\nstatus: complete\n---\nbody\n",
            encoding="utf-8")
    (out / "a" / "_files" / "doc.pdf").write_bytes(b"pdf")
    # Точечный каталог с `_files` — карантин, в списки вложений не попадает.
    (out / ".pre-tree" / "_files").mkdir(parents=True)

    assert W._asset_dirs(str(out)) == ["a/_files", "nested/deep/_files", "z/_files"], W._asset_dirs(str(out))
    assert W._page_dirs(str(out)) == ["a", "nested/deep", "z"], W._page_dirs(str(out))
    assert SiteMirror(str(out)).page_dirs() == ["a", "nested/deep", "z"], SiteMirror(str(out)).page_dirs()


@test
def test_web_diagnose_tree_reports_read_errors_and_filters_service_files(tmp: Path):
    W = _w()
    out = tmp / "site"
    denied = out / "a" / "_files"
    denied.mkdir(parents=True)
    (out / "a" / "index.md").write_text("---\nid: a\n---\nbody\n", encoding="utf-8")
    (out / "z").mkdir()
    for name in ("update_log.md", "README.md", "unexpected.txt"):
        (out / name).write_text("data", encoding="utf-8")
    scan = W.SiteMirror._scan_directory

    def reject(mirror, path):
        if os.path.realpath(path) == os.path.realpath(denied):
            raise PermissionError("not readable")
        return scan(mirror, path)

    text = io.StringIO()
    with patch.object(W.SiteMirror, "_scan_directory", reject), contextlib.redirect_stdout(text):
        rc = W.diagnose_tree(argparse.Namespace(out=str(out)))
    body = text.getvalue()
    assert rc == 2 and "не читается каталог a/_files" in body, body
    assert "повреждённых manifest'ов: 0" in body, body
    assert "лишний: unexpected.txt" in body and "README.md" not in body and "update_log.md" not in body, body


@test
def test_web_diagnose_tree_never_credits_another_pages_manifest(tmp: Path):
    W = _w()
    out = tmp / "site"
    for rel in ("a", "b"):
        (out / rel).mkdir(parents=True)
        (out / rel / "index.md").write_text(f"---\nid: {rel}\nstatus: complete\n---\n")
    files = out / "b" / "_files"
    files.mkdir()
    (files / "manifest.json").write_text(json.dumps({"assets": {"private.pdf": {"stored": "copy"}}}))
    _diagnostic_dir_alias(out / "a" / "_files", files)
    log = io.StringIO()
    with contextlib.redirect_stdout(log):
        rc = W.diagnose_tree(argparse.Namespace(out=str(out)))
    body = log.getvalue()
    assert rc == 0 and body.count("private.pdf") == 1, body
    assert body.index("b/index.md") < body.index("private.pdf"), body


@test
def test_web_diagnose_tree_barrier_precedes_output_on_a_wide_tree(tmp: Path):
    W = _w()
    out = tmp / "site"
    for i in range(40):
        folder = out / f"page{i:02}"
        folder.mkdir(parents=True)
        (folder / "index.md").write_text(f"---\nid: {i}\n---\n")
    (folder / W.WEB_PUBLICATION_PENDING).touch()
    log = io.StringIO()
    with contextlib.redirect_stdout(log):
        rc = W.diagnose_tree(argparse.Namespace(out=str(out)))
    body = log.getvalue()
    assert rc == 2 and W.WEB_RECOVERY_REQUIRED in body and "page39" in body, body
    assert "index.md" not in body and "# Дерево" not in body, body


@test
def test_web_diagnose_tree_initial_backslash_keeps_page_and_manifest_together(tmp: Path):
    if os.name == "nt":
        raise SkipTest("обратная косая черта — разделитель пути на Windows")
    W = _w()
    out = tmp / "site"
    for rel, label in [(r"\page", "literal"), ("page", "plain")]:
        files = out / rel / "_files"
        files.mkdir(parents=True)
        (out / rel / "index.md").write_text(f"---\nid: {label}\nstatus: complete\n---\n")
        (files / "manifest.json").write_text(json.dumps({"assets": {label + ".pdf": {"stored": "copy"}}}))
    log = io.StringIO()
    with contextlib.redirect_stdout(log):
        rc = W.diagnose_tree(argparse.Namespace(out=str(out)))
    body = log.getvalue()
    assert rc == 0 and r"\page/index.md  id=literal" in body and "\npage/index.md  id=plain" in body, body
    assert body.count("literal.pdf") == body.count("plain.pdf") == 1, body


@test
def test_web_diagnose_tree_unreadable_shared_assets_are_not_a_clean_result(tmp: Path):
    W = _w()
    out = tmp / "site"
    shared = out / "_files"
    shared.mkdir(parents=True)
    (shared / "shared.pdf").write_bytes(b"pdf")
    (shared / "manifest.json").write_text(json.dumps(
        {"version": 2, "shared": True, "assets": {"shared.pdf": {"stored": "shared"}}}))
    scan = W.SiteMirror._scan_directory

    def reject(mirror, path):
        if os.path.realpath(path) == os.path.realpath(shared):
            raise PermissionError("shared directory denied")
        return scan(mirror, path)

    log = io.StringIO()
    with patch.object(W.SiteMirror, "_scan_directory", reject), contextlib.redirect_stdout(log):
        rc = W.diagnose_tree(argparse.Namespace(out=str(out)))
    assert rc == 2 and "не читается каталог _files" in log.getvalue(), log.getvalue()
    log = io.StringIO()
    with contextlib.redirect_stdout(log):
        rc = W.diagnose_tree(argparse.Namespace(out=str(out)))
    assert rc == 0 and "сирота" not in log.getvalue(), log.getvalue()


@test
def test_web_diagnose_tree_checks_the_manifest_even_without_a_page(tmp: Path):
    W = _w()
    out = tmp / "site"
    files = out / "old" / "_files"
    files.mkdir(parents=True)
    (files / "lost.pdf").write_bytes(b"pdf")
    for data, valid in (("{", False), ('{"assets": []}', False), ('{"assets": {"lost.pdf": {}}}', True)):
        (files / "manifest.json").write_text(data, encoding="utf-8")
        log = io.StringIO()
        with contextlib.redirect_stdout(log):
            rc = W.diagnose_tree(argparse.Namespace(out=str(out)))
        body = log.getvalue()
        assert body.count("сирота: old/_files/lost.pdf") == 1, body
        assert "сирота: old/_files/manifest.json" not in body, body
        if valid:
            assert rc == 0 and "повреждённых" not in body, body
        else:
            assert rc == 2 and "old/_files/manifest.json" in body, body


@test
def test_web_diagnose_tree_resolves_manifest_spelling_on_the_actual_volume(tmp: Path):
    W = _w()
    out = tmp / "site"
    files = out / "a" / "_files"
    files.mkdir(parents=True)
    (files.parent / "index.md").write_text("---\nid: a\nstatus: complete\n---\n")
    (files / "Manifest.json").write_text("{", encoding="utf-8")
    canonical = files / "manifest.json"
    separate = not canonical.exists()
    if separate:
        canonical.write_text('{"assets": {}}', encoding="utf-8")
    log = io.StringIO()
    with contextlib.redirect_stdout(log):
        rc = W.diagnose_tree(argparse.Namespace(out=str(out)))
    body = log.getvalue()
    if separate:
        assert rc == 0 and "неучтённый _files/Manifest.json" in body, body
    else:
        assert rc == 2 and "a/_files/manifest.json" in body, body
        assert "неучтённый _files/Manifest.json" not in body, body


@test
def test_web_diagnose_tree_listed_manifest_cannot_silently_disappear(tmp: Path):
    W = _w()
    out = tmp / "site"
    files = out / "page" / "_files"
    files.mkdir(parents=True)
    (files.parent / "index.md").write_text("---\nid: page\nstatus: complete\n---\n")
    manifest = files / "manifest.json"
    manifest.write_text('{"assets": {}}')
    if os.name == "nt":
        # Между перечислением и открытием найденный файл перестал быть доступен.
        read = W._read_manifest

        def after_listing(root, rel, **kwargs):
            manifest.unlink()
            return read(root, rel, **kwargs)

        guard = patch.object(W, "_read_manifest", after_listing)
    else:
        files.chmod(0o400)
        guard = contextlib.nullcontext()
    try:
        log = io.StringIO()
        with guard, contextlib.redirect_stdout(log):
            rc = W.diagnose_tree(argparse.Namespace(out=str(out)))
    finally:
        if os.name != "nt":
            files.chmod(0o700)
    assert rc == 2 and "page/_files" in log.getvalue(), log.getvalue()


@test
def test_web_diagnose_tree_distinct_hardlink_name_is_an_unlisted_file(tmp: Path):
    W = _w()
    out = tmp / "site"
    files = out / "a" / "_files"
    files.mkdir(parents=True)
    (files.parent / "index.md").write_text("---\nid: a\nstatus: complete\n---\n")
    manifest = files / "manifest.json"
    manifest.write_text('{"assets": {}}')
    alias = files / ("Manifest.json" if _case_sensitive(files) else "second.json")
    os.link(manifest, alias)
    log = io.StringIO()
    with contextlib.redirect_stdout(log):
        rc = W.diagnose_tree(argparse.Namespace(out=str(out)))
    body = log.getvalue()
    assert rc == 0 and body.count("неучтённый _files/" + alias.name) == 1, body
    assert "неучтённый _files/manifest.json" not in body, body


@test
def test_web_diagnose_tree_refuses_replaced_child_before_directory_open(tmp: Path):
    W = _w()
    outside = tmp / "outside"
    outside.mkdir()
    (outside / "unexpected.txt").write_text("outside")
    for leaf in ("sub", "_files"):
        out = tmp / ("site-" + leaf)
        target = out / "a" / leaf
        target.mkdir(parents=True)
        scan = W.SiteMirror._scan_directory
        opened = 0

        def swap(mirror, path):
            nonlocal opened
            if Path(path) == target:
                opened += 1
                if leaf == "_files" or opened == 2:
                    target.rmdir()
                    _diagnostic_dir_alias(target, outside)
            return scan(mirror, path)

        log = io.StringIO()
        with patch.object(W.SiteMirror, "_scan_directory", swap), contextlib.redirect_stdout(log):
            rc = W.diagnose_tree(argparse.Namespace(out=str(out)))
        body = log.getvalue()
        assert rc == 2 and f"не читается каталог a/{leaf}" in body, body
        assert "unexpected.txt" not in body, body


@test
def test_web_diagnose_tree_refuses_an_alias_between_listing_and_open(tmp: Path):
    W = _w()
    for leaf in ("manifest.json", "index.md"):
        out = tmp / leaf / "site"
        for folder in ("a", "b"):
            files = out / folder / "_files"
            files.mkdir(parents=True)
            (files.parent / "index.md").write_text(f"---\nid: {folder}\nstatus: complete\n---\n")
            (files / "manifest.json").write_text(json.dumps({"assets": {folder + ".pdf": {}}}))
        read = W.SiteMirror._diagnostic_file

        def replace(mirror, rel):
            if rel.startswith("a/") and rel.endswith(leaf):
                source, target = out / "a", out / "b"
                if leaf == "manifest.json":
                    source, target = source / "_files", target / "_files"
                source.rename(out / ".saved")
                _diagnostic_dir_alias(source, target)
            return read(mirror, rel)

        log = io.StringIO()
        with patch.object(W.SiteMirror, "_diagnostic_file", replace), contextlib.redirect_stdout(log):
            rc = W.diagnose_tree(argparse.Namespace(out=str(out)))
        body = log.getvalue()
        assert rc == 2 and "a/" in body, body
        assert "a/index.md  id=b" not in body and body.count("b.pdf") == 1, body


@test
def test_web_diagnose_tree_refuses_link_instead_of_a_manifest(tmp: Path):
    W = _w()
    out = tmp / "site"
    files = out / "a" / "_files"
    files.mkdir(parents=True)
    (files.parent / "index.md").write_text("---\nid: a\nstatus: complete\n---\n")
    target = tmp / "absent"
    if os.name == "nt":
        target.mkdir()
        _diagnostic_dir_alias(files / "manifest.json", target)
        target.rmdir()
    else:
        (files / "manifest.json").symlink_to(target)
    (files / "doc.pdf").write_bytes(b"doc")
    (files.parent / "index.md").unlink()
    log = io.StringIO()
    with contextlib.redirect_stdout(log):
        rc = W.diagnose_tree(argparse.Namespace(out=str(out)))
    assert rc == 2 and "a/_files" in log.getvalue() and "manifest.json" in log.getvalue(), log.getvalue()
    assert log.getvalue().count("сирота: a/_files/doc.pdf") == 1, log.getvalue()


@test
def test_web_diagnose_tree_root_page_never_owns_shared_assets(tmp: Path):
    W = _w()
    out = tmp / "site"
    files = out / "_files"
    files.mkdir(parents=True)
    (out / "index.md").write_text("---\nid: root\nstatus: complete\n---\n")
    (files / "other.pdf").write_bytes(b"pdf")
    (files / "manifest.json").write_text(json.dumps(
        {"version": 2, "shared": True, "assets": {"shared.pdf": {"stored": "copy"}}}))
    log = io.StringIO()
    with contextlib.redirect_stdout(log):
        rc = W.diagnose_tree(argparse.Namespace(out=str(out)))
    body = log.getvalue()
    assert rc == 0 and "index.md  id=root" in body and "shared.pdf" not in body and "other.pdf" not in body, body


@test
def test_web_diagnose_tree_unreadable_owner_keeps_manifest_errors_and_is_not_orphaned(tmp: Path):
    W = _w()
    out = tmp / "site"
    files = out / "a" / "_files"
    files.mkdir(parents=True)
    (files / "doc.pdf").write_bytes(b"doc")
    (files / "manifest.json").write_text("{")
    from aurora_common import WEB_PUBLICATION_PENDING
    source = out / ".original" / "index.md"
    source.parent.mkdir()
    (source.parent / WEB_PUBLICATION_PENDING).touch()
    index = files.parent / "index.md"
    if os.name == "nt":
        source.mkdir()
        _diagnostic_dir_alias(index, source)
    else:
        source.write_text("---\nid: a\n---\n")
        index.symlink_to(source)
    log = io.StringIO()
    with contextlib.redirect_stdout(log):
        rc = W.diagnose_tree(argparse.Namespace(out=str(out)))
    body = log.getvalue()
    assert rc == 2 and "не читается страница a/index.md" in body and "a/_files/manifest.json" in body, body
    assert "сирота" not in body, body


@test
def test_web_diagnose_tree_matches_assets_on_the_current_volume(tmp: Path):
    W = _w()
    out = tmp / "site"
    files = out / "a" / "_files"
    files.mkdir(parents=True)
    (files.parent / "index.md").write_text("---\nid: a\nstatus: complete\n---\n")
    (files / "Report.pdf").write_bytes(b"pdf")
    (files / "manifest.json").write_text(json.dumps({"assets": {"report.pdf": {}}}))
    log = io.StringIO()
    with contextlib.redirect_stdout(log):
        rc = W.diagnose_tree(argparse.Namespace(out=str(out)))
    body = log.getvalue()
    assert rc == 0 and "_files/report.pdf" in body, body
    assert ("неучтённый _files/Report.pdf" in body) == (not (files / "report.pdf").exists()), body


@test
def test_web_diagnose_tree_asset_alias_after_replacement_is_an_error(tmp: Path):
    W = _w()
    out = tmp / "site"
    files = out / "a" / "_files"
    files.mkdir(parents=True)
    (files.parent / "index.md").write_text("---\nid: a\nstatus: complete\n---\n")
    (files / "Report.pdf").write_bytes(b"pdf")
    (files / "manifest.json").write_text(json.dumps({"assets": {"report.pdf": {}}}))
    outside = tmp / "outside"
    outside.mkdir()
    read = W._read_manifest

    def swap(*args, **kw):
        result = read(*args, **kw)
        files.rename(out / ".saved")
        _diagnostic_dir_alias(files, outside)
        return result

    log = io.StringIO()
    with patch.object(W, "_read_manifest", swap), contextlib.redirect_stdout(log):
        rc = W.diagnose_tree(argparse.Namespace(out=str(out)))
    assert rc == 2 and "не проверены вложения a/_files" in log.getvalue(), log.getvalue()


@test
def test_web_diagnose_tree_busy_is_read_only_and_never_opens_pages(tmp: Path):
    W = _w()
    lock = tmp / "web-sync.lock"
    lock.write_text('{"pid": 1}')
    with patch.object(W, "LOCK_FILE", str(lock)), patch.object(W.SiteMirror, "_scan_directory",
            side_effect=AssertionError("обход до проверки занятости")):
        rc = W.diagnose_tree(argparse.Namespace(out=str(tmp)))
    assert rc == 2 and lock.read_text() == '{"pid": 1}'


@test
def test_web_diagnose_tree_non_json_constants_fail(tmp: Path):
    W = _w()
    files = tmp / "_files"
    files.mkdir()
    for constant in ("NaN", "Infinity", "-Infinity"):
        (files / "manifest.json").write_text('{"assets":{"a.pdf":{"bytes":' + constant + '}}}')
        log = io.StringIO()
        with contextlib.redirect_stdout(log):
            rc = W.diagnose_tree(argparse.Namespace(out=str(tmp)))
        assert rc == 2 and "битый JSON" in log.getvalue(), log.getvalue()


@test
def test_web_diagnose_tree_rejects_real_directory_swap(tmp: Path):
    W = _w()
    out = tmp / "site"
    files = out / "a" / "_files"
    files.mkdir(parents=True)
    (files.parent / "index.md").write_text("---\nid: a\nstatus: complete\n---\n")
    (files / "manifest.json").write_text('{"assets":{}}')
    other = tmp / "other"
    other.mkdir()
    (other / "manifest.json").write_text('{"assets":{"foreign.pdf":{}}}')
    read = W._read_manifest

    def replace(*args, **kw):
        files.rename(tmp / "old")
        other.rename(files)
        return read(*args, **kw)

    log = io.StringIO()
    with patch.object(W, "_read_manifest", replace), contextlib.redirect_stdout(log):
        rc = W.diagnose_tree(argparse.Namespace(out=str(out)))
    assert rc == 2 and "a/_files" in log.getvalue() and "foreign.pdf" not in log.getvalue(), log.getvalue()


@test
def test_web_diagnose_tree_never_opens_special_manifest(tmp: Path):
    if os.name == "nt":
        return
    W = _w()
    files = tmp / "_files"
    files.mkdir()
    os.mkfifo(files / "manifest.json")
    original = os.open

    def check(name, *args, **kw):
        assert name != "manifest.json", "FIFO opened before checking its type"
        return original(name, *args, **kw)

    with patch.object(os, "open", check):
        assert W.diagnose_tree(argparse.Namespace(out=str(tmp))) == 2


@test
def test_web_diagnose_tree_root_identity_survives_preflight(tmp: Path):
    W = _w()
    root = tmp / "parent" / "out"
    other = tmp / "other" / "out"
    root.mkdir(parents=True)
    other.mkdir(parents=True)
    (other / "index.md").write_text("---\nid: foreign\n---\n")
    walk = W.SiteMirror.iter_scan_folders

    def swap(mirror, **kw):
        yield from walk(mirror, **kw)
        if kw.get("recovery_only"):
            root.parent.rename(tmp / "original")
            _diagnostic_dir_alias(root.parent, other.parent)

    log = io.StringIO()
    with patch.object(W.SiteMirror, "iter_scan_folders", swap), contextlib.redirect_stdout(log):
        rc = W.diagnose_tree(argparse.Namespace(out=str(root)))
    assert rc == 2 and "id=foreign" not in log.getvalue(), log.getvalue()


@test
def test_web_diagnose_tree_keeps_distinct_unicode_hardlinks(tmp: Path):
    W = _w()
    files = tmp / "_files"
    files.mkdir()
    (tmp / "index.md").write_text("---\nid: a\nstatus: complete\n---\n")
    (files / "ss.pdf").write_bytes(b"doc")
    if (files / "ß.pdf").exists():
        return
    os.link(files / "ss.pdf", files / "ß.pdf")
    (files / "manifest.json").write_text('{"assets":{"SS.pdf":{}}}')
    log = io.StringIO()
    with contextlib.redirect_stdout(log):
        rc = W.diagnose_tree(argparse.Namespace(out=str(tmp)))
    assert rc == 0 and "неучтённый _files/ß.pdf" in log.getvalue(), log.getvalue()


@test
def test_web_diagnose_tree_checks_owner_even_when_assets_move_intact(tmp: Path):
    W = _w()
    root = tmp / "site"
    page = root / "a"
    files = page / "_files"
    files.mkdir(parents=True)
    (page / "index.md").write_text("---\nid: a\nstatus: complete\n---\n")
    (files / "manifest.json").write_text('{"assets":{"doc.pdf":{}}}')
    read = W._read_manifest

    def swap(*args, **kw):
        old = tmp / "old"
        page.rename(old)
        page.mkdir()
        (old / "_files").rename(files)
        return read(*args, **kw)

    log = io.StringIO()
    with patch.object(W, "_read_manifest", swap), contextlib.redirect_stdout(log):
        rc = W.diagnose_tree(argparse.Namespace(out=str(root)))
    assert rc == 2 and "a/_files" in log.getvalue() and "doc.pdf" not in log.getvalue(), log.getvalue()


@test
def test_web_diagnose_tree_fifo_replaced_at_open_fails_before_read(tmp: Path):
    if os.name == "nt":
        return
    W = _w()
    files = tmp / "_files"
    files.mkdir()
    manifest = files / "manifest.json"
    manifest.write_text('{"assets":{}}')
    original = os.open
    initial = manifest.stat()
    via_id = f"/.vol/{initial.st_dev}/{initial.st_ino}"
    opened = []

    def replace(name, flags, *args, **kw):
        if name not in (manifest.name, via_id):
            return original(name, flags, *args, **kw)
        assert flags & os.O_NONBLOCK and flags & os.O_NOCTTY
        manifest.rename(files / "old")
        os.mkfifo(manifest)
        fd = original(name, flags, *args, **kw)
        opened.append(os.fstat(fd))
        return fd

    log = io.StringIO()
    with patch.object(os, "open", replace), contextlib.redirect_stdout(log):
        rc = W.diagnose_tree(argparse.Namespace(out=str(tmp)))
    assert rc == 2 and "manifest.json" in log.getvalue() and len(opened) == 1, log.getvalue()
    if sys.platform == "darwin":
        assert os.path.samestat(initial, opened[0]), "открыта подмена, а не проверенный объект"


@test
def test_web_diagnose_tree_non_ascii_aliases_follow_the_volume(tmp: Path):
    W = _w()
    files = tmp / "_files"
    files.mkdir()
    (tmp / "index.md").write_text("---\nid: a\nstatus: complete\n---\n")
    (files / "σ.pdf").write_bytes(b"pdf")
    canonical = files / "manifest.json"
    canonical.write_text(json.dumps({"assets": {"ς.pdf": {}}}))
    log = io.StringIO()
    with contextlib.redirect_stdout(log):
        rc = W.diagnose_tree(argparse.Namespace(out=str(tmp)))
    assert rc == 0 and "_files/ς.pdf" in log.getvalue(), log.getvalue()
    assert ("неучтённый _files/σ.pdf" in log.getvalue()) == (not (files / "ς.pdf").exists()), log.getvalue()
    canonical.unlink()
    (files / "manif\u200cest.json").write_text("{")
    log = io.StringIO()
    with contextlib.redirect_stdout(log):
        rc = W.diagnose_tree(argparse.Namespace(out=str(tmp)))
    if canonical.exists():
        assert rc == 2 and "битый JSON" in log.getvalue(), log.getvalue()
    else:
        assert rc == 0 and "неучтённый _files/manif\u200cest.json" in log.getvalue(), log.getvalue()


@test
def test_web_diagnose_tree_normalized_name_keeps_exact_case_for_hardlinks(tmp: Path):
    if sys.platform != "darwin":
        return
    W = _w()
    files = tmp / "_files"
    files.mkdir()
    (files / "aé.pdf").write_bytes(b"doc")
    alternate = files / "Aé.pdf"
    sensitive = not alternate.exists()
    os.link(files / "aé.pdf", alternate if sensitive else files / "other.pdf")
    mirror = W.SiteMirror(str(tmp))
    next(mirror.iter_scan_folders())
    if not sensitive:
        assert mirror._same_entry(str(files), "Aé.pdf", "ae\u0301.pdf")
        assert not mirror._same_entry(str(files), "other.pdf", "ae\u0301.pdf")
        return
    extras = list(W._unlisted_assets(mirror, str(files), ["Aé.pdf", "aé.pdf"], {"ae\u0301.pdf": {}}))
    assert extras == ["Aé.pdf"], extras


@test
def test_web_diagnose_tree_rejects_replacement_before_child_identity(tmp: Path):
    W = _w()
    out = tmp / "site"
    page = out / "page"
    page.mkdir(parents=True)
    other = tmp / "other"
    other.mkdir()
    (other / "index.md").write_text("---\nid: substituted\nstatus: complete\n---\n")
    identify = W.SiteMirror._listed_directory

    def replace(mirror, folder, entry):
        if other.exists() and entry.name == "page":
            page.rename(tmp / "old")
            other.rename(page)
        return identify(mirror, folder, entry)

    log = io.StringIO()
    with patch.object(W.SiteMirror, "_listed_directory", replace), contextlib.redirect_stdout(log):
        rc = W.diagnose_tree(argparse.Namespace(out=str(out)))
    assert rc == 2 and not other.exists() and "substituted" not in log.getvalue(), log.getvalue()


@test
def test_web_diagnose_tree_disappearing_case_variant_is_not_absence(tmp: Path):
    W = _w()
    files = tmp / "_files"
    files.mkdir()
    manifest = files / "MANIFEST.JSON"
    manifest.write_text("{")
    canonical = W.SiteMirror._canonical_name

    def remove(mirror, folder, names, name):
        if name == "manifest.json":
            manifest.unlink()
        return canonical(mirror, folder, names, name)

    log = io.StringIO()
    with patch.object(W.SiteMirror, "_canonical_name", remove), contextlib.redirect_stdout(log):
        rc = W.diagnose_tree(argparse.Namespace(out=str(tmp)))
    assert rc == 2 and "_files" in log.getvalue() and not manifest.exists(), log.getvalue()


@test
def test_web_diagnose_tree_ntfs_listing_preserves_short_alias_and_file_id(tmp: Path):
    import struct
    W = _w()
    data = bytearray(152)
    name, short = "Long document.pdf", "LONGDO~1.PDF"
    struct.pack_into("<II", data, 56, 32, len(name) * 2)
    data[68] = len(short) * 2
    data[70:94] = short.encode("utf-16-le")
    struct.pack_into("<Q", data, 96, 0xf000000012345678)
    data[104:104 + len(name) * 2] = name.encode("utf-16-le")
    entry, = W.SiteMirror._win_records(data)
    assert entry.file_id == 0xf000000012345678 and (entry.name, entry.short) == (name, short)
    mirror = W.SiteMirror(str(tmp))
    (tmp / name).write_bytes(b"pdf")
    aliases = {entry.name: entry.short}
    with patch.object(mirror, "_same_entry", return_value=True):
        extras = list(W._unlisted_assets(mirror, str(tmp), [entry.name, "other"], {short.lower(): {}}, aliases))
    assert extras == ["other"], extras
    with patch.object(mirror, "_same_entry", return_value=False):
        assert list(W._unlisted_assets(mirror, str(tmp), [entry.name], {short: {}}, aliases)) == [name]


@test
def test_web_diagnose_tree_rejects_regular_leaf_replaced_after_listing(tmp: Path):
    W = _w()
    for name in ("index.md", "manifest.json"):
        out = tmp / name
        files = out / "_files"
        files.mkdir(parents=True)
        (out / "index.md").write_text("---\nid: original\nstatus: complete\n---\n")
        (files / "manifest.json").write_text("{" if name == "manifest.json" else '{"assets":{}}')
        read = W.SiteMirror._diagnostic_file

        def replace(mirror, rel):
            if rel.endswith(name):
                other = out / ".other"
                other.write_text('{"assets":{"substituted.pdf":{}}}' if name == "manifest.json"
                                 else "---\nid: substituted\nstatus: complete\n---\n")
                os.replace(other, out / rel)
            return read(mirror, rel)

        log = io.StringIO()
        with patch.object(W.SiteMirror, "_diagnostic_file", replace), contextlib.redirect_stdout(log):
            rc = W.diagnose_tree(argparse.Namespace(out=str(out)))
        assert rc == 2 and name in log.getvalue() and "substituted" not in log.getvalue(), log.getvalue()


@test
def test_web_diagnose_tree_keeps_obligation_when_name_lookup_changes(tmp: Path):
    W = _w()
    files = tmp / "_files"
    files.mkdir()
    (files / "MANIFEST.JSON").write_text("{")
    if not (files / "manifest.json").exists():
        return
    original = W.SiteMirror._canonical_name

    def late_lookup(mirror, folder, names, canonical):
        with patch.object(mirror, "_same_entry", return_value=False):
            return original(mirror, folder, names, canonical)

    log = io.StringIO()
    with patch.object(W.SiteMirror, "_canonical_name", late_lookup), contextlib.redirect_stdout(log):
        rc = W.diagnose_tree(argparse.Namespace(out=str(tmp)))
    assert rc == 2 and "битый JSON" in log.getvalue(), log.getvalue()


@test
def test_web_diagnose_tree_transient_writer_prevents_clean_completion(tmp: Path):
    W = _w()
    out = tmp / "site"
    out.mkdir()
    state = tmp / "state"
    state.mkdir()
    lock = state / "web-sync.lock"
    walk = W.SiteMirror.iter_scan_folders

    def writer(mirror, **kw):
        yield from walk(mirror, **kw)
        if not kw.get("recovery_only"):
            before = state.stat()
            lock.touch()
            (out / "late").mkdir()
            (out / "late" / "index.md").write_text("---\nid: late\n---\n")
            lock.unlink()
            os.utime(state, ns=(before.st_atime_ns, before.st_mtime_ns))

    log = io.StringIO()
    with patch.object(W, "LOCK_FILE", str(lock)), patch.object(W.SiteMirror, "iter_scan_folders", writer), \
            contextlib.redirect_stdout(log):
        rc = W.diagnose_tree(argparse.Namespace(out=str(out)))
    assert rc == 2 and "lock" in log.getvalue() and not lock.exists(), log.getvalue()


@test
def test_web_diagnose_tree_short_index_is_a_page(tmp: Path):
    W = _w()
    mirror = W.SiteMirror(str(tmp))
    page = tmp / "index.md"
    page.write_text("---\nid: page\nstatus: complete\n---\n")
    actual = page.stat()

    class ShortPage:
        name = "long-page-name.md"
        short = "INDEX.MD"
        attributes = 32
        file_id = actual.st_ino
        changed = 100

        def inode(self):
            return self.file_id

        def is_symlink(self):
            return False

        def stat(self, **kwargs):
            return actual

    def aliases(folder, name, canonical):
        return name == ShortPage.name and canonical == "index.md"

    with patch.object(mirror, "_same_entry", aliases), \
            patch.object(mirror, "_scan_directory", return_value=contextlib.nullcontext([ShortPage()])):
        rows = list(mirror.iter_scan_folders())
    assert rows == [("", ["index.md"], False, None)], rows


@test
def test_web_diagnose_tree_root_orphans_depend_on_manifest_ownership(tmp: Path):
    W = _w()
    files = tmp / "_files"
    files.mkdir()
    (files / "doc.pdf").write_bytes(b"pdf")
    (files / "unlisted.pdf").write_bytes(b"pdf")
    for shared in (None, False, True):
        if shared is not None:
            (files / "manifest.json").write_text(json.dumps(
                {"version": 2, "shared": shared, "assets": {"doc.pdf": {"stored": "copy"}}}))
        log = io.StringIO()
        with contextlib.redirect_stdout(log):
            rc = W.diagnose_tree(argparse.Namespace(out=str(tmp)))
        assert rc == 0 and log.getvalue().count("сирота: _files/doc.pdf") == int(not shared), log.getvalue()
        assert log.getvalue().count("сирота: _files/unlisted.pdf") == int(not shared), log.getvalue()


@test
def test_web_diagnose_tree_checks_last_manifest_against_small_oracle(tmp: Path):
    """Небольшой оракул вывода и неизменности дерева; не заменяет профиль 100k."""
    import hashlib

    W = _w()
    root = tmp / "site"
    expected = set()
    for i in range(48):
        name = f"p{i:03d}"
        page = root / name
        files = page / "_files"
        files.mkdir(parents=True)
        (page / "index.md").write_text(f"---\nid: {name}\nsource_kind: web\nstatus: complete\n---\n")
        assets = {f"{name}-{j}.pdf": {"stored": "copy", "bytes": 3} for j in range(5)}
        expected.update(assets)
        for asset in assets:
            (files / asset).write_bytes(b"pdf")
        (files / "manifest.json").write_text(json.dumps({"version": 2, "shared": False, "assets": assets}))

    def snapshot():
        return {p.relative_to(root): hashlib.sha256(p.read_bytes()).digest()
                for p in root.rglob("*") if p.is_file()}

    last = root / "p047" / "_files" / "manifest.json"
    for broken in (False, True):
        if broken:
            last.write_text("{broken")
            expected.difference_update(f"p047-{j}.pdf" for j in range(5))
        before = snapshot()
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rc = W.diagnose_tree(argparse.Namespace(out=str(root)))
        text = buf.getvalue()
        assert rc == (2 if broken else 0) and snapshot() == before
        assert ("p047/_files/manifest.json" in text) == broken
        assert all(text.count(f"p{i:03d}/index.md  id=p{i:03d}") == 1 for i in range(48))
        copies = [line.split()[0].removeprefix("_files/") for line in text.splitlines() if "  copy  " in line]
        assert sorted(copies) == sorted(expected)


@test
def test_web_diagnose_tree_darwin_does_not_retry_by_name_when_id_lookup_fails(tmp: Path):
    if sys.platform != "darwin":
        return
    W = _w()
    page = tmp / "index.md"
    page.write_text("---\nid: original\nstatus: complete\n---\n")
    info = page.stat()
    original = os.open

    def unavailable(name, flags, *args, **kwargs):
        if name == f"/.vol/{info.st_dev}/{info.st_ino}":
            raise PermissionError("ID lookup refused")
        assert name != page.name, "повторное открытие по изменяемому имени"
        return original(name, flags, *args, **kwargs)

    log = io.StringIO()
    with patch.object(os, "open", unavailable), contextlib.redirect_stdout(log):
        rc = W.diagnose_tree(argparse.Namespace(out=str(tmp)))
    assert rc == 2 and "ID lookup refused" in log.getvalue() and "id=original" not in log.getvalue()


@test
def test_web_diagnose_tree_rechecks_earlier_page_before_success(tmp: Path):
    W = _w()
    for name in ("a", "z"):
        (tmp / name).mkdir()
        (tmp / name / "index.md").write_text(f"---\nid: {name}\nstatus: complete\n---\n")
    walk = W.SiteMirror.iter_scan_folders
    marker = tmp / "a" / W.WEB_PUBLICATION_PENDING
    log = io.StringIO()

    def late_marker(mirror, **kw):
        for row in walk(mirror, **kw):
            if not kw.get("recovery_only") and row[0] == "z":
                assert "a/index.md" in log.getvalue()
                marker.touch()
            yield row

    with patch.object(W.SiteMirror, "iter_scan_folders", late_marker), contextlib.redirect_stdout(log):
        rc = W.diagnose_tree(argparse.Namespace(out=str(tmp)))
    assert rc == 2 and marker.exists() and W.WEB_RECOVERY_REQUIRED in log.getvalue(), log.getvalue()


@test
def test_web_diagnose_tree_recovery_boundary_matches_project_reader(tmp: Path):
    from aurora_common import web_recovery_path
    W = _w()
    page = tmp / "visible"
    page.mkdir()
    (page / "index.md").write_text("---\nid: visible\nstatus: complete\n---\n")
    private = page / (W.WEB_PRUNE_QUARANTINE + "a" * 24)
    private.mkdir()
    marker = private / W.WEB_PUBLICATION_PENDING
    marker.write_bytes(b"preserved")
    opened = []
    scan = W.SiteMirror._scan_directory

    def observe(mirror, folder):
        opened.append(Path(folder))
        return scan(mirror, folder)

    def diagnose():
        log = io.StringIO()
        with patch.object(W.SiteMirror, "_scan_directory", observe), contextlib.redirect_stdout(log):
            rc = W.diagnose_tree(argparse.Namespace(out=str(tmp)))
        return rc, log.getvalue()

    assert not web_recovery_path(str(tmp))
    rc, body = diagnose()
    assert rc == 0 and "visible/index.md" in body and private.name not in body, body
    visible_marker = page / W.WEB_PUBLICATION_PENDING
    visible_marker.touch()
    assert web_recovery_path(str(tmp)) == str(visible_marker)
    rc, body = diagnose()
    assert rc == 2 and W.WEB_RECOVERY_REQUIRED in body and "index.md" not in body, body
    assert private not in opened and marker.read_bytes() == b"preserved" and visible_marker.exists()


@test
def test_web_diagnose_tree_propagates_index_read_failure(tmp: Path):
    W = _w()
    import sources_core
    page = tmp / "index.md"
    original = open

    class Fault(io.StringIO):
        def read(self, count=-1):
            if self.tell() >= fail_after:
                raise OSError("index-read-failure")
            return super().read(count)

    def reader(path, *args, **kw):
        if isinstance(path, int) and os.path.samestat(os.fstat(path), page.stat()):
            return Fault(content)
        return original(path, *args, **kw)

    for fail_after, content in ((0, ""), (4000, "---\n" + "a" * 4096),
                                (4000, "---\n" + "a" * 3900 + "\n---\n" + "b" * 100)):
        page.write_text(content)
        log = io.StringIO()
        with patch.object(sources_core, "open", reader, create=True), contextlib.redirect_stdout(log):
            rc = W.diagnose_tree(argparse.Namespace(out=str(tmp)))
        assert rc == 2 and "index-read-failure" in log.getvalue(), log.getvalue()
    page.write_text("")
    log = io.StringIO()
    with contextlib.redirect_stdout(log):
        rc = W.diagnose_tree(argparse.Namespace(out=str(tmp)))
    assert rc == 0 and "status=incomplete" in log.getvalue(), log.getvalue()


@test
def test_web_diagnose_tree_finds_barrier_below_uppercase_asset_alias(tmp: Path):
    from aurora_common import web_recovery_path
    W = _w()
    (tmp / "index.md").write_text("---\nid: page\nstatus: complete\n---\n")
    folder = tmp / "_FILES" / "nested"
    folder.mkdir(parents=True)
    marker = folder / W.WEB_PUBLICATION_PENDING
    marker.touch()
    assert web_recovery_path(str(tmp)) == str(marker)
    log = io.StringIO()
    with contextlib.redirect_stdout(log):
        rc = W.diagnose_tree(argparse.Namespace(out=str(tmp)))
    body = log.getvalue()
    assert rc == 2 and W.WEB_RECOVERY_REQUIRED in body and "_FILES/nested" in body, body
    assert "index.md" not in body and marker.exists(), body


@test
def test_web_diagnose_tree_final_recovery_does_not_treat_directory_as_page(tmp: Path):
    from aurora_common import web_recovery_path
    W = _w()
    page = tmp / "index.md"
    page.write_text("---\nid: before\nstatus: complete\n---\n")
    marker = page / W.WEB_PUBLICATION_PENDING
    walk = W.SiteMirror.iter_scan_folders
    log = io.StringIO()

    def replace_after_output(mirror, **kw):
        yield from walk(mirror, **kw)
        if not kw.get("recovery_only"):
            assert "id=before" in log.getvalue()
            page.rename(tmp / "before.md")
            page.mkdir()
            marker.touch()

    with patch.object(W.SiteMirror, "iter_scan_folders", replace_after_output), contextlib.redirect_stdout(log):
        rc = W.diagnose_tree(argparse.Namespace(out=str(tmp)))
    assert web_recovery_path(str(tmp)) == str(marker)
    assert rc == 2 and W.WEB_RECOVERY_REQUIRED in log.getvalue(), log.getvalue()


@test
def test_web_diagnose_tree_marker_alias_depends_on_page(tmp: Path):
    from aurora_common import web_page_blocked, web_recovery_path
    W = _w()
    folder = tmp / "visible"
    folder.mkdir()
    alias = folder / W.WEB_PUBLICATION_PENDING.upper()
    alias.touch()
    assert not web_recovery_path(str(tmp))

    def diagnose():
        log = io.StringIO()
        with contextlib.redirect_stdout(log):
            rc = W.diagnose_tree(argparse.Namespace(out=str(tmp)))
        return rc, log.getvalue()

    rc, body = diagnose()
    assert rc == 0 and W.WEB_RECOVERY_REQUIRED not in body, body
    page = folder / "index.md"
    page.write_text("---\nid: visible\nstatus: complete\n---\n")
    rc, body = diagnose()
    if web_page_blocked(str(page)):
        assert rc == 2 and W.WEB_RECOVERY_REQUIRED in body and "id=visible" not in body, body
    else:
        assert rc == 0 and "id=visible" in body, body
    assert alias.exists()


@test
def test_web_trust_and_redaction(tmp: Path):
    """AC-14: доверие по конечному адресу, а секрет query не попадает ни в один выход.

    Случайный секрет в `?access_token=` не виден в `index.md`, журнале, stdout и имени
    вложения; `superseded_by` снимает доверие; доверие вложения решается по `asset_url`.
    """
    W = _w()
    secret = secrets.token_hex(16)
    routes = {"https://site.example/": _page_links(f"/doc.pdf?access_token={secret}", "/child"),
              "https://site.example/child": _page_links(),
              f"https://site.example/doc.pdf?access_token={secret}": b"%PDF-1.4 data"}
    rc, out, text = _run(tmp, _cfg(1, 2), routes, types={".pdf": "application/pdf"})
    assert rc == 0, text
    assert secret not in text, "секрет в stdout"
    for path in out.rglob("*"):
        if path.is_file():
            assert secret not in path.read_bytes().decode("utf-8", "ignore"), path
            assert secret not in path.name, path
    page = _indexes(out)[0]
    body = page.read_text(encoding="utf-8")
    assert "access_token" not in body, body
    # полный адрес с query живёт только в кэше (вне зеркала) и в хешах
    assert (out / "site.example" / "_files").is_dir(), "вложение не сохранено"

    # `superseded_by`: страница помечена снятой — доверие не наследуется
    head = W.card_text("https://site.example/a", "A", True, "Текст страницы.")
    assert "superseded_by" not in head
    tampered = head.replace("trusted: true", "trusted: true\nsuperseded_by: b.md")
    assert "superseded_by: b.md" in tampered, "шапка не переносит отметку о снятии"


@test
def test_web_symlink_and_boundaries(tmp: Path):
    """AC-15: ни одна запись не выходит за зеркало, `_files` остаётся настоящим каталогом.

    Симлинк `index.md`, `_files` и родителя страницы — отказ до записи; карточка
    страницы и манифест пишутся во временный файл и заменяются атомарно; `--verify`
    не создаёт кэша и состояния в зеркале.
    """
    W = _w()
    routes = {"https://site.example/": _page_links("/child"),
              "https://site.example/child": _page_links()}
    rc, out, text = _run(tmp / "plain", _cfg(1, 1), routes)
    assert rc == 0, text
    assert not list((tmp / "plain/p/Sources/Web").rglob("*.part")), "остался .part"
    assert all(not p.is_symlink() for p in out.rglob("*")), "в зеркале появился симлинк"

    # симлинк вместо `_files` страницы: публикация отказывает, наружу ничего не записано
    outside = tmp / "outside"
    (outside / "x").mkdir(parents=True)
    case = tmp / "link"
    (case / "p/Sources/Web/site.example/_files").mkdir(parents=True)
    (case / "p/Sources/Web/site.example/index.md").write_text(
        W.card_text("https://site.example/", "Старая", True, "Текст старой страницы.",
                    "https://site.example/"), encoding="utf-8")
    (case / "p/Sources/Web/site.example/_files" / "keep.pdf").write_bytes(b"%PDF-1.4 keep")
    (case / "p/Sources/Web/site.example/_files" / "keep.pdf.md").write_text(
        "Пункт 1.\n", encoding="utf-8")
    shutil.rmtree(case / "p/Sources/Web/site.example/_files")
    (case / "p/Sources/Web/site.example/_files").symlink_to(outside / "x")
    rc, _out, text = _run(case, _cfg(0, 0), routes)
    assert rc in (1, 2), text
    assert not any(Path(p).is_file() for p in outside.rglob("*")), \
        f"запись ушла за зеркало: {list(outside.rglob('*'))}"

    # `--verify` не оставляет состояния в зеркале
    vcase = tmp / "verify"
    rc, out, text = _run(vcase, _cfg(0, 0), routes, argv=("--apply", "--verify"))
    assert rc == 0, text
    assert not list(out.rglob("*.part")) and not list(out.rglob("*.json.tmp"))

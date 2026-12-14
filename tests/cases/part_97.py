"""Проверки движка Aurora, часть 97: сервер панели отдаёт находки по длине путей вместе с записью.

Каркас и помощники — tests/harness.py. Запись «Настройки проекта» (форма `/api/setup`, текст
конфига `/api/config`, модули источников `/api/sources`) отвечает как раньше и добавляет
`path_findings`: строки конфига, которым на Windows, macOS или Linux не хватит места под путь.
Находка не блокирует запись — конфиг записан, а ответ называет строку; слова подписей страница
берёт из каталога языка, поэтому в ответе нет русских подписей. Сети и настоящего домашнего
каталога проверки не касаются.
"""
from __future__ import annotations

from pathlib import Path
import importlib
import json
import os
import re
import subprocess
import sys
import textwrap

from harness import KIT, SCRIPTS, make_project, set_home, test  # noqa: F401

LONG_OUT = "/".join(["папка"] * 40)          # 239 знаков: вместе с корнем-допущением Windows не создаётся


def _ck():
    for p in (str(SCRIPTS), str(KIT / "cockpit")):
        if p not in sys.path:
            sys.path.insert(0, p)
    return importlib.import_module("aurora_cockpit")


def _long_project(tmp: Path) -> Path:
    root = make_project(tmp)
    cfg = root / "aurora.config.yaml"
    cfg.write_text(cfg.read_text(encoding="utf-8") + f"artifacts:\n  ac:\n    out: {LONG_OUT}\n", encoding="utf-8")
    return root


@test
def test_saving_the_project_form_answers_with_the_path_findings_and_still_saves(tmp: Path):
    """Форма записала настройки и вернула находки: строка названа, запись не заблокирована, подписей по-русски нет."""
    restore = set_home(tmp / "home")
    try:
        ck = _ck()
        root = _long_project(tmp)
        r = ck.Handler._run_setup(None, str(root), {"name": "Другое имя"})
        assert r.get("ok") and "error" not in r, r
        assert 'name: "Другое имя"' in (root / "aurora.config.yaml").read_text(encoding="utf-8"), "запись выполнена"
        found = r["path_findings"]
        assert found["lines"] == 1, found
        want = os.path.abspath(root) if os.name == "nt" else "C:\\Users\\username\\Documents\\Projects\\project"
        assert found["models"]["windows"] == want, found["models"]
        f = found["findings"][0]
        assert f["key"] == "artifacts:ac" and f["where"] == ["artifacts", "ac", "out"], f
        assert f["system"] == "windows" and f["limit"] == 247 and f["kind"] in ("dir", "prefix"), f
        assert f["length"] > 247 and f["cfg_line"] > 0 and f["root_len"] > 0, f
        assert "line" not in f and "source" not in f, "русские подписи страница берёт из каталога"
        assert not re.search("[А-Яа-яЁё]", json.dumps({k: v for k, v in f.items() if k not in ("sample", "root")},
                                                     ensure_ascii=False)), f
        (tmp / "второй").mkdir()
        clean = ck.Handler._run_setup(None, str(make_project(tmp / "второй")), {"name": "Чистый"})
        assert clean["ok"] and clean["path_findings"]["findings"] == [], clean
    finally:
        restore()


@test
def test_saving_the_config_text_answers_with_the_path_findings(tmp: Path):
    """Текст конфига записан как был, ответ несёт находки; повторное сохранение без правок — тоже."""
    restore = set_home(tmp / "home")
    try:
        ck = _ck()
        root = _long_project(tmp)
        cfg = root / "aurora.config.yaml"
        text = cfg.read_text(encoding="utf-8")
        first = ck.Handler._write_config(None, str(root), text + "\n# правка\n")
        assert first["ok"] and first["path_findings"]["lines"] == 1, first
        again = ck.Handler._write_config(None, str(root), text + "\n# правка\n")
        assert again.get("unchanged") and again["path_findings"]["lines"] == 1, again
        assert "# правка" in cfg.read_text(encoding="utf-8")
        short = ck.Handler._write_config(None, str(root), text.replace(LONG_OUT, "Artifacts/ac"))
        assert short["ok"] and short["path_findings"]["findings"] == [] and short["path_findings"]["lines"] == 0, short
    finally:
        restore()


@test
def test_a_failing_path_check_never_breaks_the_save(tmp: Path):
    """Проверка длины путей упала — запись всё равно ответила «ok», находок нет, отметка о сбое проверки есть."""
    restore = set_home(tmp / "home")
    ck = _ck()
    real = ck.PB.assess
    try:
        root = make_project(tmp)

        def boom(project):
            raise RuntimeError("сбой проверки")
        ck.PB.assess = boom
        r = ck.Handler._write_config(None, str(root), (root / "aurora.config.yaml").read_text(encoding="utf-8") + "# x\n")
        assert r["ok"] and r["path_findings"]["findings"] == [] and r["path_findings"]["failed"] is True, r
    finally:
        ck.PB.assess = real
        restore()


@test
def test_the_panel_has_a_read_only_route_for_the_path_check(tmp: Path):
    """`GET /api/paths` отдаёт проверку проекта без записи; страница обходит его в английском режиме."""
    src = (KIT / "cockpit" / "aurora_cockpit.py").read_text(encoding="utf-8")
    assert 'u.path == "/api/paths"' in src and "path_findings(project)" in src
    crawl = (KIT / "tests" / "cases" / "part_16.py").read_text(encoding="utf-8")
    assert '"/api/paths"' in crawl, "новый путь обязан быть в обходе английского режима"
    restore = set_home(tmp / "home")
    try:
        ck = _ck()
        root = _long_project(tmp)
        before = sorted(str(p.relative_to(root)) for p in root.rglob("*"))
        got = ck.path_findings(str(root))
        assert got["findings"] and got["lines"] == 1
        assert before == sorted(str(p.relative_to(root)) for p in root.rglob("*")), "проверка ничего не пишет"
    finally:
        restore()


# --- RFC 0019, B3: схема 2 в форме и API -------------------------------------

def _setup(ck, root: Path, answers: dict) -> dict:
    return ck.Handler._run_setup(None, str(root), answers)


def _json_call(ck, tmp: Path, root: Path):
    from http.server import ThreadingHTTPServer
    import http.client
    import threading
    import urllib.parse

    srv = ThreadingHTTPServer(("127.0.0.1", 0), ck.Handler)
    srv.roots = [str(tmp)]
    threading.Thread(target=srv.serve_forever, daemon=True).start()

    def call(method: str, path: str, body=None):
        conn = http.client.HTTPConnection("127.0.0.1", srv.server_address[1], timeout=30)
        headers = {"X-Aurora-Token": ck.TOKEN}
        data = None
        if body is not None:
            data = json.dumps(body, ensure_ascii=False).encode("utf-8")
            headers["Content-Type"] = "application/json"
        conn.request(method, path, body=data, headers=headers)
        res = conn.getresponse()
        raw = res.read().decode("utf-8", "replace")
        try:
            return res.status, json.loads(raw)
        except ValueError:
            return res.status, {"raw": raw}
    return srv, call, urllib.parse.urlencode


@test
def test_web_setup_keeps_a_seed_only_in_the_cache_and_answers_redacted(tmp: Path):
    """Полный URL seed уходит только в `.aurora/cache/web_seeds.json`.

    Ответ формы, лог, конфиг и `GET /api/config` называют лишь `scheme://host/path`
    и HMAC `seed_query_sha256`; неизвестные ключи записи и блока остаются на месте.
    """
    restore = set_home(tmp / "home")
    try:
        ck = _ck()
        root = make_project(tmp)
        cfg = root / "aurora.config.yaml"
        cfg.write_text(cfg.read_text(encoding="utf-8")
                       + "web:\n  schema: 2\n  custom_global: keep\n  pages: []\n",
                       encoding="utf-8")
        seed = "https://example.com/dir/doc?access_token=SECRET&x=1#frag"
        redacted = "https://example.com/dir/doc"
        if os.name == "nt":
            # Отключение наследования не удаляет уже явный ACE другой группы.
            state = root / ".aurora/state"
            state.mkdir(parents=True, exist_ok=True)
            subprocess.run(["icacls", str(state), "/inheritance:d", "/grant", "*S-1-5-32-545:(OI)(CI)(RX)"],
                           check=True, capture_output=True)
        r = _setup(ck, root, {
            "web_pages": [{"url": seed, "trusted": True}],
            "web_page_options": {redacted: {
                "depth": 2, "width": 3, "domain": "registrable", "feed": True,
                "max_pages": 200, "max_assets": 2000, "max_total_mb": 512,
                "max_disk_mb": 16384, "max_minutes": 60, "custom_page": "keep",
            }},
            "web_max_pages": "999", "web_max_assets": "4000", "web_max_total_mb": "1024",
            "web_max_minutes": "90", "web_max_requests": "7000", "web_max_disk_mb": "12000",
            "web_max_convert_files": "100", "web_max_convert_minutes": "10",
            "web_max_unpacked_mb": "200", "web_max_memory_mb": "512",
            "web_max_crawl_delay": "5", "web_allow_proxy": True,
            "web_allow_private": ["intra.example"],
        })
        assert r.get("ok") and "error" not in r, r
        text = cfg.read_text(encoding="utf-8")
        assert "SECRET" not in text and "SECRET" not in "\n".join(r.get("log") or []), r
        assert f"url: {redacted}" in text and "custom_page:" in text and "keep" in text, text
        assert "custom_global: keep" in text, "неизвестный ключ блока потерян"
        assert not re.search(r"^\s*robots\s*:", text, re.M), "ключ robots не должен появиться"
        for needle in ("max_pages: 999", "max_requests: 7000", "allow_proxy: true",
                       "allow_private: [intra.example]"):
            assert needle in text, (needle, text)

        AS = ck.AS
        row = AS.read_config(cfg)["web_page_rows"][0]
        assert row["url"] == redacted and row["depth"] == 2 and row["width"] == 3, row
        assert row["domain"] == "registrable" and row["feed"] is True and row["max_pages"] == 200, row
        qhash = row["seed_query_sha256"]
        assert re.fullmatch(r"[0-9a-f]{64}", qhash or ""), qhash

        key_path = root / ".aurora/state/web_query.key"
        assert key_path.stat().st_size == 32
        cache_path = root / ".aurora/cache/web_seeds.json"
        if os.name == "nt":
            from web_winfs import user_sid

            sid = user_sid()
            saved_acl = tmp / "dacl.txt"
            for path in (key_path.parent, key_path, cache_path):
                subprocess.run(["icacls", str(path), "/save", str(saved_acl)], check=True, capture_output=True)
                sddl = next(line for line in saved_acl.read_text(encoding="utf-16-le").splitlines() if line.startswith("D:"))
                match = re.fullmatch(r"D:P(?:AI)?\(A;(?:OICI)?;FA;;;([^()]+)\)", sddl)
                assert match and (match[1] == sid or match[1] == "LA" and sid.endswith("-500")), sddl
        else:
            assert (key_path.stat().st_mode & 0o777) == 0o600
            assert (key_path.parent.stat().st_mode & 0o777) == 0o700
        cache = json.loads(cache_path.read_text(encoding="utf-8"))
        # Синк читает файл плоским словарём (`web_export.py`), обёртку не понимает.
        assert cache[AS.web_seed_key(redacted, qhash)] == seed, cache
        if os.name == "nt":
            W = importlib.import_module("web_export")
            stored_key = key_path.read_bytes()
            cwd = Path.cwd()
            os.chdir(root)
            try:
                assert W.load_query_key(create=False) == stored_key
                for path in (key_path.parent, key_path):
                    subprocess.run(["icacls", str(path), "/grant", "*S-1-5-32-545:(R)"],
                                   check=True, capture_output=True)
                    assert AS.load_web_query_key(root, create=True) is None, "явный доступ группы принят"
                    assert W.load_query_key(create=True) == b"", "sync принял открытый ключ"
                    assert key_path.read_bytes() == stored_key, "ключ заменён после отказа"
                    subprocess.run(["icacls", str(path), "/remove:g", "*S-1-5-32-545"],
                                   check=True, capture_output=True)
            finally:
                os.chdir(cwd)
        else:
            os.chmod(key_path, 0o644)
            assert AS.load_web_query_key(root, create=False) is None, "ключ 0644 принят"
    finally:
        restore()


@test
def test_web_seed_storage_refuses_redirected_windows_project_state(tmp: Path):
    if os.name != "nt":
        from unittest import SkipTest

        raise SkipTest("Windows junction fixture")
    AS = _ck().AS
    root, outside = tmp / "project", tmp / "outside"
    root.mkdir()
    outside.mkdir()
    for component in (root / ".aurora", root / ".aurora" / "state", root / ".aurora" / "cache"):
        component.parent.mkdir(exist_ok=True)
        subprocess.run(["cmd.exe", "/d", "/c", "mklink", "/J", str(component), str(outside)],
                       check=True, capture_output=True)
        try:
            if component.name != "cache":
                assert AS.load_web_query_key(root, create=True) is None
            if component.name != "state":
                assert not AS.save_web_seed_cache(root, {"https://example.test/#-": "https://example.test/"})
            assert list(outside.iterdir()) == [], "произошла запись за пределами проекта"
        finally:
            component.rmdir()
    (outside / "actual").mkdir()
    alias = tmp / "prefix"
    subprocess.run(["cmd.exe", "/d", "/c", "mklink", "/J", str(alias), str(outside)],
                   check=True, capture_output=True)
    try:
        assert AS.load_web_query_key(alias / "actual", create=True) is None
        assert not AS.save_web_seed_cache(alias / "actual", {"https://example.test/#-": "https://example.test/"})
        assert not (outside / "actual" / ".aurora").exists()
    finally:
        alias.rmdir()


@test
def test_web_setup_updates_an_unknown_page_key_without_duplicating_it(tmp: Path):
    """Неизвестный ключ записи переживает повторное сохранение один раз и с новым значением."""
    restore = set_home(tmp / "home")
    try:
        ck = _ck()
        root = make_project(tmp)
        cfg = root / "aurora.config.yaml"
        url = "https://a.example/x"
        for value in ("keep", "next"):
            r = _setup(ck, root, {
                "web_pages": [{"url": url}],
                "web_page_options": {url: {"custom_page": value}},
            })
            assert r.get("ok"), r
        text = cfg.read_text(encoding="utf-8")
        assert text.count("custom_page:") == 1 and "next" in text, text
        row = ck.AS.read_config(cfg)["web_page_rows"][0]
        assert [line.strip() for line in row["_extra"]] == ['custom_page: "next"'], row
    finally:
        restore()


@test
def test_web_seed_without_query_keeps_null_hash_and_survives_repeat_save(tmp: Path):
    """Seed без query: в конфиге `seed_query_sha256: null`, повторная запись не плодит «null»-хеш."""
    restore = set_home(tmp / "home")
    try:
        ck = _ck()
        root = make_project(tmp)
        cfg = root / "aurora.config.yaml"
        r = _setup(ck, root, {"web_pages": [{"url": "https://b.example/plain", "trusted": True}]})
        assert r.get("ok"), r
        text = cfg.read_text(encoding="utf-8")
        assert "url: https://b.example/plain" in text, text
        assert "seed_query_sha256: null" in text, text
        row = ck.AS.read_config(cfg)["web_page_rows"][0]
        assert row["url"] == "https://b.example/plain" and not row["seed_query_sha256"], row
        assert row["depth"] == 2 and row["width"] == 3, row
        assert ck.config_values(text)["web_pages"][0]["seed_query_sha256"] is None
        r = _setup(ck, root, {"web_pages": [{"url": "https://b.example/plain", "trusted": True}]})
        assert r.get("ok"), r
        saved = cfg.read_text(encoding="utf-8")
        assert saved.count("seed_query_sha256: null") == 1 and "null" not in \
            str(ck.AS.read_config(cfg)["web_page_rows"][0]["seed_query_sha256"]), saved
        assert not (root / ".aurora/cache/web_seeds.json").exists(), "seed без query не пишется в кэш"
    finally:
        restore()


@test
def test_web_setup_refuses_bad_values_without_touching_config(tmp: Path):
    """`-1`, `1000`, `abc`, чужой domain и фиксированный memory — код RFC и 400, без записи."""
    restore = set_home(tmp / "home")
    try:
        ck = _ck()
        root = make_project(tmp)
        cfg = root / "aurora.config.yaml"
        before = cfg.read_bytes()
        cases = [
            ({"web_pages": [{"url": "ftp://a.example/x"}]}, "url-invalid"),
            ({"web_pages": [{"url": "https://a.example/x"}],
              "web_page_options": {"https://a.example/x": {"depth": -1}}}, "depth-invalid"),
            ({"web_pages": [{"url": "https://a.example/x"}],
              "web_page_options": {"https://a.example/x": {"width": 1000}}}, "width-invalid"),
            ({"web_pages": [{"url": "https://a.example/x"}],
              "web_page_options": {"https://a.example/x": {"max_pages": "abc"}}}, "limit-invalid"),
            ({"web_pages": [{"url": "https://a.example/x"}],
              "web_page_options": {"https://a.example/x": {"domain": "origin"}}}, "domain-invalid"),
            ({"web_max_memory_mb": "2048"}, "limit-invalid"),
            ({"web_pages": [{"url": "https://user:pw@a.example/x"}]}, "url-invalid"),
            ({"web_allow_private": ["bad host"]}, "limit-invalid"),
            ({"web_allow_private": ["a#b"]}, "limit-invalid"),
            ({"web_allow_private": ["a.example,b.example"]}, "limit-invalid"),
        ]
        for answers, code in cases:
            r = _setup(ck, root, answers)
            assert r.get("code") == code and not r.get("ok"), (code, r)
            assert cfg.read_bytes() == before, f"отказ {code} изменил конфиг"
        assert not (root / ".aurora/state/web_query.key").exists(), "отказ создал ключ"

        real = ck.AS.load_web_query_key
        ck.AS.load_web_query_key = lambda project, create=True: None
        try:
            r = _setup(ck, root, {"web_pages": [{"url": "https://a.example/x?token=SECRET"}]})
            assert r.get("code") == "seed-secret-missing" and not r.get("ok"), r
            assert cfg.read_bytes() == before
            text = cfg.read_text(encoding="utf-8") + "\nweb:\n  schema: 2\n  pages:\n" \
                "    - url: https://a.example/x?token=SECRET\n      trusted: true\n"
            r = ck.Handler._write_config(None, str(root), text)
            assert r.get("code") == "seed-secret-missing" and not r.get("ok"), r
            assert cfg.read_bytes() == before, "отказ ключа записал конфиг"
        finally:
            ck.AS.load_web_query_key = real
    finally:
        restore()


@test
def test_web_old_schema_round_trip_redacts_and_keeps_unknown_keys(tmp: Path):
    """Старый `depth: 3/max_pages: 60` открывается как 2/60/same_origin и переживает сохранение формы."""
    restore = set_home(tmp / "home")
    try:
        ck = _ck()
        root = make_project(tmp)
        cfg = root / "aurora.config.yaml"
        cfg.write_text(cfg.read_text(encoding="utf-8") + textwrap.dedent("""\
            web:
              depth: 3
              max_pages: 60
              feed: true
              robots: false
              custom_global: keep
              pages:
                - url: https://a.example:443/x?token=SECRET
                  trusted: true
                  custom: keep
            """), encoding="utf-8")
        old = cfg.read_text(encoding="utf-8")
        values = ck.config_values(old)
        options = values["web_page_options"]["https://a.example/x"]
        assert values["web_schema"] == "2" and options["depth"] == 2, options
        assert options["width"] == 60 and options["domain"] == "same_origin", options
        assert options["feed"] is True and options["max_pages"] == 60, options
        redacted = ck.AS.redact_config_text(old)
        assert "SECRET" not in redacted and "https://a.example/x" in redacted, redacted
        prepared = ck.AS.prepare_config_text(root, redacted)
        assert re.search(r"seed_query_sha256: [0-9a-f]{64}", prepared), prepared

        srv, call, enc = _json_call(ck, tmp, root)
        try:
            st, got = call("GET", "/api/config?" + enc({"project": str(root)}))
            assert st == 200 and "SECRET" not in got["text"], (st, got)
            assert got["values"]["web_page_options"]["https://a.example/x"]["depth"] == 2, got["values"]

            st, bad = call("POST", "/api/setup", {
                "project": str(root),
                "web_pages": [{"url": "https://a.example/x"}],
                "web_page_options": {"https://a.example/x": {"depth": -1}},
            })
            assert st == 400 and bad.get("code") == "depth-invalid", (st, bad)
            assert cfg.read_text(encoding="utf-8") == old, "400 изменил конфиг"

            st, saved = call("POST", "/api/setup", {
                "project": str(root),
                "web_pages": [{"url": "https://a.example/x", "trusted": True}],
            })
            assert st == 200 and saved.get("ok"), (st, saved)
            text = cfg.read_text(encoding="utf-8")
            assert "SECRET" not in text and "url: https://a.example/x" in text, text
            assert "depth: 2" in text and "width: 60" in text and "domain: same_origin" in text, text
            assert "max_pages: 60" in text and "custom: keep" in text, text
            assert "custom_global: keep" in text and "robots:" not in text, text
            assert re.search(r"seed_query_sha256: [0-9a-f]{64}", text), text

            st, got = call("GET", "/api/config?" + enc({"project": str(root)}))
            assert st == 200 and "SECRET" not in got["text"], (st, got)
            assert got["values"]["web_page_options"][
                next(k for k in got["values"]["web_page_options"] if k.startswith("https://a.example/x#"))
            ]["depth"] == 2

            full = text.replace("https://a.example/x", "https://a.example/x?token=SECRET2", 1)
            cfg.write_text(full, encoding="utf-8")
            st, wrote = call("POST", "/api/config", {"project": str(root), "text": full})
            assert st == 200 and wrote.get("ok"), (st, wrote)
            text = cfg.read_text(encoding="utf-8")
            assert "SECRET2" not in text and "url: https://a.example/x" in text, text
            # Копия «до» рядом с конфигом тоже не возвращает query в git.
            bak = Path(str(cfg) + ".bak")
            assert bak.is_file() and "SECRET2" not in bak.read_text(encoding="utf-8"), bak
            shown = json.dumps(ck.config_values(full), ensure_ascii=False)
            assert "SECRET2" not in shown, shown
            st, got = call("GET", "/api/config?" + enc({"project": str(root)}))
            assert st == 200 and "SECRET2" not in got["text"], (st, got)
            cache = json.loads((root / ".aurora/cache/web_seeds.json").read_text(encoding="utf-8"))
            assert any("SECRET2" in url for url in cache.values()), cache
        finally:
            srv.shutdown()
    finally:
        restore()


@test
def test_web_old_schema_max_pages_zero_means_one_page(tmp: Path):
    """Старый `max_pages: 0` (и отрицательное) значил одну страницу, а не ноль ссылок."""
    ck = _ck()
    for raw in ("0", "-5"):
        text = ("web:\n  depth: 2\n  max_pages: " + raw +
                "\n  pages:\n    - url: https://a.example/x\n      trusted: true\n")
        row = ck.AS.read_web_settings(text)["web_page_rows"][0]
        assert row["width"] == 1 and row["max_pages"] == 1, (raw, row)


@test
def test_web_old_schema_feed_guess_survives_until_the_form_saves(tmp: Path):
    """Старый конфиг без `feed` узнаёт ленту по пути, а явный `feed: false` сильнее догадки."""
    ck = _ck()
    text = ("web:\n  depth: 2\n  pages:\n"
            "    - url: https://a.example/news/x\n      trusted: true\n"
            "    - url: https://a.example/law\n      trusted: true\n"
            "    - url: https://a.example/blog/y\n      trusted: false\n      feed: false\n")
    rows = ck.AS.read_web_settings(text)["web_page_rows"]
    assert [row["feed"] for row in rows] == [True, False, False], rows
    silenced = ck.AS.read_web_settings("web:\n  feed: false\n  pages:\n"
                                      "    - url: https://a.example/news/x\n")
    assert silenced["web_page_rows"][0]["feed"] is False, silenced


@test
def test_web_setup_keeps_two_seeds_with_the_same_redacted_url_apart(tmp: Path):
    """Два seed с одним путём и разным query — две записи и два ключа кэша, не одна."""
    restore = set_home(tmp / "home")
    try:
        ck = _ck()
        root = make_project(tmp)
        cfg = root / "aurora.config.yaml"
        cfg.write_text(cfg.read_text(encoding="utf-8")
                       + "web:\n  schema: 2\n  pages: []\n", encoding="utf-8")
        redacted = "https://a.example/x"
        seed_a, seed_b = redacted + "?token=A", redacted + "?token=B"
        key = ck.AS.load_web_query_key(root, create=True)
        qa, qb = ck.AS.query_sha256(seed_a, key), ck.AS.query_sha256(seed_b, key)
        r = _setup(ck, root, {
            "web_pages": [{"url": seed_a, "trusted": True}, {"url": seed_b, "trusted": False}],
            "web_page_options": {
                f"{redacted}#{qa[:16]}": {"depth": 1},
                f"{redacted}#{qb[:16]}": {"depth": 2},
            },
        })
        assert r.get("ok"), r
        rows = ck.AS.read_config(cfg)["web_page_rows"]
        assert len(rows) == 2 and {row["url"] for row in rows} == {redacted}, rows
        assert {row["seed_query_sha256"] for row in rows} == {qa, qb}, rows
        assert {row["depth"] for row in rows} == {1, 2}, rows
        cache = json.loads((root / ".aurora/cache/web_seeds.json").read_text(encoding="utf-8"))
        assert set(cache.values()) == {seed_a, seed_b}, cache
        assert "token=" not in cfg.read_text(encoding="utf-8")
    finally:
        restore()


@test
def test_web_config_editor_round_trip_keeps_the_seed_hash(tmp: Path):
    """Текст из `GET /api/config` (уже без query) можно сохранить: хеш вернётся, seed останется в кэше."""
    restore = set_home(tmp / "home")
    try:
        ck = _ck()
        root = make_project(tmp)
        cfg = root / "aurora.config.yaml"
        seed = "https://example.com/dir/doc?token=SECRET3"
        redacted = "https://example.com/dir/doc"
        cfg.write_text(cfg.read_text(encoding="utf-8")
                       + "web:\n  pages:\n"
                         f"    - url: {seed}\n      trusted: true\n", encoding="utf-8")
        # Так выглядит ответ GET: полного query в тексте нет.
        shown = ck.AS.redact_config_text(cfg.read_text(encoding="utf-8"))
        assert "SECRET3" not in shown and f"url: {redacted}" in shown, shown
        r = ck.Handler._write_config(None, str(root), shown)
        assert r.get("ok"), r
        text = cfg.read_text(encoding="utf-8")
        key = ck.AS.load_web_query_key(root, create=False)
        qhash = ck.AS.query_sha256(seed, key)
        assert "SECRET3" not in text and f"seed_query_sha256: {qhash}" in text, text
        cache = json.loads((root / ".aurora/cache/web_seeds.json").read_text(encoding="utf-8"))
        assert cache.get(f"{redacted}#{qhash}") == seed, cache
        bak = Path(str(cfg) + ".bak").read_text(encoding="utf-8")
        assert "SECRET3" not in bak and qhash in bak, bak
        # Повторное сохранение того же редактированного текста хеш не теряет и не дублирует.
        r = ck.Handler._write_config(None, str(root), ck.AS.redact_config_text(text))
        assert r.get("ok"), r
        after = cfg.read_text(encoding="utf-8")
        assert after.count("seed_query_sha256:") == 1 and qhash in after, after
    finally:
        restore()


@test
def test_web_plain_and_query_seeds_with_one_path_do_not_steal_each_other(tmp: Path):
    """Один путь без query и с query — две записи; перестановка не сливает и не теряет хеш."""
    restore = set_home(tmp / "home")
    try:
        ck = _ck()
        root = make_project(tmp)
        cfg = root / "aurora.config.yaml"
        redacted = "https://a.example/x"
        seed = redacted + "?token=A"
        key = ck.AS.load_web_query_key(root, create=True)
        qhash = ck.AS.query_sha256(seed, key)
        for pages in ([{"url": redacted}, {"url": seed}],
                      [{"url": seed}, {"url": redacted}]):
            r = _setup(ck, root, {"web_pages": pages})
            assert r.get("ok"), r
            rows = ck.AS.read_config(cfg)["web_page_rows"]
            assert len(rows) == 2 and {row["url"] for row in rows} == {redacted}, rows
            assert {row["seed_query_sha256"] for row in rows} == {"", qhash}, rows
        cache = json.loads((root / ".aurora/cache/web_seeds.json").read_text(encoding="utf-8"))
        assert set(cache.values()) == {seed}, cache
        # Текст из `GET /api/config` (хеш только у seed с query) при сохранении
        # не отдаёт простой записи чужой хеш и не теряет хеш seed.
        shown = ck.AS.redact_config_text(cfg.read_text(encoding="utf-8"), key=key)
        r = ck.Handler._write_config(None, str(root), shown)
        assert r.get("ok"), r
        rows = ck.AS.read_config(cfg)["web_page_rows"]
        assert len(rows) == 2 and {row["seed_query_sha256"] for row in rows} == {"", qhash}, rows
    finally:
        restore()


@test
def test_web_panel_clearing_a_query_drops_the_seed_hash(tmp: Path):
    """Если панель убрала query, повторное сохранение не возвращает старый хеш."""
    restore = set_home(tmp / "home")
    try:
        ck = _ck()
        root = make_project(tmp)
        cfg = root / "aurora.config.yaml"
        redacted = "https://a.example/x"
        seed = redacted + "?token=A"
        r = _setup(ck, root, {"web_pages": [{"url": seed}]})
        assert r.get("ok"), r
        key = ck.AS.load_web_query_key(root, create=True)
        qhash = ck.AS.query_sha256(seed, key)
        assert ck.AS.read_config(cfg)["web_page_rows"][0]["seed_query_sha256"] == qhash
        r = _setup(ck, root, {"web_pages": [{"url": redacted, "seed_query_sha256": None}]})
        assert r.get("ok"), r
        rows = ck.AS.read_config(cfg)["web_page_rows"]
        assert len(rows) == 1 and rows[0]["url"] == redacted, rows
        assert rows[0]["seed_query_sha256"] == "", rows
    finally:
        restore()


@test
def test_web_config_editor_clears_a_stale_seed_hash_when_the_url_changes(tmp: Path):
    """Смена адреса в редакторе снимает хеш прежнего seed: он к новому URL не относится."""
    restore = set_home(tmp / "home")
    try:
        ck = _ck()
        root = make_project(tmp)
        cfg = root / "aurora.config.yaml"
        old_url = "https://example.com/dir/doc"
        new_url = "https://example.com/dir/other"
        r = _setup(ck, root, {"web_pages": [{"url": old_url + "?token=SECRET",
                                            "trusted": True}]})
        assert r.get("ok"), r
        shown = ck.Handler._write_config(
            None, str(root), ck.AS.redact_config_text(cfg.read_text(encoding="utf-8")))
        assert shown.get("ok"), shown
        text = ck.AS.redact_config_text(cfg.read_text(encoding="utf-8")).replace(old_url, new_url)
        r = ck.Handler._write_config(None, str(root), text)
        assert r.get("ok"), r
        saved = cfg.read_text(encoding="utf-8")
        assert f"url: {new_url}" in saved and "seed_query_sha256: null" in saved, saved
        assert ck.AS.read_config(cfg)["web_page_rows"][0]["seed_query_sha256"] == "", saved
    finally:
        restore()


@test
def test_web_config_editor_respects_an_explicit_null_seed_hash(tmp: Path):
    """`seed_query_sha256: null` в тексте — это снятый query, а не забытое поле."""
    restore = set_home(tmp / "home")
    try:
        ck = _ck()
        root = make_project(tmp)
        cfg = root / "aurora.config.yaml"
        seed = "https://example.com/dir/doc?token=SECRET4"
        redacted = "https://example.com/dir/doc"
        r = _setup(ck, root, {"web_pages": [{"url": seed, "trusted": True}]})
        assert r.get("ok"), r
        key = ck.AS.load_web_query_key(root, create=False)
        qhash = ck.AS.query_sha256(seed, key)
        shown = ck.AS.redact_config_text(cfg.read_text(encoding="utf-8"), key=key)
        assert qhash in shown, shown
        edited = shown.replace(f"seed_query_sha256: {qhash}", "seed_query_sha256: null")
        r = ck.Handler._write_config(None, str(root), edited)
        assert r.get("ok"), r
        saved = cfg.read_text(encoding="utf-8")
        assert "seed_query_sha256: null" in saved and qhash not in saved, saved
        assert ck.AS.read_config(cfg)["web_page_rows"][0]["seed_query_sha256"] == "", saved
    finally:
        restore()


@test
def test_web_redaction_drops_query_and_fragment_from_a_malformed_url(tmp: Path):
    """Даже неразбираемый адрес не отдаёт наружу query, fragment или userinfo."""
    ck = _ck()
    text = ("web:\n  pages:\n"
            "    - url: not a url?token=SECRET#frag\n      trusted: true\n")
    shown = ck.AS.redact_config_text(text)
    assert "SECRET" not in shown and "frag" not in shown, shown
    assert ck.AS._redacted_url("https://user:pw@example.com/x?token=S") == ""

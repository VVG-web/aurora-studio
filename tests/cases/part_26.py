"""Проверки движка Aurora, часть 26: роли по делу, своя модель, MCP Авроры для ботов,
публикация в Jira по шагам, Аврора в ассистентах машины (1.162.0).

Каркас и помощники — tests/harness.py. Промпт бота ревью ссылался на команды `next`,
`note`, `score`, `submit`, переменные окружения и прямые REST-запросы, которых у бота нет;
роли моделей назывались не по делу; выбор модели в «Спросить» с 1.153.0 молча не действовал;
строка «Atlassian MCP в Cursor» проверяла настройку чужого редактора.
"""
from __future__ import annotations

from pathlib import Path
import json
import os
import sys

from harness import (KIT, SCRIPTS, kit_with_mcp, make_project, run_node, set_home,
                     test)  # noqa: F401

COCKPIT = KIT / "cockpit"


def _path():
    for p in (str(SCRIPTS), str(COCKPIT)):
        if p not in sys.path:
            sys.path.insert(0, p)


def _cfg():
    _path()
    import agent_core as AG
    import model_config as MC
    data = MC.normalize({
        "providers": [{"id": "gw1", "name": "Шлюз", "url": "http://gw1.example.com/v1"},
                      {"id": "gw2", "name": "Запасной", "url": "http://gw2.example.com/v1"}],
        "capabilities": {"llm": {"roles": [
            {"id": "worker", "name": "Разбор и тезисы",
             "backends": [{"provider": "gw1", "model": "big"}, {"provider": "gw2", "model": "small"}]},
            {"id": "qa", "name": "Мой Момус", "backends": [{"provider": "gw2", "model": "small"}]}]}}})[0]
    return AG, MC, data


@test
def test_engine_roles_are_named_by_what_they_do(_t):
    """Не переименованная человеком роль получает имя по делу; своё имя человека не трогаем."""
    _AG, MC, data = _cfg()
    roles = {r["id"]: r["name"] for r in data["capabilities"]["llm"]["roles"]}
    assert roles["worker"] == "Писатель: разбор, тезисы, ответы", roles
    assert roles["qa"] == "Мой Момус", "своё имя роли человека переписано"
    assert roles["critic"] == "Критик: проверка решений" and roles["planner"].startswith("Планировщик:")
    assert dict(MC.ENGINE_ROLES["llm"])["qa"] == "Момус: проверка опоры и ревью"


@test
def test_a_pinned_model_answers_alone_without_spares(_t):
    """«Провайдер/модель» — ровно эта модель для названной роли, без запасных; чужой провайдер
    — отказ; список выбора — модели ролей по провайдерам."""
    AG, MC, data = _cfg()
    cfg = MC.to_config(data)
    choices = AG.model_choices(cfg)
    assert [(c["provider"], c["models"]) for c in choices] == [("gw1", ["big"]), ("gw2", ["small"])]
    pinned = AG.pin_model(cfg, "gw2/any-model:7b", ("worker",))
    chain = AG.role_chain(pinned, "worker")
    assert len(chain) == 1 and chain[0]["model"] == "any-model:7b" and chain[0]["n"] == 2
    assert chain[0]["fallback"] is False and pinned["pinned"] == "gw2/any-model:7b"
    assert len(AG.role_chain(cfg, "worker")) == 2, "закрепление испортило исходную настройку"
    assert AG.role_chain(pinned, "qa") == AG.role_chain(cfg, "qa"), "Момус потерял свою роль"
    for bad in ("nope/x", "gw1", "/x"):
        try:
            AG.pin_model(cfg, bad)
        except ValueError:
            continue
        raise AssertionError(f"«{bad}» принят как модель")
    src = (KIT / "scripts/agent_runner.py").read_text(encoding="utf-8")
    assert '"--role"' in src and "momus=not a.no_momus, role=role" in src


@test
def test_a_bot_can_pick_a_model_instead_of_a_role(tmp: Path):
    """Поле `model` бота: переживает запись и чтение, неизвестный провайдер — блокирующее
    замечание, прогон идёт ровно этой моделью."""
    _path()
    import agent_core as AG
    import bots as B
    _a, MC, data = _cfg()
    p = tmp / "proj"
    p.mkdir()
    (p / "aurora.config.yaml").write_text("project:\n  name: Demo\n", encoding="utf-8")
    r = B.create(p, "Обзор", {"model": "gw1/qwen/qwen3:32b"}, "Сделай обзор")
    meta = B.read(p, r["file"])["meta"]
    assert meta["model"] == "gw1/qwen/qwen3:32b", meta
    saved = (B.model_choices, B.llm_roles, AG.config, AG.call_role, AG.venv_status)
    seen = {}
    B.model_choices = lambda: AG.model_choices(MC.to_config(data))
    B.llm_roles = lambda: [{"id": "worker", "name": "", "models": ["big"]}]
    AG.config = lambda: MC.to_config(data)
    AG.venv_status = lambda: (True, "")

    def fake(cfg, role, messages, **kw):
        seen["chain"] = [(b["provider"], b["model"]) for b in AG.role_chain(cfg, role)]
        return {"ok": True, "text": "готово", "model": "m", "via": "pydantic_ai", "tools_called": []}
    AG.call_role = fake
    try:
        probs = B.validate(p, {**meta, "model": "nope/x"}, "x", mcp=[], skills=[])
        assert any(x["code"] == "model_unknown" for x in probs) and "model_unknown" in B.BLOCKING
        res = B.run(p, r["file"], say=lambda s: None)
        assert res["ok"], res
        assert seen["chain"] == [("gw1", "qwen/qwen3:32b")], seen
        report = (p / res["report"]).read_text(encoding="utf-8")
        assert "«gw1/qwen/qwen3:32b» (выбрана, без запасных)" in report
    finally:
        B.model_choices, B.llm_roles, AG.config, AG.call_role, AG.venv_status = saved


def _mcp(project, name, args):
    _path()
    import aurora_mcp as M
    try:
        return M.call_tool(str(project), name, args), False
    except M.ToolError as e:
        return str(e), True


@test
def test_the_aurora_mcp_gives_bots_time_memory_and_a_lock(tmp: Path):
    """Время, память между прогонами и замок — инструменты MCP Авроры; бот видит сервер
    `aurora` среди своих, а свой одноимённый сервер человека сильнее встроенного."""
    root = make_project(tmp)
    _path()
    import agent_core as AG
    import aurora_mcp as M
    names = {t["name"] for t in M.TOOLS}
    for need in ("time_now", "state_get", "state_put", "lock_acquire", "review_page",
                 "review_score", "jira_search", "jira_publish", "confluence_find",
                 "confluence_page", "atlassian_check"):
        assert need in names, need
        assert any(t["name"] == need and "project" in t["inputSchema"]["required"]
                   for t in M.TOOLS_ALL), f"{need} без проекта в режиме «все проекты»"
    out, err = _mcp(root, "time_now", {})
    assert not err and "utc" in json.loads(out)
    assert _mcp(root, "state_put", {"space": "бот", "key": "ABC-1", "value": {"step": 2}})[0].startswith("Сохранено")
    assert json.loads(_mcp(root, "state_get", {"space": "бот", "key": "ABC-1"})[0]) == {"step": 2}
    assert "ABC-1" in _mcp(root, "state_list", {"space": "бот"})[0]
    assert _mcp(root, "state_delete", {"space": "бот", "key": "ABC-1"})[0].startswith("Удалено")
    assert _mcp(root, "lock_acquire", {"name": "ревью", "minutes": 5})[0].startswith("Замок")
    text, err = _mcp(root, "lock_acquire", {"name": "ревью"})
    assert err and "занят" in text, "второй прогон взял занятый замок"
    assert _mcp(root, "lock_release", {"name": "ревью"})[0].startswith("Замок")
    assert (root / ".aurora/state/mcp").is_dir(), "память не в состоянии движка (вне git)"
    servers = AG.mcp_config(str(root), with_aurora=True)["mcpServers"]
    assert "aurora" in servers and "--project" in servers["aurora"]["args"]
    assert AG.mcp_config(str(root)) == {}, "встроенный сервер появился без просьбы"
    # своё определение сервера с тем же именем сильнее встроенного — но только из кита
    (root / "mcp.json").write_text(json.dumps({"mcpServers": {"aurora": {"command": "theirs"}}}),
                                   encoding="utf-8")
    assert AG.mcp_config(str(root), with_aurora=True)["mcpServers"]["aurora"]["command"] != "theirs", \
        "mcp.json проекта подменил встроенный сервер Авроры"
    kit_with_mcp(tmp, {"aurora": {"command": "mine"}})
    assert AG.mcp_config(str(root), with_aurora=True)["mcpServers"]["aurora"]["command"] == "mine"


@test
def test_review_tools_score_by_the_template_and_one_run_counts(tmp: Path):
    """Ревью: чек-лист и оценка готовых ответов — кодом по шаблону; один годный прогон
    засчитывается (до 1.162.0 `--runs 1` давал «не определено» на каждый вопрос)."""
    root = make_project(tmp)
    _path()
    import review_run as R
    import shutil
    shutil.copy(KIT / "scaffold/TemplatesCommon/review_v2.1.md", root / "TemplatesCommon" / "review_v2.1.md")
    (root / "AuroraKnowledgeDB/meta/aurora_version.txt").write_text("1.162.0\n", encoding="utf-8")
    out, err = _mcp(root, "review_checklist", {"profile": "us"})
    assert not err and json.loads(out)["questions"][0]["id"] == "US-01", out[:200]
    out, err = _mcp(root, "review_score", {"profile": "us", "answers": {
        "US-01": {"v": "yes"}, "US-02": {"v": "no", "evidence": "цитата", "fix": "так"}}})
    data = json.loads(out)
    assert not err and data["summary"].startswith("AI review result") and "US-02" in data["failed_questions"]
    cl = R.load_checklist(str(root / "TemplatesCommon" / "review_v2.1.md"))
    ids = [c["id"] for c in cl["profiles"]["us"] if c["decider"] != "код"]
    run = {"ok": True, "checks": {i: {"v": "yes", "evidence": "", "fix": ""} for i in ids}}
    votes = R.vote(cl, "us", [run], {"marks": [], "candidates": []})
    assert all(votes[i]["v"] == "yes" for i in ids), "один прогон дал «не определено»"
    abstain = {"ok": True, "checks": {i: {"v": "unknown", "evidence": "", "fix": ""} for i in ids}}
    two = R.vote(cl, "us", [run, abstain], {"marks": [], "candidates": []})
    assert two[ids[0]]["v"] == "unknown", "при двух прогонах один голос решил вопрос"


@test
def test_jira_publish_goes_step_by_step_and_needs_permission(tmp: Path):
    """Публикация: вложение → комментарий → метки; не легло вложение — метки не трогаются;
    повтор не грузит то же вложение; запись — только с разрешения кита; пробный прогон —
    всегда."""
    root = make_project(tmp)
    _path()
    import atlassian_ops as A
    cfg = root / "aurora.config.yaml"
    base = cfg.read_text(encoding="utf-8")
    req = {"op": "jira_publish", "issue": "ABC-7", "content": "отчёт", "filename": "r.md",
           "comment": "итог", "labels_add": ["done"], "labels_remove": ["todo"]}
    try:
        A.run(dict(req), str(root))
        raise AssertionError("записал без разрешения кита")
    except A.OpError as e:
        assert "jira_write" in str(e)
    # Запись выдаёт кит: строка проекта без права кита ничего не включает (BL-SEC-12, SEC-02).
    cfg.write_text(base + "\nmcp:\n  jira_write: true\n", encoding="utf-8")
    assert A.settings(str(root))["jira_write"] is False, "проект из git включил запись в Jira"
    try:
        A.run(dict(req), str(root))
        raise AssertionError("записал по строке проекта без права кита")
    except A.OpError as e:
        assert "кит" in str(e) and "проект её не просит" not in str(e), e
    cfg.write_text(base, encoding="utf-8")
    kit_with_mcp(tmp, permissions={"jira_write": True})
    assert A.settings(str(root))["jira_write"] is True, "право кита не включило запись без просьбы проекта"
    cfg.write_text(base + "\nmcp:\n  jira_write: false\n", encoding="utf-8")
    assert A.settings(str(root))["jira_write"] is True, "проект сузил право кита: решает один кит"
    cfg.write_text(base, encoding="utf-8")
    calls = []

    class Fake:
        def __init__(self, fail=None, have=()):
            self.fail, self.have = fail, list(have)

        def get(self, path):
            return {"fields": {"attachment": [{"filename": n} for n in self.have]}}

        def send(self, method, path, body=None, files=None, timeout=30):
            what = "attach" if files else "comment" if path.endswith("/comment") else "labels"
            calls.append(what)
            if what == self.fail:
                import urllib.error
                raise urllib.error.HTTPError(path, 500, "boom", {}, None)
            return {}
    saved = A.jira
    try:
        A.jira = lambda root="": Fake()
        dry = A.run({**req, "dry_run": True}, str(root))
        assert dry["ok"] and not calls and len(dry["steps"]) == 3, dry
        out = A.run(dict(req), str(root))
        assert out["ok"] and calls == ["attach", "comment", "labels"], (out, calls)
        calls.clear()
        A.jira = lambda root="": Fake(fail="attach")
        out = A.run(dict(req), str(root))
        assert not out["ok"] and calls == ["attach"], "метки сменились без вложения"
        calls.clear()
        A.jira = lambda root="": Fake(have=["r.md"])
        out = A.run(dict(req), str(root))
        assert out["ok"] and calls == ["comment", "labels"], "то же вложение загружено второй раз"
    finally:
        A.jira = saved
        cfg.write_text(base, encoding="utf-8")


@test
def test_publish_and_bot_attachments_share_the_read_boundary(tmp: Path):
    """Вложение в Jira и вложение бота идут через одну границу `read_verdict` (BL-SEC-20, срез 4):
    секреты (файл настроек проекта, `local/mcp.json`, `.pem`, `id_ed25519`, в любом регистре),
    ссылка наружу и ссылка с обычным именем на секрет отказываются, обычный файл из Artifacts и
    отчёт ревью из `.aurora/state/reviews` проходят; у бота секрет — `attachment_secret`."""
    root = make_project(tmp)
    _path()
    import atlassian_ops as A
    import bots as B
    import aurora_common as C
    assert "read_verdict" in A.publish_file.__code__.co_names, "publish_file мимо общей границы"
    (tmp / "outside.txt").write_text("вне проекта", encoding="utf-8")
    secrets = {".env." + "aurora.local": "TOKEN=1", "local/mcp.json": "{}",
               "Artifacts/x.pem": "k", "Artifacts/id_ed25519": "k", "Artifacts/ID_RSA": "k",
               "Artifacts/.ENV": "t", "Artifacts/local/n.md": "служебная"}
    for rel, text in secrets.items():
        f = root / rel
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_text(text, encoding="utf-8")
    (root / "Artifacts" / "report.md").write_text("отчёт", encoding="utf-8")
    saved = root / ".aurora" / "state" / "reviews"
    saved.mkdir(parents=True, exist_ok=True)
    (saved / "r.md").write_text("ревью", encoding="utf-8")
    links = {"Artifacts/plain.md": root / "local" / "mcp.json",       # обычное имя, цель — секрет
             "Artifacts/out.md": tmp / "outside.txt",                 # цель вне проекта
             "Artifacts/.env.md": root / "Artifacts" / "report.md"}   # секретное имя, цель — отчёт
    made = {}
    for rel, target in links.items():
        try:
            os.symlink(target, root / rel)
            made[rel] = target
        except OSError:
            pass                                                      # ссылки недоступны — остальное проверим
    for rel in list(secrets) + list(made):
        for given in (rel, str(root / rel)):
            try:
                A.publish_file(given, str(root))
            except A.OpError:
                continue
            raise AssertionError(f"«{given}» ушёл во вложение Jira")
    data, name = A.publish_file("Artifacts/report.md", str(root))
    assert data == "отчёт".encode("utf-8") and name == "report.md"
    assert A.publish_file(".aurora/state/reviews/r.md", str(root))[1] == "r.md"
    assert A.publish_file(str(root / "Artifacts" / "report.md"), str(root))[1] == "report.md"
    # вложения бота: секрет — attachment_secret, ссылка наружу — файла как бы нет, обычный проходит
    def probs(rel):
        return B.validate(root, {"attachments": [rel]}, "x", mcp=[], skills=[])
    for rel in list(secrets) + [r for r in made if r != "Artifacts/out.md"]:
        got = probs(rel)
        assert [x["code"] for x in got] == ["attachment_secret"], (rel, got)
    if "Artifacts/out.md" in made:
        assert [x["code"] for x in probs("Artifacts/out.md")] == ["attachment_missing"]
    assert probs("Artifacts/report.md") == [], "обычное вложение бота отклонено"
    # граница одна: вердикт общей функции совпадает с решением обоих потребителей
    for rel in secrets:
        assert C.read_verdict(str(root / rel), str(root), strict=True, every_file=True), rel


@test
def test_jira_publish_path_refuses_secrets_and_escapes_cql(tmp: Path):
    """Вложение по path: секреты, файлы вне проекта, ссылки наружу, скрытые файлы, папки не из
    списка и слишком большие файлы отклоняются понятной ошибкой, обычный отчёт проходит; значения
    в CQL экранируются, а ключ раздела проверяется (BL-SEC-11)."""
    root = make_project(tmp)
    _path()
    import atlassian_ops as A
    secret = root / (".env." + "aurora.local")
    secret.write_text("JIRA_PAT=secret", encoding="utf-8")
    (tmp / "outside.txt").write_text("вне проекта", encoding="utf-8")
    (root / "README.md").write_text("корень", encoding="utf-8")
    art = root / "Artifacts"
    art.mkdir(exist_ok=True)
    (art / "report.md").write_text("отчёт", encoding="utf-8")
    (art / ".hidden.md").write_text("скрытый", encoding="utf-8")
    (art / "big.md").write_bytes(b"x" * (A.ATTACH_MAX + 1))
    saved_dir = root / ".aurora" / "state" / "reviews"
    saved_dir.mkdir(parents=True, exist_ok=True)
    (saved_dir / "r.md").write_text("отчёт ревью", encoding="utf-8")
    links = {"out.md": tmp / "outside.txt", "env.md": secret}
    try:
        for name, target in links.items():
            os.symlink(target, art / name)
    except OSError:
        links = {}                      # ссылки недоступны (Windows без прав) — остальное проверим
    calls = []

    class Fake:
        def get(self, path):
            return {"fields": {"attachment": []}}

        def send(self, method, path, body=None, files=None, timeout=30):
            calls.append(files)
            return {}
    saved = A.jira
    A.jira = lambda root="": Fake()
    try:
        def refused(path, *words):
            try:
                A.run({"op": "jira_publish", "issue": "ABC-1", "path": path, "dry_run": True},
                      str(root))
            except A.OpError as e:
                assert all(w in str(e) for w in words), (path, str(e))
                return
            raise AssertionError(f"«{path}» прошёл в Jira")
        refused(secret.name, "секрет")
        refused("../outside.txt", "вне проекта")
        refused(str(tmp / "outside.txt"), "вне проекта")
        refused(str(secret), "секрет")
        refused(str(root / "README.md"), "папок для публикации")
        refused("README.md", "папок для публикации")
        refused("Artifacts/.hidden.md", "скрыт")
        refused("Artifacts/big.md", "МБ")
        for name in links:
            refused(f"Artifacts/{name}")
        ok = A.run({"op": "jira_publish", "issue": "ABC-1", "path": "Artifacts/report.md",
                    "dry_run": True}, str(root))
        assert ok["ok"] and "report.md" in ok["steps"][0]["note"], ok
        ok = A.run({"op": "jira_publish", "issue": "ABC-1", "dry_run": True,
                    "path": ".aurora/state/reviews/r.md"}, str(root))
        assert ok["ok"], "отчёт ревью из .aurora/state/reviews не публикуется"
        bots = root / "Workspaces" / "bots" / "b" / "run"
        bots.mkdir(parents=True, exist_ok=True)
        (bots / "r.md").write_text("результат бота", encoding="utf-8")
        work = root / "Deliverables" / "work"
        work.mkdir(parents=True, exist_ok=True)
        (work / "d.md").write_text("работа", encoding="utf-8")
        for p in ("Workspaces/bots/b/run/r.md", "Deliverables/work/d.md",
                  str(bots / "r.md"), str(work / "d.md"), str(art / "report.md")):
            ok = A.run({"op": "jira_publish", "issue": "ABC-1", "dry_run": True, "path": p},
                       str(root))
            assert ok["ok"], f"«{p}» из разрешённой папки не публикуется"
        try:
            A.run({"op": "jira_publish", "issue": "ABC-1", "filename": "big.md", "dry_run": True,
                   "content": "x" * (A.ATTACH_MAX + 1)}, str(root))
            raise AssertionError("большой content прошёл")
        except A.OpError as e:
            assert "МБ" in str(e)
    finally:
        A.jira = saved
    assert not calls, "в Jira что-то ушло"
    urls = []

    class Conf:
        def get(self, path):
            urls.append(path)
            return {"results": []}
    saved = A.confluence
    A.confluence = lambda root="": Conf()
    try:
        import urllib.parse
        A.run({"op": "confluence_find", "query": 'a"b\\" OR space = "X', "space": "T"}, str(root))
        cql = urllib.parse.parse_qs(urllib.parse.urlparse(urls[-1]).query)["cql"][0]
        assert cql == 'type = page AND title ~ "a\\"b\\\\\\" OR space = \\"X" AND space = "T"', cql
        try:
            A.run({"op": "confluence_find", "query": "x", "space": 'T" OR space != "'}, str(root))
            raise AssertionError("ключ раздела с кавычкой прошёл")
        except A.OpError as e:
            assert "раздела" in str(e)
        assert len(urls) == 1
    finally:
        A.confluence = saved


@test
def test_aurora_joins_assistants_with_a_backup_and_a_way_back(tmp: Path):
    """Ассистенты машины: Аврора вставляется правкой текста (комментарии человека живы),
    перед правкой — копия, после — проверка; возврат из копии кладёт файл как был."""
    _path()
    import harness_mcp as H
    restore = set_home(tmp / "home")
    try:
        jsonc = ('{\n  // мои настройки\n  "theme": "dark",\n  "context_servers": {\n'
                 '    "other": {"command": "x", "args": [],}, // хвостовая запятая\n  },\n}\n')
        new = H.insert_json(jsonc, "context_servers", "aurora", {"command": "py", "args": []})
        assert "// мои настройки" in new and "// хвостовая запятая" in new
        data = H.load_jsonc(new)
        assert set(data["context_servers"]) == {"other", "aurora"}
        empty = H.insert_json('{"mcpServers": {}}', "mcpServers", "aurora", {"command": "py"})
        assert json.loads(empty)["mcpServers"]["aurora"]["command"] == "py"
        bare = H.insert_json('{"a": 1}', "mcp", "aurora", {"type": "local"})
        assert json.loads(bare) == {"mcp": {"aurora": {"type": "local"}}, "a": 1}
        h = H.harness("hermes")
        yml = H.insert_yaml("model: x\nmcp_servers:\n  other:\n    command: x\n", h, "py", ["s.py"])
        assert H.yaml_has(yml, "mcp_servers") and "  other:" in yml
        cursor = Path(H.config_path(H.harness("cursor")))
        cursor.parent.mkdir(parents=True)
        original = '{\n  "mcpServers": {\n    "mine": {"command": "z"}\n  }\n}\n'
        cursor.write_text(original, encoding="utf-8")
        rows = {r["id"]: r for r in H.detect(versions=False)}
        assert rows["cursor"]["found"] and rows["cursor"]["aurora"] is False
        out = H.add("cursor")
        assert out["ok"] and H.has_aurora(H.harness("cursor"), str(cursor)) is True
        assert H.add("cursor")["done"].startswith("Аврора уже"), "второе подключение правило файл"
        assert H.list_backups("cursor"), "копии перед правкой нет"
        back = H.restore("cursor")
        assert back["ok"] and cursor.read_text(encoding="utf-8") == original, "возврат не тот"
        cont = H.harness("continue")
        Path(H.home(), ".continue").mkdir()
        H.add("continue")
        assert Path(H.config_path(cont)).is_file()
        H.restore("continue")
        assert not Path(H.config_path(cont)).exists(), "созданный файл не убран возвратом"
    finally:
        restore()
    src = (COCKPIT / "aurora_cockpit.py").read_text(encoding="utf-8")
    assert "Atlassian MCP в Cursor\"" not in src, "строка чужого редактора вернулась в «Установку»"
    assert '"/api/harness"' in src and "/api/harness/add" in src
    view = (COCKPIT / "modules/install/view.js").read_text(encoding="utf-8")
    assert "function harnessCard(" in view and '"/api/harness/restore"' in view \
        and 'act("restore"' in view, "в «Установке» нет подключения и возврата из копии"
    cat = json.loads((KIT / "scripts/harnesses.json").read_text(encoding="utf-8"))["harnesses"]
    ids = {h["id"] for h in cat}
    for need in ("claude-code", "cursor", "codex", "opencode", "continue", "kilo-code", "kilo-cli",
                 "jcode", "pi", "hermes", "deepseek", "zed", "gemini", "vscode"):
        assert need in ids, f"в каталоге нет {need}"


@test
def test_the_old_backend_pick_now_pins_that_providers_model(_t):
    """«Бэкенд №N» в «Спросить»: с 1.153.0 выбор молча не действовал (цепочки ролей его не
    читали). Теперь он закрепляет модель роли на этом провайдере; чужой номер — отказ."""
    _path()
    import agent_runner as R
    AG, MC, data = _cfg()
    cfg = MC.to_config(data)
    pinned = R.ask_cfg(cfg, "worker", backend=2)
    assert [(b["provider"], b["model"]) for b in AG.role_chain(pinned, "worker")] == [("gw2", "small")]
    assert R.ask_cfg(cfg, "worker") is cfg, "без выбора настройка подменена"
    for kw in ({"backend": 9}, {"model": "nope/x"}):
        try:
            R.ask_cfg(cfg, "worker", **kw)
        except ValueError:
            continue
        raise AssertionError(f"{kw} принят молча")


@test
def test_a_second_panel_keeps_the_running_marks_of_a_live_one(tmp: Path):
    """Новая панель снимает отметки «идёт» только мёртвых панелей: 7.10.2026 вторая панель
    стёрла файл целиком посреди ночной цепочки, и цепочка выглядела законченной."""
    _path()
    import aurora_cockpit as ck
    import subprocess
    saved = ck.RUNNING
    ck.RUNNING = str(tmp / "running.json")
    live = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"])
    try:
        Path(ck.RUNNING).write_text(json.dumps({
            "a": {"cmd": "cron: ночь", "project": "", "since": "", "panel": live.pid},
            "b": {"cmd": "kb:lint", "project": "X", "since": "", "panel": 999999},
            "c": {"cmd": "старая запись без панели", "project": "X", "since": ""}}),
            encoding="utf-8")
        ck.drop_dead_running()
        left = json.loads(Path(ck.RUNNING).read_text(encoding="utf-8"))
        assert set(left) == {"a"}, f"снято не то: {left}"
        ck.mark_running("d", "kb:embed", "/p/X", True)
        assert json.loads(Path(ck.RUNNING).read_text(encoding="utf-8"))["d"]["panel"] == os.getpid()
    finally:
        live.kill()
        ck.RUNNING = saved


# ─── 0021 v18: ручной поиск локальных признаков клиентов (фронтенд Установки) ───
#
# Карточка 0021 v18, AC `V18-UI` и `V18-SESSION-GATE`. Проверка идёт по настоящему исходнику:
# из `cockpit/ui/panel.js` вырезаются `el`, `api`, `apiStatus` и `showAuthGate`, из
# `cockpit/modules/install/view.js` — константы и `inventoryCard`. Подменяется только то, чего
# в node нет: DOM, `fetch`, хранилище сессии и тосты. Ответы задаёт проверка, поэтому схема
# здесь — контракт RFC, а не слепок с готового API.

_INVENTORY_JS_HARNESS = r"""
const out = [];
const ok = (name, cond, extra) => out.push([name, !!cond, extra === undefined ? null : extra]);
const eqt = (name, got, want) => out.push([name, got === want, {got, want}]);
let TOKEN = "tok-live";
const SESSION_KEY = "aurora-session";
const store = new Map([[SESSION_KEY, "tok-live"]]);
const sessionStorage = {getItem: k => store.has(k) ? store.get(k) : null,
  setItem: (k, v) => store.set(k, String(v)), removeItem: k => store.delete(k)};
const S = {lang: "ru"};
const toasts = [], remembered = [];
const toast = (m, k) => toasts.push([m, k]);
const rememberError = (e, o) => remembered.push([e, o]);
const esc = s => String(s === undefined || s === null ? "" : s);
const tick = s => esc(s);
let reloads = 0;
const location = {reload: () => { reloads++; }};
const askNet = async () => null;
function mkNode(tag){
  const n = {tag, kids: [], attrs: {}, cls: "", listeners: {}, nodeType: 1, onclick: null};
  n.setAttribute = (k, v) => { n.attrs[k] = String(v); };
  n.getAttribute = k => (k in n.attrs ? n.attrs[k] : null);
  n.addEventListener = (ev, fn) => { n.listeners[ev] = fn; };
  n.append = (...xs) => { for (const x of xs){ if (x === null || x === undefined) continue;
    if (x.nodeType === 3) n.attrs["#text"] = (n.attrs["#text"] || "") + x.text;
    else n.kids.push(x); } };
  n.remove = () => {};
  Object.defineProperty(n, "className", {get: () => n.cls, set: v => { n.cls = v; }});
  Object.defineProperty(n, "innerHTML", {set: v => { if (v === ""){ n.kids = []; delete n.attrs["#text"]; } }});
  Object.defineProperty(n, "hidden", {get: () => n.attrs.hidden !== undefined,
    set: v => { if (v) n.attrs.hidden = ""; else delete n.attrs.hidden; }});
  Object.defineProperty(n, "disabled", {get: () => n.attrs.disabled !== undefined,
    set: v => { if (v) n.attrs.disabled = ""; else delete n.attrs.disabled; }});
  Object.defineProperty(n, "textContent", {get: () => {
    let s = n.attrs["#text"] || "";
    for (const k of n.kids) s += k.textContent;
    return s; }, set: v => { n.kids = []; n.attrs["#text"] = String(v); }});
  return n;
}
const document = {createElement: t => mkNode(t),
  createTextNode: t => ({nodeType: 3, text: String(t)}), body: mkNode("body")};
function $(sel, root){
  root = root || document.body;
  if (typeof sel !== "string") return null;
  if (sel.charAt(0) === "#"){
    const want = sel.slice(1);
    let found = null;
    const walk = n => { for (const k of n.kids){ if (found) return;
      if (k.attrs.id === want){ found = k; return; } walk(k); } };
    walk(root);
    return found;
  }
  return root.tag === sel ? root : null;
}
const reqs = [];
function fetch(url, opts){
  const rec = {url, opts, settled: false, aborted: false};
  if (opts && opts.signal) opts.signal.addEventListener("abort", () => { rec.aborted = true; });
  rec.promise = new Promise((res, rej) => { rec._res = res; rec._rej = rej; });
  reqs.push(rec);
  return rec.promise;
}
const answer = (rec, status, body, bad) => { if (rec.settled) throw new Error("запрос уже отвечен");
  rec.settled = true;
  rec._res({status, json: async () => { if (bad) throw new Error("not json"); return body; }}); };
const failNet = (rec, msg) => { if (rec.settled) throw new Error("запрос уже отвечен");
  rec.settled = true; rec._rej(new Error(msg)); };
const abortFail = rec => { if (rec.settled) throw new Error("запрос уже отвечен");
  rec.settled = true; const e = new Error("aborted"); e.name = "AbortError"; rec._rej(e); };
const flush = () => new Promise(r => setImmediate(r));
const texts = n => { const a = []; const walk = x => { if (x.attrs["#text"]) a.push(x.attrs["#text"]);
  for (const k of x.kids) walk(k); }; walk(n); return a.join(" | "); };
const findByClass = (n, cls) => { const want = String(cls).split(" "); const a = [];
  const walk = x => { const have = String(x.cls || "").split(" ");
    if (want.every(w => have.includes(w))) a.push(x);
    for (const k of x.kids) walk(k); }; walk(n); return a; };

@EL@
@API@
@GATE@
@CARD@
const catalog = CATALOG_JSON;
const t = k => { if (!(k in catalog)) throw new Error("нет ключа " + k); return catalog[k]; };
let gateCalls = 0;
const ctx = {t, el, apiStatus, showAuthGate: () => { gateCalls++; showAuthGate(); }};
const INVC = ["chatgpt-desktop", "codex", "pi", "opencode", "oh-my-pi", "deepseek-harness"];
const bodyOf = states => ({schema: 1, clients: INVC.map((id, i) =>
  ({id, state: Array.isArray(states) ? states[i] : states}))});
const fresh = () => { reqs.length = 0; toasts.length = 0; remembered.length = 0;
  document.body.kids = []; gateCalls = 0;
  TOKEN = "tok-live"; sessionStorage.setItem(SESSION_KEY, "tok-live");
  return inventoryCard(ctx); };
const ctl = c => findByClass(c, "btn sm")[0];
const rowsBox = c => findByClass(c, "inv-rows")[0];
const errBox = c => findByClass(c, "warnbox")[0];
const spin = c => findByClass(c, "spin")[0];
const click = c => ctl(c).onclick();
const stateOf = (c, id) => {
  const r = rowsBox(c).kids.find(n => texts(n).includes(catalog["install.inv." + id]));
  if (!r) return null;
  const chip = findByClass(r, "chip")[0];
  return chip ? texts(chip) : null;
};
const noRows = (c, m) => ok(m, rowsBox(c).hidden && rowsBox(c).kids.length === 0);
const isError = (c, m) => ok(m, !errBox(c).hidden && errBox(c).textContent === catalog["install.inv_error"]);
const isLoading = (c, m) => ok(m, !spin(c).hidden && rowsBox(c).hidden && errBox(c).hidden);
const gateShown = () => !!$("#authGate");
const sessionKept = m => ok(m, TOKEN === "tok-live" && sessionStorage.getItem(SESSION_KEY) === "tok-live");

// 1. До нажатия карточка молчит: ни запроса, ни строк, ни ошибки.
{
  const c = fresh();
  ok("idle: ни одного запроса", reqs.length === 0, reqs.length);
  noRows(c, "idle: строк нет");
  ok("idle: ошибки нет", errBox(c).hidden);
  ok("idle: спиннера нет", spin(c).hidden);
  ok("idle: заголовок и подсказка на месте", texts(c).includes(catalog["install.inv_title"])
     && texts(c).includes(catalog["install.inv_hint"]));
}

// 2. Клик: ровно один запрос тем же сессионным заголовком, ответ → шесть строк по порядку.
{
  const c = fresh();
  click(c);
  ok("клик: ровно один запрос", reqs.length === 1, reqs.length);
  eqt("клик: адрес", reqs[0].url, "/api/harness-inventory/v1");
  ok("клик: запрос отменяемый", !!reqs[0].opts.signal);
  eqt("клик: заголовок сессии", reqs[0].opts.headers["X-Aurora-Token"], "tok-live");
  isLoading(c, "клик: состояние loading");
  answer(reqs[0], 200, bodyOf(["found", "not_found", "unknown", "found", "not_found", "unknown"]));
  await flush();
  ok("результат: строки показаны", !rowsBox(c).hidden);
  ok("результат: loading снят", spin(c).hidden && errBox(c).hidden);
  eqt("результат: шесть строк", rowsBox(c).kids.length, 6);
  eqt("результат: первый клиент — ChatGPT Desktop",
      texts(rowsBox(c).kids[0]).indexOf(catalog["install.inv.chatgpt-desktop"]) >= 0, true);
  eqt("результат: последний клиент — DeepSeek Harness",
      texts(rowsBox(c).kids[5]).indexOf(catalog["install.inv.deepseek-harness"]) >= 0, true);
  eqt("результат: found подписан", stateOf(c, "chatgpt-desktop"), catalog["install.inv_found"]);
  eqt("результат: not_found подписан", stateOf(c, "codex"), catalog["install.inv_not_found"]);
  eqt("результат: unknown подписан", stateOf(c, "pi"), catalog["install.inv_unknown"]);
  ok("результат: авто-повтора нет", reqs.length === 1, reqs.length);
  ok("результат: ни тоста, ни записи ошибки", toasts.length === 0 && remembered.length === 0);
  sessionKept("результат: сессия не тронута");
  ok("результат: gate не открыт", !gateShown());
}

// 3. Локаль EN идёт тем же путём, что у штатного транспорта.
{
  S.lang = "en";
  const c = fresh();
  click(c);
  eqt("en: язык в адресе", reqs[0].url, "/api/harness-inventory/v1?lang=en");
  abortFail(reqs[0]);
  S.lang = "ru";
}

// 4. Шесть unknown — валидный результат, а не ошибка.
{
  const c = fresh();
  click(c);
  answer(reqs[0], 200, bodyOf("unknown"));
  await flush();
  ok("unknown: это результат", !rowsBox(c).hidden && errBox(c).hidden);
  eqt("unknown: шесть строк", rowsBox(c).kids.length, 6);
}

// 5. Терминальные коды: request_error, строк нет, авто-повтора нет.
for (const code of [400, 401, 404, 500]) {
  const c = fresh();
  click(c);
  answer(reqs[0], code, {error: "broken"});
  await flush();
  isError(c, "код " + code + ": request_error");
  noRows(c, "код " + code + ": строк нет");
  ok("код " + code + ": авто-повтора нет", reqs.length === 1, reqs.length);
  ok("код " + code + ": gate не открыт", !gateShown());
  sessionKept("код " + code + ": сессия не тронута");
}

// 6. 403 без code=session — ошибка запроса, gate не открывается.
{
  const c = fresh();
  click(c);
  answer(reqs[0], 403, {error: "forbidden"});
  await flush();
  isError(c, "403 чужой code: request_error");
  eqt("403 чужой code: gate не вызван", gateCalls, 0);
  sessionKept("403 чужой code: сессия не тронута");
}

// 7. Текущий 403 code=session: терминальная ошибка плюс штатный gate ровно один раз.
{
  const c = fresh();
  click(c);
  answer(reqs[0], 403, {error: "session", code: "session"});
  await flush();
  eqt("session: gate ровно один раз", gateCalls, 1);
  ok("session: окно доступа показано", gateShown());
  ok("session: сессия снята штатным gate", TOKEN === "" && !sessionStorage.getItem(SESSION_KEY));
  isError(c, "session: request_error");
  noRows(c, "session: строк нет");
  ok("session: авто-повтора нет", reqs.length === 1, reqs.length);
}

// 8. Сбой сети, не-JSON и abort — терминальная ошибка без самоповтора.
{
  const c = fresh();
  click(c);
  failNet(reqs[0], "net down");
  await flush();
  isError(c, "сеть: request_error");
  ok("сеть: авто-повтора нет", reqs.length === 1, reqs.length);
}
{
  const c = fresh();
  click(c);
  answer(reqs[0], 200, null, true);
  await flush();
  isError(c, "не-JSON: request_error");
  ok("не-JSON: авто-повтора нет", reqs.length === 1, reqs.length);
}
{
  const c = fresh();
  click(c);
  abortFail(reqs[0]);
  await flush();
  isError(c, "abort: request_error");
}

// 9. Ручной повтор после отказа работает и показывает свежий результат.
{
  const c = fresh();
  click(c);
  answer(reqs[0], 500, {error: "boom"});
  await flush();
  click(c);
  ok("повтор: второй запрос есть", reqs.length === 2, reqs.length);
  answer(reqs[1], 200, bodyOf("found"));
  await flush();
  ok("повтор: результат показан", !rowsBox(c).hidden && errBox(c).hidden);
  eqt("повтор: шесть строк", rowsBox(c).kids.length, 6);
}

// 10. Матрица схемы: любой чужой ответ — отказ, а не неполный результат.
const bad = async (name, body, status) => {
  const c = fresh();
  click(c);
  answer(reqs[0], status || 200, body);
  await flush();
  isError(c, "схема: " + name);
  noRows(c, "схема: " + name + " — строк нет");
};
await bad("не массив", {schema: 1, clients: {}});
await bad("нет поля", {schema: 1});
await bad("чужая схема", {schema: 2, clients: INVC.map(id => ({id, state: "found"}))});
await bad("лишнее поле", Object.assign(bodyOf("found"), {extra: 1}));
await bad("пять клиентов", {schema: 1, clients: INVC.slice(0, 5).map(id => ({id, state: "found"}))});
await bad("семь клиентов", {schema: 1, clients: INVC.concat(["claude-code"]).map(id => ({id, state: "found"}))});
await bad("дублированный ID", {schema: 1, clients: INVC.map((id, i) =>
  ({id: i === 4 ? INVC[0] : id, state: "found"}))});
await bad("чужой ID", {schema: 1, clients: INVC.map((id, i) =>
  ({id: i === 4 ? "claude-code" : id, state: "found"}))});
await bad("перестановка", {schema: 1, clients: INVC.slice().reverse().map(id => ({id, state: "found"}))});
await bad("пустой ID", {schema: 1, clients: INVC.map((id, i) => ({id: i === 2 ? "" : id, state: "found"}))});
await bad("строка вместо объекта", {schema: 1, clients: INVC.map(() => "found")});
await bad("лишнее поле в строке", {schema: 1, clients: INVC.map(id =>
  ({id, state: "found", path: "/Applications"}))});
await bad("неизвестное состояние", {schema: 1, clients: INVC.map(id => ({id, state: "installed"}))});
await bad("пустое состояние", {schema: 1, clients: INVC.map(id => ({id, state: ""}))});
await bad("правильный JSON не-200", bodyOf("found"), 404);

// 11. Поколения: ответ прежнего клика не меняет ни строк, ни состояний, ни сессии.
{
  const c = fresh();
  click(c);
  const old = reqs[0];
  click(c);
  const late = reqs[1];
  click(c);
  const cur = reqs[2];
  ok("поколение: прежний запрос отменён", old.aborted && late.aborted);
  ok("поколение: новый запрос есть", reqs.length === 3, reqs.length);
  answer(old, 200, bodyOf("found"));
  await flush();
  ok("поколение: просроченный успех проигнорирован", rowsBox(c).hidden && errBox(c).hidden);
  answer(cur, 200, bodyOf("not_found"));
  await flush();
  eqt("поколение: текущий результат показан", stateOf(c, "codex"), catalog["install.inv_not_found"]);
  answer(late, 403, {error: "session", code: "session"});
  await flush();
  eqt("поколение: поздний 403 не открыл gate", gateCalls, 0);
  ok("поколение: поздний 403 не тронул сессию", TOKEN === "tok-live"
     && sessionStorage.getItem(SESSION_KEY) === "tok-live");
  eqt("поколение: поздний 403 не испортил результат", stateOf(c, "codex"),
      catalog["install.inv_not_found"]);
}
{
  const c = fresh();
  click(c);
  const old = reqs[0];
  click(c);
  answer(old, 500, {error: "boom"});
  await flush();
  ok("поколение: поздний отказ не показал ошибку", errBox(c).hidden);
  isLoading(c, "поколение: текущий loading не снят");
  answer(reqs[1], 200, bodyOf("found"));
  await flush();
  ok("поколение: текущий результат показан", !rowsBox(c).hidden);
}
{
  // QA M01: запоздалый `403 code=session` приходит, пока новое поколение ещё в `loading`.
  const c = fresh();
  click(c);
  const stale = reqs[0];
  click(c);
  const cur = reqs[1];
  answer(stale, 403, {error: "session", code: "session"});
  await flush();
  eqt("loading-сценарий: поздний 403 не открыл gate", gateCalls, 0);
  ok("loading-сценарий: поздний 403 не тронул сессию", TOKEN === "tok-live"
     && sessionStorage.getItem(SESSION_KEY) === "tok-live");
  isLoading(c, "loading-сценарий: текущий loading не снят");
  answer(cur, 200, bodyOf("found"));
  await flush();
  ok("loading-сценарий: текущий результат показан", !rowsBox(c).hidden && errBox(c).hidden);
}

// 12. Статусный транспорт не имеет побочных эффектов штатного api.
{
  const p = apiStatus("/api/harness-inventory/v1", {});
  answer(reqs[reqs.length - 1], 200, bodyOf("found"));
  const r = await p;
  eqt("транспорт: статус возвращён", r.status, 200);
  eqt("транспорт: тело возвращено", JSON.stringify(r.data), JSON.stringify(bodyOf("found")));
  ok("транспорт: ни тоста, ни ленты ошибок", toasts.length === 0 && remembered.length === 0);
  ok("транспорт: gate не открыт", !gateShown());
}
{
  const p = apiStatus("/api/whatever", {});
  answer(reqs[reqs.length - 1], 403, {error: "session", code: "session"});
  const r = await p;
  eqt("транспорт: 403 без эффектов", r.status, 403);
  ok("транспорт: 403 не открыл gate", !gateShown());
  sessionKept("транспорт: 403 не тронул сессию");
}
{
  const p = apiStatus("/api/whatever", {});
  answer(reqs[reqs.length - 1], 200, {error: "что-то сломано"});
  const r = await p;
  ok("транспорт: error-тело не показывает тост", toasts.length === 0 && remembered.length === 0);
  eqt("транспорт: error-тело возвращено", r.data.error, "что-то сломано");
}

// 13. Штатный api не испорчен: свой 403 session по-прежнему открывает gate.
{
  document.body.kids = [];
  TOKEN = "tok-live";
  sessionStorage.setItem(SESSION_KEY, "tok-live");
  const p = api("/api/health", {});
  answer(reqs[reqs.length - 1], 403, {error: "session", code: "session"});
  await p;
  ok("api: gate по-прежнему штатный", gateShown());
  ok("api: сессия снята", TOKEN === "" && !sessionStorage.getItem(SESSION_KEY));
}

out.push(["__done", out.every(x => x[1]), out.filter(x => !x[1]).map(x => x[0])]);
console.log(JSON.stringify(out));
"""


def _inventory_js_slice(text: str, start: str, end: str) -> str:
    """Вырезать кусок настоящего исходника по границам комментариев. → строка.

    Срез, а не копия: проверка обязана видеть ту же логику транспорта и карточки, что
    исполняется в панели. Если граница в файле пропала, `index` падает громко, и проверка
    не превращается в молчаливый пропуск.
    """
    i = text.index(start)
    return text[i:text.index(end, i)]


def _inventory_frontend_js() -> str:
    """Собрать Node/DOM-проверку карточки из живых исходников кита. → исходник .mjs."""
    panel = (KIT / "cockpit" / "ui" / "panel.js").read_text(encoding="utf-8")
    view = (KIT / "cockpit" / "modules" / "install" / "view.js").read_text(encoding="utf-8")
    catalog = json.loads((KIT / "cockpit" / "modules" / "install" / "i18n" / "ru.json")
                         .read_text(encoding="utf-8"))
    # Окно «нет доступа» говорит строками верхнего каталога панели — без них gate не построить.
    for key, val in json.loads((KIT / "cockpit" / "i18n" / "ru.json")
                               .read_text(encoding="utf-8")).items():
        if key.startswith("auth."):
            catalog[key] = val
    return (_INVENTORY_JS_HARNESS
            .replace("@EL@", _inventory_js_slice(panel, "const el = (tag,", "// Подсказка к кнопке"))
            .replace("@API@", _inventory_js_slice(panel, "const api = async (path",
                                                 "/* Статусный транспорт")
                     + "\n" + _inventory_js_slice(panel, "const apiStatus = async (path",
                                                   "// Окно «нет доступа»"))
            .replace("@GATE@", _inventory_js_slice(panel, "function showAuthGate()",
                                                  "// Войти: код из адреса"))
            .replace("@CARD@", _inventory_js_slice(view, "const INV_CLIENTS =",
                                                  "function inventoryCard(ctx){")
                     + _inventory_js_slice(view, "function inventoryCard(ctx){", "// Жизнь раздела"))
            .replace("CATALOG_JSON", json.dumps(catalog, ensure_ascii=False)))


# Что обязано прозвучать в проверке: без этих имён она считается пустой, а не зелёной.
_INVENTORY_JS_REQUIRED = (
    "idle: ни одного запроса",
    "клик: адрес",
    "session: gate ровно один раз",
    "session: окно доступа показано",
    "поколение: поздний 403 не открыл gate",
    "поколение: поздний 403 не тронул сессию",
    "поколение: поздний отказ не показал ошибку",
    "403 чужой code: gate не вызван",
    "транспорт: 403 не открыл gate",
    "api: gate по-прежнему штатный",
    "loading-сценарий: поздний 403 не открыл gate",
)


@test
def test_inventory_v18_frontend(tmp: Path):
    """Ручной поиск локальных признаков (0021 v18): только клик, терминальный отказ,
    строгая схема и поколений отсечка запоздалых ответов, включая session gate.

    Node обязателен: без него проверка падает, а не пропускается — иначе зелёным стал бы
    пропуск, а не поведение.
    """
    cp = run_node(tmp, _inventory_frontend_js(), name="inventory_v18_frontend.mjs")
    assert cp is not None, "node не найден: проверка транспорта не может считаться пройденной"
    assert cp.returncode == 0, f"node упал: {cp.stderr[-2000:]}"
    rows = json.loads(cp.stdout.strip().splitlines()[-1])
    checks = [r for r in rows if r[0] != "__done"]
    failed = [r[0] for r in checks if not r[1]]
    assert len(checks) >= 100, f"проверка усохла до {len(checks)} утверждений"
    names = {r[0] for r in checks}
    missing = [n for n in _INVENTORY_JS_REQUIRED if n not in names]
    assert not missing, f"не прозвучали обязательные утверждения: {missing}"
    detail = "; ".join(f"{r[0]} → {r[2]}" for r in checks if not r[1])[:2000]
    assert not failed, f"не прошло {len(failed)} из {len(checks)}: {detail}"

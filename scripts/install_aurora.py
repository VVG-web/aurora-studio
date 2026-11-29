#!/usr/bin/env python3
"""Aurora framework installer — bootstrap or upgrade a target project repo.

Usage:
  python3 scripts/install_aurora.py --target /path/to/project --name "My Project" \\
      [--jira-key PROJ] [--confluence-space SPACE] [--force] [--dry-run]

What it does:
  1. Creates Aurora trust-layer folders (Sources, Raw, AuroraKnowledgeDB, …)
  2. Copies aurora-vault skill + kb_lint.py + aurora_doctor.py into .aurora/
  3. Writes aurora.config.yaml (project settings) + aurora.env.local.example
  4. Writes AGENTS.md from template (Karpathy + Aurora rules)
  5. Seeds meta (conventions, golden_questions, metrics, releases, manifest, index)
  6. Copies Templates/ and Prompts/ and builds the card types catalogue (meta/card_types.md);
     docs stay in the kit (pointer in meta/)
  7. Scaffolds Confluence/Jira sync skills (read config, not hardcode JQL)
  8. Writes .gitignore entries (the engine and harness folders stay out of git)

Safe by default: never overwrites existing files unless --force.
"""
from __future__ import annotations

import argparse
import json
import stat
import sys
from pathlib import Path

KIT_ROOT = Path(__file__).resolve().parents[1]
from aurora_common import TODAY  # noqa: E402 — дата в UTC, одна на движок
import project_storage as storage  # noqa: E402
from project_tree import BoundaryError, ProjectTree, delivery_path, lexical_root  # noqa: E402
from storage_migration import GitFiles, assert_ignored, check_destinations, legacy_inventory  # noqa: E402

def manifest_pairs() -> list:
    """[(файл в kit, путь в проекте)] из engine_manifest.txt — тот же список, по которому
    работает `kit:update`. Спец-правила (connectors/agents/seed) установка не трогает:
    их раскладывает update, а коннекторы — install_connectors ниже."""
    man = KIT_ROOT / "engine_manifest.txt"
    out = []
    if not man.is_file():
        return out
    for line in man.read_text(encoding="utf-8").splitlines():
        line = line.split("#")[0].strip()
        if "=>" not in line:
            continue
        src, dst = (x.strip() for x in line.split("=>", 1))
        if "(" in dst:            # спец-правило — не наше дело
            continue
        delivery_path(dst)
        out.append((KIT_ROOT / src, dst))
    return out


def _schema_dirs() -> list[str]:
    """Структура проекта — из structure_dirs.txt (единственный источник правды).

    Список фиксирован движком и одинаков во всех проектах Авроры; новые папки
    появляются только релизом kit'а. См. docs/roadmap.md, раздел 2.
    """
    path = KIT_ROOT / "structure_dirs.txt"
    dirs = []
    if path.is_file():
        for line in path.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if line and not line.startswith("#"):
                dirs.append(line.rstrip("/"))
    return dirs


# Служебные папки движка (не часть схемы знаний, поэтому не в structure_dirs.txt).
ENGINE_DIRS = [
    ".aurora/skills/aurora-vault/references",
    ".aurora/scripts",
]

TRUST_DIRS = _schema_dirs() + ENGINE_DIRS


# Правила .gitignore берутся из реестра `project_storage`; отдельный литерал
# остаётся только для старой копии движка, где модуль реестра ещё не приехал.
_LITERAL_GITIGNORE_BLOCK = storage.GITIGNORE_BLOCK


def _lp():
    """Реестр локальных путей; на старом `aurora_common` его нет — None."""
    try:
        from aurora_common import load_local_paths
    except ImportError:
        return None
    return load_local_paths()


def __getattr__(name: str):
    """PEP 562: `GITIGNORE_BLOCK` — из реестра; встроенный литерал запасной.

    Установка и обновление должны видеть тот же блок, по которому `untrack_local`
    снимает индекс: два источника одного списка разъезжались бы молча.
    """
    if name == "GITIGNORE_BLOCK":
        lp = _lp()
        return lp.gitignore_block() if lp is not None else _LITERAL_GITIGNORE_BLOCK
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


# Правила .gitattributes, которые движок держит в проекте. Пусковой файл Windows кит пишет
# с CRLF, но без правила git с core.autocrlf=input (обычная настройка Mac) сохраняет его в
# истории с одними LF — и на Windows из клона проекта cmd.exe промахивается мимо меток goto.
GITATTRIBUTES_BLOCK = """
# Пусковой файл Windows — концы строк CRLF как есть: с одними LF cmd.exe промахивается мимо goto
/start-aurora.bat -text
"""

# Отдельный блок: правило merge-драйвера manifest.json. Держим его отдельно от
# GITATTRIBUTES_BLOCK, потому что refresh_gitattributes исторически возвращает ровно
# одно правило launcher и это поведение закреплено тестом part_17.
GITATTRIBUTES_MERGE_BLOCK = """
# Манифест разбора — не текст, а учёт источников: доменный merge по ключам, чтобы два
# участника, разобравшие разные источники, не получали конфликт на общем файле.
AuroraKnowledgeDB/meta/manifest.json merge=aurora-manifest
AuroraKnowledgeDB/meta/lint_baseline.txt merge=aurora-lint-baseline
AuroraKnowledgeDB/meta/lint_residue.json merge=aurora-lint-residue
AuroraKnowledgeDB/meta/build_failures.json merge=aurora-build-failures
"""


def merge_gitignore(path, block: str = "") -> list:
    """Дописать в .gitignore недостающие правила кита. → какие строки добавлены.

    Раньше установка смотрела на файл целиком: есть в нём старые строки — значит
    настроен, не трогаем. Правила, добавленные в кит позже, до заведённых проектов не
    доезжали никогда. Так `.aurora/state/` — рантайм-состояние прогона — остался вне
    игнора на двух живых проектах, а на одном замок агента попал под контроль версий и
    после каждого прогона оставлял дерево грязным.

    Сравниваем построчно и дописываем только недостающее. Чужие строки не трогаем и не
    переставляем: файл правил человек, и порядок в нём — его дело.
    """
    if not block:
        lp = _lp()
        if lp is not None:
            # Один реестр на движок: блок и построчный merge живут в `local_paths.py`.
            return lp.ensure_gitignore(path)
        block = _LITERAL_GITIGNORE_BLOCK
    return _merge_block(Path(path), block)


def merge_gitignore_report(path, block: str = "") -> dict:
    """Установить правила и сказать, установились ли. → `{added, ok, detail}`.

    `merge_gitignore` возвращает `[]` и для готового файла, и для симлинка, и для
    нечитаемого пути. Установщику нужно различать «уже стоит» и «поставить нельзя»:
    во втором случае он обязан остановиться до `ensure_dirs`, иначе проект выглядит
    установленным, а локальные файлы машины ничем не закрыты.
    """
    if not block:
        lp = _lp()
        if lp is not None:
            report = getattr(lp, "ensure_gitignore_report", None)
            if report is not None:
                return report(path)
        block = _LITERAL_GITIGNORE_BLOCK
    return _merge_block_report(Path(path), block)


def _merge_block_report(path: Path, block: str) -> dict:
    if path.is_symlink():
        return {"added": [], "ok": False, "detail": "на месте .gitignore симлинк"}
    try:
        cur = path.read_bytes().decode("utf-8", "surrogateescape")
    except FileNotFoundError:
        cur = ""
    except OSError as e:
        return {"added": [], "ok": False, "detail": f"не читается: {e}"}
    add = _missing_lines(block, cur)
    if add:
        try:
            _append_rules(path, cur, add)
        except OSError as e:
            return {"added": [], "ok": False, "detail": f"правила не записаны: {e}"}
    return {"added": [ln for ln in add if not ln.strip().startswith("#")], "ok": True,
            "detail": ""}


def _merge_block(path: Path, block: str) -> list:
    """Построчный merge произвольного блока: так же пишется `.gitattributes`.

    Читается и пишется байтами (`surrogateescape`): `.gitignore` бывает в cp1251, и строгое
    чтение utf-8 принимало его за пустой, затирая чужие правила. Симлинк не трогаем: за ним
    файл вне проекта. Нечитаемый файл не переписываем — в нём может быть чужая работа.
    """
    if path.is_symlink():
        return []
    try:
        cur = path.read_bytes().decode("utf-8", "surrogateescape")
    except FileNotFoundError:
        cur = ""
    except OSError:
        return []
    add = _missing_lines(block, cur)
    if add:
        _append_rules(path, cur, add)
    return [ln for ln in add if not ln.strip().startswith("#")]


def _missing_lines(block: str, cur: str) -> list:
    """Строки блока, которых нет в файле; комментарий едет вместе со своим правилом."""
    have = {ln.strip() for ln in cur.splitlines() if ln.strip()}
    add, notes = [], []
    for ln in block.splitlines():
        t = ln.strip()
        if not t:
            notes = []
        elif t.startswith("#"):
            notes.append(ln)          # комментарий поедет вместе со своим правилом
        elif t not in have:
            add += notes + [ln]
            notes = []
        else:
            notes = []
    return add


def _append_rules(path: Path, cur: str, add: list) -> None:
    """Записать недостающие правила одной записью — атомарно и не через симлинк."""
    # Исходные байты сохраняются целиком: `rstrip()` съедал значимый экранированный пробел
    # последнего правила. Добавляется только разделитель.
    head = "" if not cur else cur + ("" if cur.endswith("\n") else "\n") + "\n"
    text = head + "# Aurora — правила движка\n" + "\n".join(add) + "\n"
    data = text.encode("utf-8", "surrogateescape")
    try:
        from aurora_fs import write_atomic
    except ImportError:
        # Совсем старый движок без ядра надёжности: пишем через общий хелпер `aurora_common`
        # (он тоже атомарный). Прямая неатомарная перезапись запрещена: обрыв оставит обрезок.
        from aurora_common import write_text_atomic
        write_text_atomic(path, text)
    else:
        try:
            write_atomic(path, data, follow_links=False)
        except TypeError:
            # Прежний `write_atomic` без параметра: симлинк отсечён в `_merge_block`.
            write_atomic(path, data)


def configure_merge_driver(target) -> bool:
    """Настроить git merge driver для manifest.json и lint-файлов; без git — тихо пропустить.

    Драйверы вызываются из корня проекта, поэтому пути к скриптам относительные.
    Повторная настройка идемпотентна.
    """
    # Импорт внутри: установщик подключает и старая копия `update` из проекта, где
    # `aurora_common` ещё не знает этой функции. Верхний импорт ронял весь модуль.
    from aurora_common import configure_merge_driver as common
    return common(target)


def install_ignore(tree: ProjectTree) -> dict:
    lp = _lp()
    if lp is None:
        raise BoundaryError(".gitignore", "реестр правил недоступен")
    # The rules writer is the one installation has always used: it reads the file,
    # writes atomically and re-reads to prove the lines landed. The bound tree is
    # still checked afterwards so a swap between those opens cannot pass as success.
    report = lp.ensure_gitignore_report(tree.root / ".gitignore")
    if not report["ok"]:
        raise BoundaryError(".gitignore", report["detail"])
    if tree.check_file(".gitignore") is None:
        raise BoundaryError(".gitignore", "файл правил исчез после записи")
    if tree.has_git:
        assert_ignored(tree, [".aurora/"])
    else:
        # There is no Git index yet. Don't silently override a following user negation.
        rules = tree.read(".gitignore").decode("utf-8", "surrogateescape").splitlines()
        last = max(i for i, rule in enumerate(rules) if rule in (".aurora/", "/.aurora/"))
        stock_negations = {rule for rule in lp.gitignore_block().splitlines() if rule.startswith("!")}
        if any(rule.startswith("!") and rule not in stock_negations for rule in rules[last + 1:]):
            raise BoundaryError(".gitignore", "до git init нельзя доказать, что отрицание не открывает .aurora/")
    return report


def install_attributes(tree: ProjectTree) -> list:
    rel = ".gitattributes"
    current = tree.read(rel).decode("utf-8", "surrogateescape") if tree.check_file(rel) else ""
    add = _missing_lines(GITATTRIBUTES_BLOCK + GITATTRIBUTES_MERGE_BLOCK, current)
    if add:
        prefix = current + ("\n" if current.endswith("\n") else "\n\n") if current else ""
        tree.write(rel, (prefix + "# Aurora — правила движка\n" + "\n".join(add) + "\n").encode("utf-8", "surrogateescape"))
    return [ln for ln in add if not ln.startswith("#")]


class Installer:
    def __init__(self, target: Path, name: str, slug: str | None, jira: str | None,
                 confluence: str | None, force: bool, dry_run: bool):
        self.target = lexical_root(target)
        self.name = name
        self.jira = jira or "PROJECT"
        self.confluence = confluence or "SPACE"
        self.force = force
        self.dry_run = dry_run
        self.slug = slug or self._slug(name)
        self.actions: list[str] = []
        self._tree = None
        self._planning = False
        self._fresh = False
        self._local_reports = False

    @staticmethod
    def _slug(name: str) -> str:
        # Prefer CamelCase/Pascal without spaces: "Demo Project" → "DemoProject"
        parts = [p for p in name.replace("_", " ").replace("-", " ").split() if p]
        if not parts:
            return "Project"
        return "".join(p[:1].upper() + p[1:] for p in parts)

    def log(self, msg: str):
        if self._planning:
            return
        self.actions.append(msg)
        print(msg)

    def _put(self, tree, rel, data, *, overwrite: bool, mode=None):
        exists = tree.check_file(rel) is not None
        if self._planning:
            return
        if exists and not overwrite:
            self.log(f"  skip (exists): {rel}")
        elif self.dry_run:
            self.log(f"  would write: {rel}")
        else:
            tree.ensure_root()
            try:
                tree.write(rel, data(), exclusive=not overwrite, mode=mode)
            except FileExistsError:
                if overwrite:
                    raise
                self.log(f"  skip (exists): {rel}")
            else:
                self.log(f"  wrote: {rel}")

    def _file(self, rel, data, *, overwrite=None, mode=None):
        replace = self.force if overwrite is None else overwrite
        if self._tree is not None:
            self._put(self._tree, rel, data, overwrite=replace, mode=mode)
        else:
            with ProjectTree(self.target) as tree:
                self._put(tree, rel, data, overwrite=replace, mode=mode)

    def write(self, rel: str, content: str, *, overwrite=None, mode=None):
        self._file(rel, lambda: content.encode("utf-8"), overwrite=overwrite, mode=mode)

    def copy_file(self, src: Path, rel: str):
        delivery_path(rel)
        self._file(rel, src.read_bytes, mode=stat.S_IMODE(src.stat().st_mode))

    def copy_tree_files(self, src_dir: Path, dest_rel: str):
        if not src_dir.exists():
            return
        for src in src_dir.rglob("*"):
            if src.is_file():
                rel = f"{dest_rel}/{src.relative_to(src_dir).as_posix()}"
                self.copy_file(src, rel)

    def ensure_dir(self, rel: str):
        delivery_path(rel)
        if self._tree is None:
            with ProjectTree(self.target) as tree:
                return self._ensure_dir(tree, rel)
        return self._ensure_dir(self._tree, rel)

    def _ensure_dir(self, tree, rel: str):
        exists = tree.check_dir(rel)
        if self._planning:
            tree.check_file(f"{rel}/.gitkeep")
        elif exists:
            self.log(f"  exists: {rel}/")
        elif self.dry_run:
            self.log(f"  would mkdir: {rel}/")
        else:
            tree.mkdir(rel)
            self.write(f"{rel}/.gitkeep", "", overwrite=False)

    def ensure_dirs(self):
        self.log("== folders ==")
        for d in TRUST_DIRS:
            self.ensure_dir(d)

    def install_skill(self):
        self.log("== aurora-vault skill ==")
        skill_src = KIT_ROOT / "skills/aurora-vault"
        self.copy_file(skill_src / "SKILL.md", ".aurora/skills/aurora-vault/SKILL.md")
        for ref in (skill_src / "references").glob("*.md"):
            self.copy_file(ref, f".aurora/skills/aurora-vault/references/{ref.name}")
        # skill.json берём из kit'а, а не пишем свой: два источника одного файла
        # означают, что update будет вечно предлагать перезапись сразу после установки
        self.copy_file(skill_src / "skill.json", ".aurora/skills/aurora-vault/skill.json")
        # Список инженерных файлов — один на весь kit: `engine_manifest.txt`. Свой
        # хардкод здесь уже расходился с манифестом (три скрипта новый проект не получал
        # до первого `kit:update`), поэтому раскладку ведёт манифест, а не память.
        for src, dst in manifest_pairs():
            if src.name.endswith(".py") and src.parent.name == "scripts":
                self.copy_file(src, dst)
        # схема структуры папок: движок сверяет по ней факт (doctor --structure)
        self.copy_file(KIT_ROOT / "structure_dirs.txt", ".aurora/structure_dirs.txt")
        # реестр команд: справочник kit:list собирается из него
        self.copy_file(KIT_ROOT / "commands.txt", ".aurora/commands.txt")
        # где лежит kit: копии setup/update внутри проекта берут отсюда манифест и версию
        self.write(".aurora/kit_path.txt", str(KIT_ROOT) + "\n")

    def install_project_config(self):
        self.log("== aurora.config.yaml ==")
        tpl = (KIT_ROOT / "templates/aurora.config.yaml.template").read_text(encoding="utf-8")
        content = (
            tpl.replace("{{PROJECT_NAME}}", self.name)
            .replace("{{PROJECT_SLUG}}", self.slug)
            .replace("{{JIRA_KEY}}", self.jira)
            .replace("{{CONFLUENCE_SPACE}}", self.confluence)
            .replace("{{YEAR}}", TODAY[:4])
        )
        self.write("aurora.config.yaml", content)
        self.copy_file(
            KIT_ROOT / "templates/aurora.env.local.example",
            "aurora.env.local.example",
        )

    def install_agents(self):
        self.log("== AGENTS.md ==")
        tpl = (KIT_ROOT / "templates/agents/AGENTS.md.template").read_text(encoding="utf-8")
        text = (
            tpl.replace("{{PROJECT_NAME}}", self.name)
            .replace("{{PROJECT_SLUG}}", self.slug)
            .replace("{{JIRA_KEY}}", self.jira)
            .replace("{{CONFLUENCE_SPACE}}", self.confluence)
            .replace("{{DATE}}", TODAY)
        )
        self.write("AGENTS.md", text)

    def install_meta(self):
        self.log("== AuroraKnowledgeDB meta ==")
        # Проводник по базе: его читает ассистент, впервые открывший папку. Кладётся
        # README-ом в корень базы — туда смотрят и человек, и харнесс.
        self.write("AuroraKnowledgeDB/README.md",
                   (KIT_ROOT / "templates/meta/READING.md").read_text(encoding="utf-8"))
        conv = (KIT_ROOT / "templates/meta/conventions.md").read_text(encoding="utf-8")
        # strip project-specific tag examples into generic ones if still present
        self.write("AuroraKnowledgeDB/meta/conventions.md", conv)

        gq = f"""# Golden questions — регрессионные проверки базы знаний

Контрольные вопросы с эталонными ответами. Прогоняются командой `/aurora-vault eval`.
Проект: **{self.name}**. Bootstrap: {TODAY}.

| # | Вопрос | Эталон (кратко) | Карточка-источник |
|---|---|---|---|
| 1 | _(добавьте первый доменный вопрос после verify)_ | | |

_Мета-вопросы:_

| # | Вопрос | Эталон |
|---|---|---|
| M1 | Спроси про несуществующее в базе | Ответ «нет данных», без выдумок |
| M2 | Почему структура папок такая? | Ссылка на фреймворк Аврора / AGENTS.md |
"""
        self.write("AuroraKnowledgeDB/meta/golden_questions.md", gq)

        metrics = f"""# Метрики пользы базы знаний

Замер раз в месяц (последняя пятница, после garden).

| Метрика | Как считать | Зачем |
|---|---|---|
| % verified | `status` | Здоровье базы |
| Доля артефактов с based_on | frontmatter в Artifacts/ | Использование базы |
| Замечания на артефакт | ревью US/AC | Качество на выходе |

## Журнал замеров

| Месяц | % verified | Артефактов с based_on | Замечаний на артефакт | Eval score | Комментарий |
|---|---|---|---|---|---|
| {TODAY[:7]} (базовая точка) | 0% (0/0) | — | — | — | Установка Аврора; bootstrap |
"""
        self.write("AuroraKnowledgeDB/meta/metrics.md", metrics)

        releases = """# Релизы проекта

Реестр релизов, по которому фильтруется контекст: карточка с `applies_to`, не содержащим
текущий релиз, в пак фактов не попадает (см. `references/retrieval.md`). Пустой
`applies_to` = карточка верна для всех релизов.

Держите строку `current` актуальной — по ней `ctx_pack.py` определяет релиз задачи.
`kb_lint` ругается, если карточка ссылается на релиз, которого здесь нет.

| Релиз | Период | Состояние |
|---|---|---|
| R1 | — | current |

Знание изменилось от релиза к релизу — это ДВЕ карточки (`applies_to: [R1]` и
`applies_to: [R2+]`) со взаимными ссылками, а не `deprecated`: старая верна для своего
релиза. `deprecated` — только когда знание неверно для всех релизов.
"""
        self.write("AuroraKnowledgeDB/meta/releases.md", releases)

        manifest = {
            "version": 1,
            "project": self.name,
            "framework": "Aurora",
            "updated": TODAY,
            "cards": [],
            "note": "Empty bootstrap manifest. Populate via /aurora-vault build.",
        }
        self.write(
            "AuroraKnowledgeDB/meta/manifest.json",
            json.dumps(manifest, ensure_ascii=False, indent=2) + "\n",
        )

        index = f"""# AuroraKnowledgeDB

Главная точка входа в базу знаний проекта **{self.name}**.
Фреймворк «Аврора», установка: {TODAY}. Режим: **bootstrap**.

## Concepts
- Индекс: [[Concepts/_index|Concepts]]

## Processes
- Индекс: [[Processes/_index|Processes]]

## Glossary
- Индекс: [[Glossary/_index|Glossary]]

## Systems
- Индекс: [[Systems/_index|Systems]]

## Roles
- Индекс: [[Roles/_index|Roles]]

## Statuses
- Индекс: [[Statuses/_index|Statuses]]

## Reference
- Индекс: [[Reference/_index|Reference]]

## Requirements
- Индекс: [[Requirements/_index|Requirements]]

## Specs
- Индекс: [[Specs/_index|Specs]]

## Decisions
- Индекс: [[Decisions/_index|Decisions]]

## Questions
- Индекс: [[Questions/_index|Questions]]

## Documents
- Индекс: [[Documents/_index|Documents]]

## MOC
- Индекс: [[MOC/_index|MOC]]
"""
        self.write("AuroraKnowledgeDB/index.md", index)

        for folder in [
            "Concepts", "Processes", "Glossary", "Systems", "Roles", "Statuses",
            "Decisions", "Questions", "Documents", "Requirements", "Reference", "Specs", "MOC",
        ]:
            # Пометка генерации — не украшение: без неё `kb:index` считает заготовку
            # текстом человека и не трогает её никогда. Проект начинал жизнь с
            # одиннадцати «рукотворных» оглавлений, которые никто не писал.
            self.write(
                f"AuroraKnowledgeDB/{folder}/_index.md",
                f"<!-- generated: kb_index.py — правки будут потеряны -->\n"
                f"# {folder}\n\nИндекс раздела. Карточек: 0 (на {TODAY}).\n",
            )

        self.write(
            "AuroraKnowledgeDB/meta/releases.md",
            f"""# Releases

Список релизов проекта и маркер текущего. Используется полем `applies_to` карточек.

| Релиз | Описание | current |
|---|---|---|
| R1 | _(первичный / bootstrap)_ | yes |

Обновлено: {TODAY}.
""",
        )

        self.write(
            "Workspaces/README.md",
            f"""# Workspaces — рабочие пространства больших задач

Одна большая задача = одна папка. Содержимое — **не знание**.
Результат уезжает в Deliverables / Artifacts / AuroraKnowledgeDB / Raw; завершённое → `_archive/`.

## Активные воркспейсы

| Папка | Задача |
|---|---|
| `_archive/` | Завершённые задачи |

Проект: {self.name}. Обновлено: {TODAY}.
""",
        )

    def install_templates_prompts(self):
        """Стартовые шаблоны и промпты. Templates/ дальше ведёт проект, TemplatesCommon/ —
        кит: общий шаблон улучшается для всех сразу и доезжает до проектов обновлением
        (engine_manifest.txt, правило seed). Без этой копии новый проект родился бы с
        пустой папкой общих шаблонов и человек начал бы с сочинения формы.
        """
        self.log("== Templates & Prompts ==")
        self.copy_tree_files(KIT_ROOT / "scaffold/Templates", "Templates")
        self.copy_tree_files(KIT_ROOT / "scaffold/Prompts", "Prompts")
        self.copy_tree_files(KIT_ROOT / "scaffold/TemplatesCommon", "TemplatesCommon")

    def install_card_catalog(self):
        """Каталог типов карточек `AuroraKnowledgeDB/meta/card_types.md` — по шаблонам, которые только что легли в проект.

        Проект, созданный кнопкой панели, получает только этот установщик (без `setup` и `update`), поэтому каталог
        собирается здесь же. Файл генерируется; уже стоящий не затирается без `--force` — его обновляет `kit:update`.
        """
        self.log("== Card types catalogue ==")
        rel = "AuroraKnowledgeDB/meta/card_types.md"
        if self._planning:
            self._tree.check_file(rel)
            return
        if (self.target / rel).exists() and not self.force:
            self.log(f"  skip (exists): {rel}")
            return
        if self.dry_run:
            self.log(f"  would write: {rel}")
            return
        try:
            import card_types
            root = str(self.target)
            reg = card_types.safe_registry(root, kit_root=str(KIT_ROOT))
            done = card_types.write_catalog(root, reg, kit_root=str(KIT_ROOT), dry_run=True)
        except Exception as e:  # noqa: BLE001 — каталог не повод ронять установку: его соберёт `kit:update`
            self.log(f"  skip (not built: {type(e).__name__}): {rel}")
            return
        if done:
            self.write(rel, card_types.render_catalog(reg))
        else:
            self.log(f"  skip (nothing to build): {rel}")

    def install_launchers(self):
        """Пусковые файлы в корне проекта: не всем удобно ходить в терминал.

        `start-aurora.command` (macOS/Linux, двойной щелчок) и `start-aurora.bat`
        (Windows) дают
        меню: проверка готовности, здоровье базы, настройка, панель, справочник команд.
        Путь к kit'у подставляется при установке, но launcher умеет искать его сам.
        """
        self.log("== пусковые файлы ==")
        for name in storage.LAUNCHERS:
            src = KIT_ROOT / "templates/launchers" / name
            if not src.is_file():
                continue
            text = src.read_text(encoding="utf-8").replace("{{KIT_PATH}}", str(KIT_ROOT))
            # .bat — с CRLF при любой системе: с одними LF cmd.exe промахивается мимо меток goto.
            if name.endswith(".bat"):
                text = text.replace("\r\n", "\n").replace("\n", "\r\n")
            self.write(name, text, overwrite=self.force and self._fresh,
                       mode=0o755 if name.endswith(".command") else None)

    def install_check_script(self):
        """Стенка проверок проекта `Scripts/check.sh` — из шаблона кита, с битом исполнения.

        Без неё коммит-заготовка молчит: шаблон лежит в ките, установщик его не копировал, и проект
        оставался без `./Scripts/check.sh`, хотя правило «правка готова после зелёной стенки» — общее.
        """
        self.log("== Scripts/check.sh ==")
        src = KIT_ROOT / "templates/scripts/check.sh"
        if not src.is_file():
            self.log("  skip (нет шаблона в ките): Scripts/check.sh")
            return
        self._file("Scripts/check.sh", src.read_bytes, mode=0o755)

    def install_docs(self):
        """Документация для людей — ссылкой, а не копией.

        Раньше в проект копировались HTML-гайды, и у каждого проекта заводилась своя
        стареющая копия описания фреймворка. Описание принадлежит киту: там оно живёт
        в одном экземпляре и обновляется вместе с движком.
        """
        self.log("== документация ==")
        self.write("AuroraKnowledgeDB/meta/where_to_read.md",
                   "# Где читать про фреймворк\n\n"
                   "Документация живёт в ките, а не в проекте — чтобы у каждого проекта\n"
                   "не заводилась своя стареющая копия.\n\n"
                   f"- набор для людей: `<kit>/docs/readme/` — обзор, лёгкий старт,\n"
                   "  регламент, практика, уход за базой, спецификации;\n"
                   "- справочник команд: `python3 .aurora/scripts/kit_commands.py`;\n"
                   "- панель управления: `python3 <kit>/aurora.py cockpit`.\n\n"
                   "Процедуры, по которым работает ассистент, лежат в проекте:\n"
                   "`.aurora/skills/aurora-vault/`.\n")

    def install_connectors(self):
        """Модули источников: манифест, скрипт запуска, папка зеркала и sync-скилл.

        Поимённо здесь ничего не перечислено: сколько модулей лежит в `connectors/`,
        столько и встанет. Так доустановленный модуль приезжает в проект сам.
        """
        self.log("== модули источников ==")
        # Лениво: установку зовёт и `update` из копии старого выпуска, где `aurora_common` в
        # памяти прежний; верхний импорт нового имени ронял бы здесь весь модуль.
        from aurora_common import connector_scripts, load_connector_manifest
        for man in sorted((KIT_ROOT / "connectors").glob("*/connector.json")):
            # Кривой манифест (нет id, не JSON, корень не объект, api_version из будущего) —
            # строка в отчёт и пропуск одного модуля: остальные и вся установка идут дальше.
            m, why = load_connector_manifest(man)
            if m is None:
                for line in why:
                    self.log(f"  skip (манифест не принят): {line}")
                continue
            self.copy_file(man, f".aurora/connectors/{m['id']}.json")
            for script in connector_scripts(m):
                # скрипт (запуска или операций) может лежать рядом с манифестом (доустановленный модуль,
                # операции встроенного) или в scripts/ kit'а (встроенный — его же импортируют панель и publish_doc)
                src = man.parent / script
                src = src if src.is_file() else KIT_ROOT / "scripts" / script
                if src.is_file():
                    self.copy_file(src, f".aurora/scripts/{script}")
                else:   # манифест есть, скрипта нет: модуль ставится без него, установка не падает
                    self.log(f"  skip (скрипт не найден): {m['id']} → {script}")
            mirror = (m.get("mirror") or {}).get("default_path", "")
            if mirror:
                self.ensure_dir(mirror)
            skill, tpl = (m.get("run") or {}).get("skill", ""), man.parent / "SKILL.md"
            if not (skill and tpl.is_file()):
                continue
            name = f"{skill}-{self.slug}"
            body = (tpl.read_text(encoding="utf-8")
                    .replace("{{PROJECT_SLUG}}", self.slug)
                    .replace("{{PROJECT_NAME}}", self.name)
                    .replace("{{CONFLUENCE_SPACE}}", self.confluence)
                    .replace("{{JIRA_KEY}}", self.jira))
            # Навык проекта — общий для команды: `.claude/skills/` в git, движок — нет.
            self.write(f".claude/skills/{name}/SKILL.md", body)
            self.write(
                f".claude/skills/{name}/skill.json",
                json.dumps({"name": name,
                            "description": f"{m.get('title', m['id'])} → {mirror}",
                            "entrypoint": "SKILL.md"}, indent=2, ensure_ascii=False) + "\n",
            )

    def install_gitignore(self) -> bool:
        self.log("== .gitignore ==")
        if self.dry_run:
            self.log("  would update: .gitignore")
            return True
        try:
            report = install_ignore(self._tree)
        except BoundaryError as e:
            # Чужой файл или ссылку не трогаем и служебных файлов не создаём: проект без
            # правил выглядел бы установленным, а локальные пути уехали бы первым `add -A`.
            self.log(f"  ⛔ .gitignore: {e} — установка остановлена")
            return False
        added = report["added"]
        self.log(f"  appended: .gitignore ({len(added)} правил)" if added
                 else "  skip (exists): .gitignore")
        # ".gitattributes", GITATTRIBUTES_BLOCK — правило launcher; оба блока пишутся одной записью.
        attrs = install_attributes(self._tree)
        self.log(f"  appended: .gitattributes ({len(attrs)} правил)" if attrs
                 else "  skip (exists): .gitattributes")
        from aurora_common import configure_merge_driver as common
        if common(self.target, tree=self._tree):
            self.log("  configured: merge driver for manifest.json")
        return True

    @property
    def report_rel(self) -> str:
        name = TODAY + storage.REPORT_SUFFIX
        return storage.local_rel(f"install-reports/{name}") if self._local_reports else f"{storage.LEGACY_REPORTS}/{name}"

    def write_report(self):
        report = f"""---
title: "Aurora install report — {self.name}"
type: report
created: {TODAY}
---

# Aurora install report

- Project: {self.name}
- Target: `{self.target}`
- Jira: {self.jira}
- Confluence: {self.confluence}
- Config: `aurora.config.yaml`
- Mode: {"dry-run" if self.dry_run else "apply"}{" (force)" if self.force else ""}

## Actions

""" + "\n".join(f"- {a}" for a in self.actions) + f"""

## Next steps

1. Open `aurora.config.yaml` — set Confluence `sync_roots` and verify Jira JQL.
2. Copy `aurora.env.local.example` → `.env.aurora.local` (optional; personal only).
3. Authenticate **your** Atlassian account in Cursor MCP (mcp-atlassian).
4. Run: `python3 .aurora/scripts/aurora_doctor.py`
5. Put evidence into `Raw/`; then `/aurora-vault build` or ingest.
6. Read HTML guides in `Artifacts/drafts/`.
"""
        self.write(self.report_rel, report, overwrite=False, mode=0o600)

    def _install_files(self):
        self.ensure_dirs()
        self.install_skill()
        self.install_project_config()
        self.install_agents()
        self.install_meta()
        self.install_templates_prompts()
        self.install_card_catalog()
        self.install_launchers()
        self.install_check_script()
        self.install_docs()
        self.install_connectors()
        self.write_report()

    def _run(self, tree):
        from engine_txn import check_update_lock

        self._fresh = not (tree.check_dir("AuroraKnowledgeDB") or tree.check_file("aurora.config.yaml")
                           or legacy_inventory(tree))
        stamp = storage.local_rel(storage.STAMP)
        self._local_reports = storage.active(tree.root) or self._fresh
        check_update_lock(tree)
        for rel in (".gitignore", ".gitattributes"):
            tree.check_file(rel)
        tree.check_git_config()
        if not self.dry_run:
            tree.ensure_root()
        # A symlinked service folder must stop the install before `.gitignore`
        # and `.gitattributes` are written, but the rules still precede the
        # first real file write (an interrupted install stays protected).
        for rel in TRUST_DIRS:
            tree.check_dir(rel)
            tree.check_file(f"{rel}/.gitkeep")
        if not self.install_gitignore():
            raise BoundaryError(".gitignore", "правила .gitignore не записаны; служебные файлы и каталоги проекта не создавались")
        self._planning = True
        try:
            self._install_files()
        finally:
            self._planning = False
        paths = [self.report_rel] if tree.check_file(self.report_rel) is None else []
        if self._fresh:
            paths.append(stamp)
        if tree.has_git and paths:
            files = GitFiles.read(tree, paths[0])
            for rel in paths:
                files.destination(rel)
        if not self.dry_run and tree.has_git:
            check_destinations(tree, paths)
        self._install_files()
        if self._fresh and tree.check_file(stamp) is None:
            version = (KIT_ROOT / "VERSION").read_text(encoding="utf-8").strip()
            if not storage.VERSION.fullmatch(version):
                raise BoundaryError(stamp, "версия кита не подходит для локального штампа")
            self.write(stamp, version + "\n", overwrite=False, mode=0o600)

    def run(self):
        print(f"Aurora install → {self.target}")
        print(f"  name={self.name!r} slug={self.slug} jira={self.jira} confluence={self.confluence}")
        print(f"  force={self.force} dry_run={self.dry_run}\n")
        try:
            with ProjectTree(self.target) as tree:
                self._tree = tree
                self._run(tree)
        except OSError as e:
            print(f"\n⛔ Установка остановлена: {e}", file=sys.stderr)
            return 2
        finally:
            self._tree = None
        print("\nDone." + (" (dry-run — no files written)" if self.dry_run else ""))
        return 0


def main():
    p = argparse.ArgumentParser(description="Install Aurora knowledge framework into a project")
    p.add_argument("--target", required=True, help="Path to target project root")
    p.add_argument("--name", required=True, help='Human project name, e.g. "Northwind"')
    p.add_argument("--slug", default=None, help='Short id for skill names, e.g. "Northwind" (default: from --name)')
    p.add_argument("--jira-key", default=None, help="Jira project key (default: PROJECT)")
    p.add_argument("--confluence-space", default=None, help="Confluence space key")
    p.add_argument("--force", action="store_true", help="Overwrite existing files")
    p.add_argument("--dry-run", action="store_true", help="Print actions without writing")
    args = p.parse_args()
    inst = Installer(
        target=Path(args.target),
        name=args.name,
        slug=args.slug,
        jira=args.jira_key,
        confluence=args.confluence_space,
        force=args.force,
        dry_run=args.dry_run,
    )
    sys.exit(inst.run())


if __name__ == "__main__":
    main()

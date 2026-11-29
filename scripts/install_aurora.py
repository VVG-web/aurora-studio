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
import shutil
import sys
from pathlib import Path

KIT_ROOT = Path(__file__).resolve().parents[1]
from aurora_common import TODAY  # noqa: E402 — дата в UTC, одна на движок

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


# Запасной блок: дословно тот же текст, что в `local_paths.py`, и остаётся здесь только
# на случай оборванного обновления или отката, когда модуля реестра рядом нет. Рабочий
# источник — `local_paths.gitignore_block()` (атрибут модуля ниже, PEP 562).
_LITERAL_GITIGNORE_BLOCK = """
# Aurora / local
.DS_Store
.env
.env.*
!.env.aurora.local.example
aurora.env.local
.env.aurora.local
.mcp.json
__pycache__/
*.pyc
.ruff_cache/
~$*
*.log
# Временный файл атомарной записи: остаётся только после убитого процесса
*.aurora-tmp
# Повреждённое состояние движка, отложенное в сторону (aurora_fs.read_state), — для разбора, не для git
*.corrupt
*.corrupt-[0-9]*

# Движок Авроры — копия кита: `aurora.py update` ставит её из кита, версия записана в
# AuroraKnowledgeDB/meta/aurora_version.txt. Внутри — и состояние, прогоны, вложения, кэш.
.aurora/
# Папки харнессов — агентов и редакторов — у каждого свои: настройки, планы, кэш. Общие
# у проекта только навыки: `.claude/skills/` остаётся в git.
.cursor/
.opencode/
.codex/
.gemini/
.windsurf/
.claude/*
!.claude/skills/

# Служебное состояние инструментов. Правило Авроры: что закрыто .gitignore,
# то допустимо вне схемы папок — doctor такие пути не считает нарушением.
.sisyphus/
node_modules/
.venv/
# Браузерные MCP-инструменты сбрасывают логи консоли и слепки страниц в текущую
# рабочую папку. Открыли дашборд, стоя в корне проекта, — получили блокер doctor и
# слепок чужой страницы в истории git.
.playwright-mcp/
.puppeteer/
# Семантический индекс — производная от карточек: бинарь на мегабайты, меняется
# целиком при смене модели и пересобирается за минуты (`kb:embed --apply`).
AuroraKnowledgeDB/meta/embeddings.bin
AuroraKnowledgeDB/meta/embeddings.json
# Граф базы наружу (`kb:graph-export`, `kb:code-graph`) — производная: graph.json для
# MCP-сервера графа, страница и скрипт Neo4j от graphify на мегабайты, пересобираются
# каждым прогоном. Заметки тем в `MOC/Сообщества/` — навигация базы, они в git.
AuroraKnowledgeDB/meta/graphify/
# Журнал запусков панели — по строке на команду, меняется каждым запуском: в git он давал
# каждый восьмой коммит и вечно грязное дерево. Дата обновления базы для команды — в
# AuroraKnowledgeDB/meta/kb_updated.d/, она в git по частям участников.
AuroraKnowledgeDB/meta/run_log.md
# Снимки сети за прогон (`net:report`) — локальная телеметрия этой машины, а не знание
# проекта: панель читает их с диска. В git они не едут, иначе каждый push или pull
# оставлял бы незакоммиченный файл, а история росла бы на файл за прогон.
AuroraKnowledgeDB/meta/net-runs.d/
# Последние открытые в панели файлы: личная история на этой машине, не общее состояние проекта.
AuroraKnowledgeDB/meta/recent-files.json
# Штамп версии движка, записанный этой машиной при update: у каждого участника свой
# шаг обновления, а панель берёт штамп из копии движка в .aurora/ (не в git).
AuroraKnowledgeDB/meta/aurora_version.txt
# Пусковые файлы этой машины: движок ставит их при установке, они не исходник проекта.
start-aurora.bat
start-aurora.command
# Локальная точка сравнения выдачи (`kb:retrieval --save`), не общий эталон проекта.
AuroraKnowledgeDB/meta/retrieval-last.json
# Производный граф карточек: пересобирается из базы командой kb:graph.
AuroraKnowledgeDB/meta/graph.json
# Персональное состояние Obsidian. Состав плагинов, их код и темы остаются общими.
AuroraKnowledgeDB/.obsidian/workspace.json
AuroraKnowledgeDB/.obsidian/workspace-mobile.json
AuroraKnowledgeDB/.obsidian/app.json
AuroraKnowledgeDB/.obsidian/appearance.json
AuroraKnowledgeDB/.obsidian/graph.json
AuroraKnowledgeDB/.obsidian/hotkeys.json
AuroraKnowledgeDB/.obsidian/bookmarks.json
AuroraKnowledgeDB/.obsidian/starred.json
AuroraKnowledgeDB/.obsidian/plugins/recent-files-obsidian/data.json
# Клоны репозиториев кода (`code:sync`): чужой код в историю проекта не едет — у каждого свой клон, состав
# записан в aurora.config.yaml (`code_repos:`). В git остаются только описание папки и её пометка.
Code/*
!Code/.gitkeep
!Code/README.md
"""

try:
    # Реестр — единственный источник правил: встроенный литерал остаётся
    # запасным для старой копии движка, а не вторым списком.
    from project_storage import GITIGNORE_BLOCK as _LITERAL_GITIGNORE_BLOCK
except ImportError:
    pass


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


class Installer:
    def __init__(self, target: Path, name: str, slug: str | None, jira: str | None,
                 confluence: str | None, force: bool, dry_run: bool):
        self.target = target.resolve()
        self.name = name
        self.jira = jira or "PROJECT"
        self.confluence = confluence or "SPACE"
        self.force = force
        self.dry_run = dry_run
        self.slug = slug or self._slug(name)
        self.actions: list[str] = []

    @staticmethod
    def _slug(name: str) -> str:
        # Prefer CamelCase/Pascal without spaces: "Demo Project" → "DemoProject"
        parts = [p for p in name.replace("_", " ").replace("-", " ").split() if p]
        if not parts:
            return "Project"
        return "".join(p[:1].upper() + p[1:] for p in parts)

    def log(self, msg: str):
        self.actions.append(msg)
        print(msg)

    def write(self, rel: str, content: str):
        path = self.target / rel
        if path.exists() and not self.force:
            self.log(f"  skip (exists): {rel}")
            return
        if self.dry_run:
            self.log(f"  would write: {rel}")
            return
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")
        self.log(f"  wrote: {rel}")

    def copy_file(self, src: Path, rel: str):
        path = self.target / rel
        if path.exists() and not self.force:
            self.log(f"  skip (exists): {rel}")
            return
        if self.dry_run:
            self.log(f"  would copy: {rel}")
            return
        path.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(src, path)
        self.log(f"  copied: {rel}")

    def copy_tree_files(self, src_dir: Path, dest_rel: str):
        if not src_dir.exists():
            return
        for src in src_dir.rglob("*"):
            if src.is_file():
                rel = f"{dest_rel}/{src.relative_to(src_dir).as_posix()}"
                self.copy_file(src, rel)

    def ensure_dir(self, rel: str):
        path = self.target / rel
        if path.exists():
            self.log(f"  exists: {rel}/")
            return
        if self.dry_run:
            self.log(f"  would mkdir: {rel}/")
            return
        path.mkdir(parents=True, exist_ok=True)
        # gitkeep only for truly empty leaf folders
        (path / ".gitkeep").touch()
        self.log(f"  mkdir: {rel}/")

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

        # версия-штамп движка (для aurora.py update / doctor)
        vf = KIT_ROOT / "VERSION"
        self.write(
            "AuroraKnowledgeDB/meta/aurora_version.txt",
            (vf.read_text(encoding="utf-8").strip() if vf.exists() else "1.0.0") + "\n",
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
        if (self.target / rel).exists() and not self.force:
            self.log(f"  skip (exists): {rel}")
            return
        if self.dry_run:
            self.log(f"  would write: {rel}")
            return
        try:
            import card_types
            done = card_types.write_catalog(str(self.target), kit_root=str(KIT_ROOT))
        except Exception as e:  # noqa: BLE001 — каталог не повод ронять установку: его соберёт `kit:update`
            self.log(f"  skip (not built: {type(e).__name__}): {rel}")
            return
        self.log(f"  wrote: {rel}" if done else f"  skip (nothing to build): {rel}")

    def install_launchers(self):
        """Пусковые файлы в корне проекта: не всем удобно ходить в терминал.

        `start-aurora.command` (macOS/Linux, двойной щелчок) и `start-aurora.bat`
        (Windows) дают
        меню: проверка готовности, здоровье базы, настройка, панель, справочник команд.
        Путь к kit'у подставляется при установке, но launcher умеет искать его сам.
        """
        self.log("== пусковые файлы ==")
        for name in ("start-aurora.command", "start-aurora.bat"):
            src = KIT_ROOT / "templates/launchers" / name
            if not src.is_file():
                continue
            text = src.read_text(encoding="utf-8").replace("{{KIT_PATH}}", str(KIT_ROOT))
            path = self.target / name
            if path.exists() and not self.force:
                self.log(f"  skip (exists): {name}")
                continue
            if self.dry_run:
                self.log(f"  would write: {name}")
                continue
            # .bat — с CRLF при любой системе: с одними LF cmd.exe промахивается мимо меток goto.
            path.write_bytes((text.replace("\r\n", "\n").replace("\n", "\r\n") if name.endswith(".bat")
                              else text).encode("utf-8"))
            if name.endswith(".command"):
                path.chmod(0o755)
            self.log(f"  wrote: {name}")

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
        self.copy_file(src, "Scripts/check.sh")
        if not self.dry_run:
            path = self.target / "Scripts/check.sh"
            if path.is_file():
                path.chmod(0o755)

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
        gi = self.target / ".gitignore"
        if self.dry_run:
            self.log("  would update: .gitignore")
            return True
        report = merge_gitignore_report(gi)
        if not report["ok"]:
            # Чужой файл или ссылку не трогаем и служебных файлов не создаём: проект без
            # правил выглядел бы установленным, а локальные пути уехали бы первым `add -A`.
            self.log(f"  ⛔ .gitignore: {report['detail']} — установка остановлена")
            return False
        added = report["added"]
        self.log(f"  appended: .gitignore ({len(added)} правил)" if added
                 else "  skip (exists): .gitignore")
        # ".gitattributes", GITATTRIBUTES_BLOCK — правило launcher; оба блока пишутся одной записью.
        attrs = merge_gitignore(self.target / ".gitattributes",
                                GITATTRIBUTES_BLOCK + GITATTRIBUTES_MERGE_BLOCK)
        self.log(f"  appended: .gitattributes ({len(attrs)} правил)" if attrs
                 else "  skip (exists): .gitattributes")
        if configure_merge_driver(self.target):
            self.log("  configured: merge driver for manifest.json")
        return True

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
        self.write(f"Artifacts/reports/{TODAY}_report_aurora-install.md", report)

    def run(self):
        if not self.target.exists():
            if self.dry_run:
                self.log(f"would create target dir: {self.target}")
            else:
                self.target.mkdir(parents=True, exist_ok=True)
        print(f"Aurora install → {self.target}")
        print(f"  name={self.name!r} slug={self.slug} jira={self.jira} confluence={self.confluence}")
        print(f"  force={self.force} dry_run={self.dry_run}\n")
        # Правила — до первой служебной записи: прерванная установка не оставит `.aurora/`
        # и локальные файлы машины без `.gitignore`, откуда они уехали бы первым `git add -A`.
        if not self.install_gitignore():
            print("\n⛔ Установка остановлена: правила .gitignore не записаны. "
                  "Служебные файлы и каталоги проекта не создавались.", file=sys.stderr)
            return 2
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

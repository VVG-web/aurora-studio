"""Clone-local files, selected by the project stamp (not the engine copy's version)."""
from __future__ import annotations

import os
import re
import stat
from pathlib import Path

META = "AuroraKnowledgeDB/meta"
STATE = ".aurora/state"
CACHE = ".aurora/cache"
STAMP = "aurora_version.txt"
LEGACY_RUNLOG = ".opencode/run_log.md"
STATE_FILES = ("run_log.md", "recent-files.json", "retrieval-last.json")
CACHE_FILES = ("embeddings.bin", "embeddings.json", "graph.json")
GRAPHIFY_FILES = ("graph.json", "code.json", "graph.html", "graph.cypher", "insights.md")
LAUNCHERS = ("start-aurora.command", "start-aurora.bat")
LEGACY_REPORTS = "Artifacts/reports"
REPORT_SUFFIX = "_report_aurora-install.md"
REPORT_DATE_GLOB = "[0-9]" * 4 + "-" + "[0-9]" * 2 + "-" + "[0-9]" * 2
INSTALL_REPORT = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}" + re.escape(REPORT_SUFFIX) + r"\Z")
LEGACY_REPORT_IGNORE = f"/{LEGACY_REPORTS}/{REPORT_DATE_GLOB}{REPORT_SUFFIX}"
VERSION = re.compile(r"[0-9]+\.[0-9]+\.[0-9]+(?:[-+][0-9A-Za-z.+-]+)?\Z")

# Shared by the installer and the Git policy, including on a partially installed
# engine where the Git policy module may not be importable yet.
GITIGNORE_BLOCK = """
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
# .aurora/state/aurora_version.txt после активации. Внутри — состояние, прогоны, вложения и кэш.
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
# Прежние пути действуют до публикации нового штампа.
AuroraKnowledgeDB/meta/embeddings.bin
AuroraKnowledgeDB/meta/embeddings.json
AuroraKnowledgeDB/meta/graphify/
AuroraKnowledgeDB/meta/run_log.md
AuroraKnowledgeDB/meta/net-runs.d/
AuroraKnowledgeDB/meta/recent-files.json
AuroraKnowledgeDB/meta/aurora_version.txt
# Датированные отчёты прежнего установщика, не остальные отчёты проекта.
""" + LEGACY_REPORT_IGNORE + """
# Пусковые файлы этой машины: движок ставит их при установке, они не исходник проекта.
start-aurora.bat
start-aurora.command
AuroraKnowledgeDB/meta/retrieval-last.json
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


def is_link(info: os.stat_result) -> bool:
    return stat.S_ISLNK(info.st_mode) or bool(getattr(info, "st_file_attributes", 0) & 0x400)


def local_rel(name: str) -> str:
    head = name.split("/", 1)[0]
    if head in (*CACHE_FILES, "graphify"):
        return f"{CACHE}/{name}"
    if head in (*STATE_FILES, STAMP, "net-runs.d", "install-reports"):
        return f"{STATE}/{name}"
    raise ValueError(f"unknown project storage file: {name!r}")


def active(project: str | Path) -> bool:
    """Only an installed, valid local stamp switches the whole layout."""
    path = Path(project)
    for part in (".aurora", "state", STAMP):
        path /= part
        try:
            info = path.lstat()
        except FileNotFoundError:
            return False
        want = stat.S_ISREG if part == STAMP else stat.S_ISDIR
        if is_link(info) or not want(info.st_mode):
            raise OSError(f"{os.fspath(path)!a}: unsafe project storage path")
    with path.open(encoding="utf-8", errors="replace") as stamp:
        if info.st_size > 128 or not VERSION.fullmatch(stamp.read(129).strip()):
            raise OSError(f"{os.fspath(path)!a}: invalid project storage stamp")
    return True


def relative(project: str | Path, name: str) -> str:
    if active(project):
        return local_rel(name)
    if name == "run_log.md":
        root = Path(project)
        if ((root / ".opencode/scripts").is_dir() and not (root / ".aurora/scripts").is_dir()
                or (root / LEGACY_RUNLOG).is_file() and not (root / META / name).is_file()):
            return LEGACY_RUNLOG
    return f"{META}/{name}"


def path(project: str | Path, name: str) -> str:
    # Relative storage keys always use `/`; callers expect one native path back.
    # On Windows the unnormalized join kept mixed separators and broke path checks.
    return os.path.normpath(os.path.join(project, relative(project, name)))


def protected_engine_path(rel: str) -> bool:
    """Never ship, retire or restore local data or the whole engine directory."""
    parts = rel.casefold().split("/")
    return parts[0] == ".aurora" and (len(parts) == 1 or parts[1] in ("state", "cache"))

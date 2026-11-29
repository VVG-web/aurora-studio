#!/usr/bin/env python3
"""aurora_update.py — обновить движок Aurora в работающем проекте (подход A).

Перезаписывает В ПРОЕКТЕ только инженерные файлы из `engine_manifest.txt`.
Контент проекта (aurora.config.yaml, AuroraKnowledgeDB, Raw, Sources, Deliverables,
Artifacts, Workspaces, Templates/, Prompts/) не трогается.

По умолчанию — DRY-RUN: показывает, что изменится, с кратким диффом. Запись — с --apply.

  python3 <kit>/aurora.py update <project>            # dry-run
  python3 <kit>/aurora.py update <project> --apply     # записать

Правила манифеста:
  обычная строка          — перезаписать файл 1:1
  (sync) <kind>           — обновить тело каждого .claude/skills/<kind>-<slug>/SKILL.md,
                            подставив имя/slug из конфига (slug в имени папки сохраняется)
  (agents) AGENTS.md      — регенерировать из шаблона с полями проекта из конфига
  (seed) <dir>            — Templates/Prompts: не перезаписывать, изменённое класть рядом
                            как <файл>.new; TemplatesCommon: заменить файл версией кита

Проект может отказаться от обновлений отдельных путей — `aurora.update_ignore.txt`
(glob-шаблоны, по одному в строке). Полезно для шаблонов, локализованных под проект:
иначе update предлагает одни и те же .new на каждом запуске.

Режим `--engine-only` — подготовка движка на этой машине. Копирует только пути под `.aurora/` из
манифеста (скрипты, навыки, документы, коннекторы): папка локальная и вне git, поэтому клон
проекта приходит без неё. Файлов проекта и git это не касается; остальное обновление (AGENTS.md,
шаблоны, схема папок, правила .gitignore) остаётся за полным `kit:update`. Панель вызывает этот
режим сама при выборе проекта с неполным движком и по кнопке «Подготовить проект».

Панель: `kit:update`
В отчётах и рекомендациях называйте эту команду так, как она называется в панели
и в реестре, — а не путём к скрипту: человек нажимает кнопку, а не набирает python3.
"""
from __future__ import annotations
import argparse, difflib, os, re, subprocess, sys
import json
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from aurora_common import connector_scripts, load_connector_manifest, python_executable, utc_today, write_text_atomic  # noqa: E402
from aurora_common import configure_merge_driver as configure_merge_driver_common  # noqa: E402
try:
    from aurora_common import ENGINE_BEHIND, engine_status, kit_engine_api, version_key  # noqa: E402 — версии и статус движка: одно определение
except ImportError:
    # Долгоживущий процесс (панель, запущенная до `git pull` кита) держит в памяти прежний `aurora_common` без этих имён:
    # модуль импортируется, а то, что без них не обойтись, говорит понятно, а не `ImportError` на импорте.
    ENGINE_BEHIND = ("behind_minor", "behind_patch")

    def version_key(v) -> tuple:
        nums = [int(x) for x in re.findall(r"\d+", str(v).split("+")[0])[:3]]
        return tuple(nums + [0] * (3 - len(nums)))

    def kit_engine_api(kit) -> int:
        return 1

    def engine_status(*_a, **_k):
        raise RuntimeError("в памяти aurora_common прежней версии (кит обновлён под работающим процессом): перезапустите панель")
import folder_guides as FG  # noqa: E402 — описания папок проекта (README.md)
import engine_txn as ETX  # noqa: E402 — проверка до записи, снимок, метка и откат обновления движка (BL-LCY-07)
import project_storage as storage  # noqa: E402
import storage_migration as migration  # noqa: E402
import storage_migration_status as storage_status  # noqa: E402
from project_tree import BoundaryError, ProjectTree, delivery_path  # noqa: E402

def find_kit() -> Path:
    """Где лежит kit. Копия этого скрипта живёт и в проекте — она обновлять не умеет.

    Обновление берёт файлы из kit'а: манифест, схему папок, версию. Если скрипт запущен
    из `.aurora/scripts/` проекта, рядом лежит `kit_path.txt` — путь, записанный при
    установке. Тогда работаем от него, а не от папки проекта: иначе update решит, что
    проект и есть kit, и упадёт на отсутствующем манифесте.
    """
    here = Path(__file__).resolve().parents[1]
    if (here / "engine_manifest.txt").is_file():
        return here
    hint = here / "kit_path.txt"          # .aurora/kit_path.txt
    if hint.is_file():
        kit = Path(hint.read_text(encoding="utf-8").strip()).expanduser()
        if (kit / "engine_manifest.txt").is_file():
            return kit
    return here


KIT = find_kit()
MANIFEST = KIT / "engine_manifest.txt"
STRUCTURE = KIT / "structure_dirs.txt"
VERSION_FILE = KIT / "VERSION"


def _lp():
    """Реестр локальных путей; на старом `aurora_common` его нет — None."""
    try:
        from aurora_common import load_local_paths
    except ImportError:
        return None
    return load_local_paths()


# Те же переменные, что выбрасывает коммит панели и реестр: иначе очистка вложенного
# проекта смотрела бы чужой индекс. Здесь — запасной путь, когда реестра рядом нет.
GIT_CONTEXT_VARS = ("GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE")


def _git_env() -> dict:
    env = {k: v for k, v in os.environ.items() if k not in GIT_CONTEXT_VARS}
    # The state check reads git's own words ("not a git repository"): the
    # owner's locale must not turn the answer into an unknown failure.
    env.update({"LC_ALL": "C", "LANGUAGE": "C", "LC_MESSAGES": "C"})
    return env


def _config_mirror_paths(target: Path):
    """Пути зеркал подключённых модулей так, как их отдаёт реестр (из конфига — как написал владелец)."""
    sys.path.insert(0, str(KIT / "scripts"))
    try:
        import sources_registry as R
    except ImportError:
        return []
    # путь из манифеста реестр уже проверил (`load()`: «../outside» отброшен вместе с модулем);
    # путь из конфига проекта пишет сам владелец и отдаётся как есть
    return [i["path"] for i in R.instances(str(target)) if i["path"]]


def _outside_project(path: str) -> bool:
    """Путь выходит за проект: абсолютный (в том числе «\\x», «C:/x») или с сегментом «..».

    Проверка лексическая и нарочно мягче `ext_safe_relpath`: «Sources/Wiki (old)» владельца — внутри проекта.
    """
    p = path.replace("\\", "/")
    return p.startswith("/") or bool(re.match(r"[A-Za-z]:", p)) or ".." in p.split("/")


def mirror_dirs(target: Path):
    """Папки зеркал подключённых модулей, которые `update` вправе создать: их нет в схеме, их заявляет реестр.

    Путь зеркала вне проекта (`../Shared/Confluence`, абсолютный) сюда не входит: значение владельца реестр
    отдаёт как есть и не правит, но `update` не создаёт за него папок за пределами проекта (`outside_mirror_dirs`).
    """
    return [d for d in _config_mirror_paths(target) if not _outside_project(d)]


def outside_mirror_dirs(target: Path):
    """Пути зеркал из конфига, выходящие за проект: `update` папок для них не создаёт."""
    return [d for d in _config_mirror_paths(target) if _outside_project(d)]


def missing_dirs(target: Path):
    """Стандартные папки схемы и зеркал, которых нет в проекте (создаются идемпотентно)."""
    return [d for d in project_dirs(target) if not (target / d).is_dir()]


def project_dirs(target: Path):
    schema = []
    if STRUCTURE.is_file():
        schema = [l.strip() for l in STRUCTURE.read_text(encoding="utf-8").splitlines()
                  if l.strip() and not l.strip().startswith("#")]
    return list(dict.fromkeys(schema + mirror_dirs(target)))


# ---------- чтение конфига проекта (нужно для (sync)/(agents)) ----------

def project_fields(target: Path) -> dict:
    cfg = target / "aurora.config.yaml"
    f = {"name": target.name, "slug": target.name, "jira": "PROJECT", "space": "SPACE"}
    if cfg.is_file():
        t = cfg.read_text(encoding="utf-8", errors="replace")
        def g(key, default):
            m = re.search(rf'^\s*{key}\s*:\s*"?([^"\n#]+?)"?\s*$', t, re.M)
            v = m.group(1).strip() if m else default
            # Значение не в UTF-8 (правка в cp1251) читается «с заменой» и стало бы мусором в
            # AGENTS.md и прочих файлах, которые update переписывает; берём значение по умолчанию.
            return default if "\ufffd" in v else v
        f["name"] = g("name", f["name"])
        f["slug"] = g("slug", f["slug"])
        f["jira"] = g("project_key", f["jira"])
        f["space"] = g("space", f["space"])
    return f


def fill(text: str, f: dict) -> str:
    return (text.replace("{{PROJECT_NAME}}", f["name"])
                .replace("{{PROJECT_SLUG}}", f["slug"])
                .replace("{{JIRA_KEY}}", f["jira"])
                .replace("{{CONFLUENCE_SPACE}}", f["space"])
                .replace("{{DATE}}", utc_today())
                .replace("{{YEAR}}", utc_today()[:4]))


# ---------- разбор манифеста ----------

def parse_manifest():
    rows = []
    for line in MANIFEST.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=>" not in line:
            continue
        src, dst = (x.strip() for x in line.split("=>", 1))
        target = re.sub(r"^\(\w+\)\s*", "", dst)
        if target:
            delivery_path(target)
        rows.append((src, dst))
    return rows


def retired_paths() -> list:
    """Файлы движка, выведенные из состава: строки `- <путь>` в манифесте.

    Слияние скриптов оставляло в проектах их прежние копии: команда уже исполняется другим
    файлом, а старый лежит рядом, работает по-своему и расходится с kit'ом. Список ведётся
    руками — угадывать «чужое это или наше» обновление не имеет права.
    """
    out = []
    for line in MANIFEST.read_text(encoding="utf-8").splitlines():
        line = line.split("#")[0].strip()
        if line.startswith("- ") and "=>" not in line:
            rel = line[2:].strip()
            delivery_path(rel)
            out.append(rel)
    return out


# ---------- переезд движка из `.opencode/` (1.158.0) ----------
#
# До 1.158.0 движок жил в `.opencode/` — папке харнесса OpenCode — и ездил по git проекта.
# Теперь он в своей `.aurora/` и вне git: харнессы у каждого свои, движок — копия кита.
# Переезд раскладывает прежнюю папку по смыслу, ничего чужого не удаляя:
#   данные движка (состояние, прогоны, вложения, кэш) → `.aurora/`;
#   журнал запусков → отдельно через перенос локального состояния;
#   update_ignore → `aurora.update_ignore.txt` в корне проекта;
#   навыки проекта → `.claude/skills/` (общие, в git); скрипты проекта → `Scripts/`;
#   копии кита убираются — их заново ставит обновление в `.aurora/`;
#   файлы самого OpenCode и всё незнакомое остаются на месте и называются в отчёте.

LEGACY = ".opencode"
ENGINE = ".aurora"
LEGACY_DATA = ("state", "runs", "cache", "context")
# Что движок клал в `.opencode/` сам — копии кита: их ставит обновление в `.aurora/`.
LEGACY_ENGINE_DIRS = ("connectors", "docs", "vendor", "reports", "__pycache__")
LEGACY_ENGINE_FILES = ("commands.txt", "structure_dirs.txt", "moc_groups.txt", "scenarios.txt",
                       "kit_path.txt", "aurora.env.local.example")
# Скрипты, выведенные из кита раньше, чем появился список `- <путь>` в манифесте.
KIT_LEFTOVERS = ("kb_verify.py",)
JUNK = (".DS_Store", "Thumbs.db", "desktop.ini")
# Где у проекта бывают ссылки на пути движка: шаблоны, промпты, навыки, свои скрипты.
REWRITE_DIRS = ("Templates", "Prompts", "TemplatesCommon", "Scripts", ".claude/skills")
REWRITE_EXT = (".md", ".txt", ".py", ".sh", ".json", ".yaml", ".yml")


def legacy_paths(text: str) -> str:
    """Пути прежней раскладки (до 1.158.0) → новые: навыки кита и движок — `.aurora/`,
    навыки проекта — `.claude/skills/`. Журнал ведёт резолвер локального состояния."""
    if LEGACY + "/" not in text:
        return text
    text = re.sub(r"\.opencode/skills/(?!aurora-)", ".claude/skills/", text)
    text = text.replace(".opencode/update_ignore.txt", UPDATE_IGNORE)
    return re.sub(r"\.opencode/(?!run_log\.md\b)", ".aurora/", text)


def relayout_rewrites(target: Path) -> list:
    """Что поправить в ссылках на прежний движок в текстах проекта."""
    done = []
    for base in REWRITE_DIRS:
        root = target / base
        if not root.is_dir():
            continue
        for p in sorted(root.rglob("*")):
            if not p.is_file() or p.suffix.lower() not in REWRITE_EXT or p.name.endswith(".new"):
                continue
            try:
                text = p.read_text(encoding="utf-8")
            except (OSError, UnicodeDecodeError):
                continue
            fixed = legacy_paths(text)
            if fixed != text:
                done.append((p.relative_to(target).as_posix(), fixed))
    return done


def _kit_script_names() -> set:
    names = {p.name for p in (KIT / "scripts").rglob("*") if p.is_file()}
    names |= {Path(dst).name for _src, dst in parse_manifest()}
    return names | set(KIT_LEFTOVERS)


def _kit_skill_names() -> set:
    return {p.name for p in (KIT / "skills").iterdir() if p.is_dir()}


def relayout_plan(target: Path) -> dict:
    """Что переезд сделает в проекте: {moves: [(откуда, куда)], drop: [пути], keep: [пути],
    clash: [(откуда, куда)]}. Пути — от корня проекта. Нет `.opencode/` — пусто."""
    old = target / LEGACY
    out = {"moves": [], "drop": [], "keep": [], "clash": []}
    if not old.is_dir():
        return out

    def move(src: str, dst: str):
        (out["clash"] if (target / dst).exists() else out["moves"]).append((src, dst))

    for name in sorted(p.name for p in old.iterdir()):
        rel = f"{LEGACY}/{name}"
        if name in JUNK:
            out["drop"].append(rel)
        elif name in LEGACY_DATA:
            for child in sorted((old / name).iterdir()):
                move(f"{rel}/{child.name}", f"{ENGINE}/{name}/{child.name}")
        elif name == "run_log.md":
            out["keep"].append(rel)          # storage_migration handles this, never recreate the meta file
        elif name == "update_ignore.txt":
            move(rel, UPDATE_IGNORE)
        elif name == "ping-state.json":
            move(rel, f"{ENGINE}/{name}")
        elif name == "skills":
            kit = _kit_skill_names()
            for sk in sorted(p for p in (old / name).iterdir()):
                if sk.name in kit or sk.name in JUNK:
                    out["drop"].append(f"{rel}/{sk.name}")
                elif sk.is_dir() and (sk / "SKILL.md").is_file():
                    move(f"{rel}/{sk.name}", f".claude/skills/{sk.name}")
                else:
                    out["keep"].append(f"{rel}/{sk.name}")
        elif name == "scripts":
            kit = _kit_script_names()
            for sc in sorted(p for p in (old / name).iterdir()):
                if sc.name in kit or sc.is_dir() or sc.name in JUNK or sc.name == ".gitkeep":
                    out["drop"].append(f"{rel}/{sc.name}")
                else:
                    move(f"{rel}/{sc.name}", f"Scripts/{sc.name}")
        elif name in LEGACY_ENGINE_DIRS or name in LEGACY_ENGINE_FILES:
            out["drop"].append(rel)
        else:
            out["keep"].append(rel)           # OpenCode (package.json, node_modules…) и чужое
    return out


def relayout_moves(target: Path, rp: dict) -> list:
    """Переложить данные, журнал, навыки и скрипты проекта. → что не вышло."""
    import shutil
    failed = []
    for src, dst in rp["moves"]:
        s, d = target / src, target / dst
        try:
            d.parent.mkdir(parents=True, exist_ok=True)
            shutil.move(str(s), str(d))
        except OSError as e:
            failed.append(f"{src} → {dst}: {e}")
    ui = target / UPDATE_IGNORE
    if ui.is_file():
        # Пути в списке — к навыкам на прежнем месте: правило должно указывать на новое.
        try:
            text = ui.read_text(encoding="utf-8")
        except UnicodeDecodeError:
            text = None          # не UTF-8 — не наш текст: молча не переписываем
        fixed = re.sub(r"\.(?:opencode|aurora)/skills/", ".claude/skills/", text or "")
        if text is not None and fixed != text:
            write_text_atomic(ui, fixed)
    return failed


def relayout_cleanup(target: Path, rp: dict) -> list:
    """Убрать из `.opencode/` копии кита — после того как движок встал в `.aurora/`.
    Пустую папку — тоже. → что не вышло."""
    import shutil
    failed = []
    for rel in rp["drop"]:
        p = target / rel
        try:
            if p.is_dir() and not p.is_symlink():
                shutil.rmtree(p)
            elif p.exists() or p.is_symlink():
                p.unlink()
        except OSError as e:
            failed.append(f"{rel}: {e}")
    old = target / LEGACY
    for d in sorted((x for x in old.rglob("*") if x.is_dir()), key=lambda x: -len(x.parts)) \
            if old.is_dir() else []:
        try:
            d.rmdir()                          # только пустые: непустую rmdir не тронет
        except OSError:
            pass
    try:
        old.rmdir()
    except OSError:
        pass
    return failed


def agent_running(target: Path) -> str:
    """Идёт ли в проекте пишущий прогон агента (замок на новом или прежнем месте)."""
    from aurora_common import lock_holder
    for base in (ENGINE, LEGACY):
        held = lock_holder(target / base / "state" / "agent.lock")
        if held:
            return f"{held.get('task')} (pid {held.get('pid')})"
    return ""


def print_guides(guides: list) -> None:
    if not guides:
        return
    new = [g for g in guides if g[2] == "create"]
    print(f"\nОписания папок (README.md): создать {len(new)}, обновить {len(guides) - len(new)}")
    for rel, _text, kind in guides[:60]:
        print(f"  {'+' if kind == 'create' else '~'} {rel}")


def print_relayout(rp: dict) -> None:
    if not (rp["moves"] or rp["drop"] or rp["clash"]):
        return
    print("Переезд движка из .opencode/ в .aurora/ (1.158.0):")
    data = {}
    for src, dst in rp["moves"]:
        parts = src.split("/")
        if len(parts) > 2 and parts[1] in LEGACY_DATA:
            data.setdefault(parts[1], 0)
            data[parts[1]] += 1
            continue
        print(f"  → {src}  ⇒  {dst}")
    for name, n in sorted(data.items()):
        print(f"  → {LEGACY}/{name}/ ({n})  ⇒  {ENGINE}/{name}/")
    for src, dst in rp["clash"]:
        print(f"  ! {src}: на месте уже есть {dst} — остаётся как было, сравните сами")
    if rp["drop"]:
        print(f"  − копии кита в .opencode/ уберутся после установки движка: {len(rp['drop'])}")
    for rel in rp["keep"]:
        print(f"  · {rel} — не движок (OpenCode или ваше), остаётся")
    print()


# ---------- планирование изменений ----------

class Change:
    def __init__(self, kind, path, new_text=None, note="", external=None):
        self.kind = kind      # write | seed-write | seed-new | drop | skip
        self.path = path      # относительный путь в проекте
        self.new_text = new_text
        self.note = note
        self.external = external  # реальный путь, если запись уходит за пределы проекта (симлинк)


def _external_target(target: Path, dst: Path):
    """Если dst (через симлинки) резолвится ВНЕ дерева проекта — вернуть реальный путь."""
    try:
        real = dst.resolve()
        target.resolve().relative_to  # noqa
        real.relative_to(target.resolve())
        return None
    except (ValueError, OSError):
        try:
            return dst.resolve()
        except OSError:
            return None


UPDATE_IGNORE = "aurora.update_ignore.txt"       # с 1.158.0 — в корне проекта, в git


def load_ignore(target: Path) -> list:
    """Пути, которые проект сознательно ведёт по-своему (`aurora.update_ignore.txt`).

    Без этого списка `update` бесконечно предлагает одни и те же `.new` для шаблонов,
    локализованных под проект: их отвергают, а на следующем обновлении они возвращаются.
    Формат: по одному glob-шаблону в строке, `#` — комментарий. До 1.158.0 файл лежал в
    папке движка — читаем и оттуда, пока перенос его не переложил.
    """
    path = target / UPDATE_IGNORE
    if not path.is_file():
        path = target / LEGACY / "update_ignore.txt"
    if not path.is_file():
        return []
    out = []
    for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
        line = line.strip()
        if line and not line.startswith("#"):
            out.append(line)
    return out


# Манифесты коннекторов кита, которые последний `plan()` пропустил: причины печатает `run()`.
SKIPPED_CONNECTORS: list = []


def _seed_same(left: str, right: str) -> bool:
    """Тот же текст поставки: точный или отличающийся только путями прежнего движка."""
    return left == right or legacy_paths(left) == right or legacy_paths(right) == left


def _seed_text(path: Path):
    try:
        return path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None


def _new_variants(dst: Path) -> list[Path]:
    """Все варианты `<файл>.new`, включая `<файл>.new.1` и `<файл>.new2`."""
    prefix = dst.name + ".new"
    try:
        entries = list(dst.parent.iterdir())
    except OSError:
        return []
    out = []
    for path in entries:
        if not path.is_file() or not path.name.startswith(prefix):
            continue
        tail = path.name[len(prefix):]
        if not tail or tail.isdigit() or (tail.startswith(".") and tail[1:].isdigit()):
            out.append(path)
    return sorted(out, key=lambda path: path.name)


def _next_new_path(dst: Path, freed: set) -> Path:
    """Свободное имя для нового `.new`: занятые варианты не перезаписываем."""
    candidate = dst.with_name(dst.name + ".new")
    if not candidate.exists() or candidate in freed:
        return candidate
    n = 1
    while True:
        candidate = dst.with_name(f"{dst.name}.new.{n}")
        if not candidate.exists() or candidate in freed:
            return candidate
        n += 1


def plan(target: Path, f: dict):
    changes = []
    SKIPPED_CONNECTORS.clear()
    ignore = load_ignore(target)

    def diff_or_new(rel_dst: str, new_text: str, seed=False):
        delivery_path(rel_dst)
        from fnmatch import fnmatch
        probe = rel_dst[:-4] if rel_dst.endswith(".new") else rel_dst
        if any(fnmatch(probe, pat) or fnmatch(rel_dst, pat) for pat in ignore):
            return
        dst = target / rel_dst
        ext = _external_target(target, dst) if dst.exists() or dst.parent.is_symlink() else None
        common = seed and rel_dst.startswith("TemplatesCommon/")
        variants = _new_variants(dst) if seed else []
        old = _seed_text(dst) if dst.is_file() else None
        if old is None and dst.is_file():
            old = ""                       # файл есть, но не читается: считаем его отличающимся
        stale = []
        if common:
            stale = variants
        elif old is not None:
            stale = [p for p in variants if _seed_same(_seed_text(p) or "", old)]
        for path in stale:
            note = ("старый .new удалён: каталог TemplatesCommon ведёт кит"
                    if common else "устаревший .new совпал с оригиналом")
            changes.append(Change("drop", path.relative_to(target).as_posix(),
                                  note=note))
        freed = set(stale)
        if dst.is_file():
            # Файл, оборванный посреди записи (убитый процесс), может быть не UTF-8: он просто
            # «отличается» и перепишется, а не роняет каждое следующее обновление.
            if old == new_text or legacy_paths(new_text) == old:
                return  # идентично — нечего делать
            if not common and legacy_paths(old) == new_text:
                # Разница только в путях движка (`.opencode/` → `.aurora/`, 1.158.0): это
                # не правка кита, а переезд — поправить на месте, без `.new` на разбор.
                changes.append(Change("write", rel_dst, new_text, "пути движка → .aurora/", ext))
                return
            if common:
                changes.append(Change("seed-write", rel_dst, new_text,
                                      "общий шаблон кита заменён", ext))
            elif any(_seed_same(_seed_text(p) or "", new_text) for p in variants if p not in stale):
                # Такой текст уже лежит в одном из вариантов — новый `.new` не плодим.
                return
            elif seed:
                path = _next_new_path(dst, freed)
                changes.append(Change("seed-new", path.relative_to(target).as_posix(), new_text,
                                      "изменён в kit — рядом положен .new (вариант 1)", ext))
            else:
                changes.append(Change("write", rel_dst, new_text, _short_diff(old, new_text), ext))
        else:
            if common:
                changes.append(Change("seed-write", rel_dst, new_text, "новый общий шаблон", ext))
            elif seed:
                for path in variants:
                    text = _seed_text(path)
                    if text is not None and _seed_same(text, new_text):
                        changes.append(Change("drop", path.relative_to(target).as_posix(),
                                              note="устаревший .new совпал с новой поставкой"))
                changes.append(Change("seed-new", rel_dst, new_text, "новый файл", ext))
            else:
                changes.append(Change("write", rel_dst, new_text, "новый файл", ext))

    for src, dst in parse_manifest():
        sm = re.match(r"\((\w+)\)\s*(.*)", dst)   # у правила может не быть аргумента
        if not sm:  # обычная перезапись
            diff_or_new(dst, (KIT / src).read_text(encoding="utf-8"))
            continue
        rule, arg = sm.group(1), sm.group(2).strip()
        if rule == "connectors":
            for man in sorted((KIT / src).glob("*/connector.json")):
                # Кривой манифест (нет id, не JSON, корень не объект, api_version из будущего) —
                # строка в отчёт и пропуск одного модуля: update всех проектов не падает.
                m, why = load_connector_manifest(man)
                if m is None:
                    SKIPPED_CONNECTORS.extend(why)
                    continue
                diff_or_new(f".aurora/connectors/{m['id']}.json",
                            man.read_text(encoding="utf-8"))
                for script in connector_scripts(m):
                    # скрипт модуля (запуска или операций) может лежать рядом с манифестом
                    # (доустановленный модуль, операции встроенного) или в scripts/ kit'а
                    # (встроенный — его же импортируют панель и publish_doc)
                    body = man.parent / script
                    body = body if body.is_file() else KIT / "scripts" / script
                    if body.is_file():
                        diff_or_new(f".aurora/scripts/{script}",
                                    body.read_text(encoding="utf-8"))
                skill, tpl = m.get("run", {}).get("skill", ""), man.parent / "SKILL.md"
                # Тело sync-скилла проект часто дорабатывает под свой контур (правила
                # синка, батчи, ссылки на файлы правил). Поэтому НЕ перезаписываем: если
                # файл есть и отличается — кладём kit-версию рядом как .new.
                if skill and tpl.is_file():
                    for folder in sorted((target / ".claude/skills").glob(f"{skill}-*")):
                        if folder.is_dir():
                            diff_or_new(f".claude/skills/{folder.name}/SKILL.md",
                                        fill(tpl.read_text(encoding="utf-8"), f), seed=True)
        elif rule == "launcher":
            # путь к kit'у подставляем при раскладке: у каждой машины он свой
            body = (KIT / src).read_text(encoding="utf-8").replace("{{KIT_PATH}}", str(KIT))
            diff_or_new(arg, body)
        elif rule == "agents":
            diff_or_new(arg, fill((KIT / src).read_text(encoding="utf-8"), f))
        elif rule == "seed":
            src_path = KIT / src
            if src_path.is_dir():
                for p in src_path.rglob("*"):
                    if p.is_file():
                        diff_or_new(f"{arg}/{p.relative_to(src_path).as_posix()}",
                                    p.read_text(encoding="utf-8"), seed=True)
            elif src_path.is_file():
                # Одиночный файл-заготовка (пустой ростер, пустой список событий).
                # Правило умело только папки, и такая строка манифеста молча не делала
                # ничего: заготовка не появлялась, а отчёт собирался без ролей.
                diff_or_new(arg, src_path.read_text(encoding="utf-8"), seed=True)
    return changes


def _short_diff(old: str, new: str, ctx=1) -> str:
    d = list(difflib.unified_diff(old.splitlines(), new.splitlines(),
                                  lineterm="", n=ctx))
    body = [l for l in d[2:] if l and l[0] in "+-"]
    plus = sum(1 for l in body if l.startswith("+"))
    minus = sum(1 for l in body if l.startswith("-"))
    return f"~{plus}+/{minus}-"


# ---------- версии ----------

def kit_version() -> str:
    return VERSION_FILE.read_text(encoding="utf-8").strip() if VERSION_FILE.is_file() else "0.0.0"


def project_version(target: Path) -> str:
    vf = Path(storage.path(target, storage.STAMP))
    return vf.read_text(encoding="utf-8").strip() if vf.is_file() else "(нет штампа, до 1.0.0)"


def stamp_version(tree: ProjectTree, ver: str, *, activate: bool = False, budget: migration.Budget | None = None):
    rel = storage.local_rel(storage.STAMP)
    if not storage.VERSION.fullmatch(ver):
        raise BoundaryError(rel, "недействительная версия кита")
    if tree.has_git:
        migration.check_destinations(tree, [rel])
    data = (ver + "\n").encode("utf-8")
    if activate or tree.check_file(rel) is None or tree.read(rel) != data:
        guard = (lambda: budget.check(rel)) if budget is not None else None
        tree.write(rel, data, exclusive=activate, mode=0o600, before_publish=guard)


# ---------- движок проекта на этой машине ----------
#
# `.aurora/` — копия движка на ЭТОМ компьютере, вне git: клон проекта приходит без неё. Панель
# в таком проекте молча брала скрипты из кита, а полусобранная копия (нет `scripts/agents/`)
# давала странные сбои — «мимо Pydantic AI» при зелёной установке. Здесь копия сверяется с
# манифестом и достраивается; файлов проекта и git это не касается.

KIT_POINTER = f"{ENGINE}/kit_path.txt"
ENGINE_MARK = f"{ENGINE}/engine_version.txt"      # версия кита, с которой скопирован движок на этой машине


def stamp_engine(target: Path, ver: str, *, tree: ProjectTree) -> None:
    """Метка копии движка: с какой версией кита совпадает `.aurora/` на этой машине.

    Не переключает хранилище: метка говорит только о копии скриптов на компьютере."""
    if (target / ENGINE).is_dir() and not _symlink_path(target, ENGINE_MARK) and not _ignored(ENGINE_MARK, load_ignore(target)):
        _write_if_changed(tree, ENGINE_MARK, ver + "\n")


def engine_targets() -> list:
    """Пути под `.aurora/`, которые манифест кладёт в проект. Проекта не читает.

    Тот же разбор строк, что у `plan()` (обычные пути и модули источников); тест сверяет оба."""
    out = []
    for src, dst in parse_manifest():
        sm = re.match(r"\((\w+)\)\s*(.*)", dst)
        if not sm:
            if dst.startswith(ENGINE + "/"):
                out.append(dst)
        elif sm.group(1) == "connectors":
            for man in sorted((KIT / src).glob("*/connector.json")):
                m, _why = load_connector_manifest(man)
                if m is None:
                    continue
                out.append(f"{ENGINE}/connectors/{m['id']}.json")
                for script in connector_scripts(m):
                    if (man.parent / script).is_file() or (KIT / "scripts" / script).is_file():
                        out.append(f"{ENGINE}/scripts/{script}")
    return list(dict.fromkeys(out))


def _ignored(rel: str, ignore: list) -> bool:
    from fnmatch import fnmatch
    return any(fnmatch(rel, pat) for pat in ignore)


def _read_version(path: Path) -> str:
    try:
        v = path.read_text(encoding="utf-8").strip()
    except (OSError, UnicodeDecodeError):
        return ""
    return v if re.match(r"\d", v) else ""


def mark_version(target: Path) -> str:
    """Версия кита, с которой скопирован движок на этой машине (метка копии); нет метки — пусто."""
    return _read_version(target / ENGINE_MARK)


def copy_version(target: Path) -> str:
    """Версия движка в `.aurora/` для показа: метка копии, а нет её — штамп проекта (`aurora_version.txt`)."""
    return mark_version(target) or _read_version(Path(storage.path(target, storage.STAMP)))


def _witness_differs(target: Path, ignore: list) -> bool:
    """Свидетель устаревшей копии без метки: реестр команд в `.aurora/` расходится с китовым.

    Копии, сделанные до метки, версии не помнят, а штамп проекта едет через git и может быть новее
    копии на этой машине. Реестр команд меняется почти с каждым выпуском, читается за миллисекунду."""
    if _ignored(f"{ENGINE}/commands.txt", ignore):
        return False
    try:
        return (target / ENGINE / "commands.txt").read_text(encoding="utf-8") != \
            (KIT / "commands.txt").read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return False


def _pointer_ok(target: Path) -> bool:
    """`kit_path.txt` ведёт в кит: копии скриптов проекта берут от него манифест, версию и настройку."""
    try:
        kit = Path((target / KIT_POINTER).read_text(encoding="utf-8").strip()).expanduser()
    except (OSError, UnicodeDecodeError, ValueError):
        return False
    return (kit / "engine_manifest.txt").is_file()


def engine_state(target: Path) -> dict:
    """Состояние движка проекта на этой машине: сверка `.aurora/` с манифестом и версией кита.

    `state`: `ok` — всё на месте; `missing` — движка нет вовсе (клон без `.aurora/`); `incomplete` —
    не хватает файлов манифеста (они в `missing`); `stale` — версия копии ниже кита (или движок
    ещё в прежней `.opencode/`: `legacy`); `unknown` — кита с манифестом не видно. Читает только
    пути: ни сети, ни содержимого файлов."""
    kit = kit_version()
    out = {"state": "unknown", "missing": [], "total": 0, "copy": "", "kit": kit, "legacy": False,
           "status": "unknown", "status_reason": "", "stamp_ahead": False}
    if not MANIFEST.is_file():
        return out
    out["copy"] = copy_version(target)
    if (target / LEGACY / "scripts").is_dir() and not (target / ENGINE / "scripts").is_dir():
        return {**out, "state": "stale", "legacy": True}       # переезд в .aurora/ — только полным kit:update
    ignore = load_ignore(target)
    files = [p for p in engine_targets() if not _ignored(p, ignore)]
    missing = [p for p in files if not (target / p).is_file()]
    wanted = list(files)
    if not _ignored(KIT_POINTER, ignore):
        wanted.append(KIT_POINTER)
        if not _pointer_ok(target):
            missing.append(KIT_POINTER)
    out.update(missing=missing, total=len(wanted))
    # «Отстала ли версия» решает единый статус (`aurora_common.engine_status`), а не своё сравнение строк: он же даёт
    # панели, гейту маршрутов, «Обновить все» и доктору один ответ. Оборванное обновление тоже требует обновления.
    es = engine_status(target, kit, kit_engine_api(KIT))
    out.update(status=es["status"], status_reason=es["reason"], stamp_ahead=es["stamp_ahead"],
               stamp_reason=es["stamp_reason"])
    # Отстал только штамп проекта (копия совпала с китом): копия на месте, проекту нужно полное обновление, а не
    # «Подготовить проект» — иначе панель достраивала бы свежую копию по кругу.
    behind = (es["status"] in ENGINE_BEHIND and not es.get("stamp_behind")) or es["status"] == "partial"
    if files and len([m for m in missing if m != KIT_POINTER]) >= len(files):
        out["state"] = "missing"                  # ни одного файла манифеста: движка на машине нет
    elif missing:
        out["state"] = "incomplete"
    elif mark_version(target):
        out["state"] = "stale" if behind else "ok"
    else:
        # метки нет (копия старше метки): версию подскажет штамп проекта — нижняя оценка — и свидетель
        out["state"] = "stale" if behind or _witness_differs(target, ignore) else "ok"
    return out


def _inside(target: Path, path: Path) -> bool:
    try:
        Path(os.path.realpath(path)).relative_to(os.path.realpath(target))
        return True
    except ValueError:
        return False


def _git_ignored(target: Path, rel: str):
    """Закрыт ли путь правилом git: True/False; None — это не репозиторий или git недоступен."""
    try:
        cp = subprocess.run(["git", "-C", str(target), "check-ignore", "-q", "--", rel],
                            capture_output=True, timeout=20)
    except (OSError, subprocess.SubprocessError):
        return None
    return True if cp.returncode == 0 else False if cp.returncode == 1 else None


def _symlink_path(target: Path, rel: str) -> bool:
    """A link in the path itself: any parent or the final component."""
    path = Path(target)
    for part in Path(rel).parts:
        path = path / part
        if path.is_symlink():
            return True
    return False


def _write_if_changed(tree: ProjectTree, rel: str, text: str) -> None:
    data = text.encode("utf-8")
    if tree.check_file(rel) is None or tree.read(rel) != data:
        tree.write(rel, data)


def check_engine_set(target: Path, items, extra=()) -> list:
    """Проверка набора файлов движка до записи (`engine_txn.verify_overlay`) → список проблем. `extra` — файлы, которые
    обновление запишет следом через ссылки (общий движок): они входят в состав после обновления, хотя этим шагом не пишутся."""
    staged = {rel[len(ENGINE) + 1:]: text for rel, text in list(items) + list(extra)}
    return ETX.verify_overlay(staged, target / ENGINE / "scripts", {p.stem for p in (KIT / "scripts").glob("*.py")})


def configure_merge_driver(target: Path) -> bool:
    """Настроить git merge drivers на effective_python, а не `python3` из PATH.

    Драйвер вызывает git, а не движок, но интерпретатор должен быть тем же, что у
    подсистемы: иначе на машине с двумя Python merge идёт не тем, чем всё остальное.
    """
    return configure_merge_driver_common(target)


def _check_engine_paths(tree: ProjectTree, paths=()) -> None:
    tree.check_dir("AuroraKnowledgeDB")
    for rel in dict.fromkeys([ETX.UPDATE_LOCK, ETX.PENDING, ENGINE_MARK, KIT_POINTER, ETX.LOCK_FILE,
                              storage.local_rel(storage.STAMP), *paths]):
        if not _symlink_path(tree.root, rel):
            tree.check_file(rel)


def apply_engine(target: Path, items: list, gone: list, ver: str, from_ver: str, effects=(), extra=(), *, tree=None) -> dict:
    """Положить файлы движка проекта как одну операцию: проверка → снимок → метка → запись → сверка → (при сбое) откат.

    `items` — [(путь от корня проекта, новый текст)] под `.aurora/`, `gone` — выведенные файлы к удалению. Скрипты
    проверяются ДО первой записи (`check_engine_set`): сломанный набор не ляжет в проект и не оставит смешанный движок.
    Перед записью снимается копия заменяемого и удаляемого (вне проекта, три последних), создаётся метка
    `update.pending` — её снимает только конец обновления. Повторный запуск после обрыва продолжает ту же операцию:
    новый снимок не снимается, прежний дополняется, и откат ведёт к состоянию до первой попытки. После записи хеш каждого
    файла сверяется с проверенным текстом, а скрипты компилируются; расхождение откатывает файлы из снимка.
    → {ok, stage (`verify` / `snapshot` — ничего не тронуто; `write` — откат), problems, backup, restored}."""
    res = {"ok": False, "stage": "", "problems": [], "backup": "", "restored": False}
    paths = [rel for rel, _ in [*items, *extra]] + list(gone)
    if any(not ETX._engine_rel(rel) for rel in paths):
        return {**res, "stage": "verify", "problems": ["список движка содержит путь вне поставки"]}
    if tree is None:
        with ProjectTree(target) as bound:
            return apply_engine(target, items, gone, ver, from_ver, effects, extra, tree=bound)
    _check_engine_paths(tree, paths)
    bad = check_engine_set(target, items, extra)
    if bad:
        return {**res, "stage": "verify", "problems": bad}
    rels = ([rel for rel, _t in items] + list(gone)
            + [r for r in (ENGINE_MARK, KIT_POINTER, ETX.LOCK_FILE) if not _symlink_path(target, r)])
    legacy_stamp = target / f"{storage.META}/{storage.STAMP}"
    meta = {"from": from_ver, "to": ver, "effects": list(effects),
            "project_stamp": (legacy_stamp.read_text(encoding="utf-8").strip()
                              if legacy_stamp.is_file() else None)}
    prev = ETX.read_pending(target)
    snap = ETX.own_snapshot(target, prev.get("backup")) if prev.get("backup") else None
    try:
        if snap is not None:
            ETX.extend_snapshot(target, snap, rels, tree=tree)
            meta["from"] = ETX.clean(prev.get("from") or from_ver)
        else:
            snap = ETX.snapshot(target, rels, meta, tree=tree)
        res["backup"] = str(snap)
        ETX.mark_pending(target, {"from": meta["from"], "to": ver, "backup": str(snap)}, tree=tree)
    except BoundaryError:
        raise
    except OSError as e:
        # Снимки лежат в `~/.aurora/engine-backups`: домашней папки нет, она только для чтения или диск полон —
        # обновление не начинается (ни один файл движка не тронут), а не падает трассировкой.
        return {**res, "stage": "snapshot", "problems": [f"снимок движка не снят ({e}); обновление не начато"]}
    failed = []
    try:
        for rel, text in items:
            tree.write(rel, text.encode("utf-8"))
        for rel in gone:
            tree.unlink(rel)
    except BoundaryError:
        raise                       # no writes, including rollback, after detachment
    except OSError as e:
        failed.append(f"{ascii(rel)}: {e}")
    if not failed:
        failed = ETX.check_installed(target, {rel: ETX.sha256_text(text) for rel, text in items})
    if failed:
        back = ETX.restore(target, snap, tree=tree)
        res.update(stage="write", problems=failed + [f"откат: {b}" for b in back], restored=not back)
        if not back:
            ETX.clear_pending(target, tree=tree)
        return res
    return {**res, "ok": True}


def seal_engine(target: Path, ver: str, *, tree: ProjectTree) -> None:
    """Конец обновления движка: `engine.lock.json` с хешами нынешних файлов и снятая метка `update.pending`."""
    if (target / ENGINE).is_dir() and not _symlink_path(target, ETX.LOCK_FILE) and not _ignored(ETX.LOCK_FILE, load_ignore(target)):
        ETX.write_lock(target, KIT, ver, [p for p in engine_targets() if (target / p).is_file()], tree=tree)
    ETX.clear_pending(target, tree=tree)


def engine_prepare(target: Path, apply: bool = True) -> dict:
    """Подготовить движок проекта на этой машине: пути под `.aurora/` из манифеста, и только они.

    Идемпотентно: файл, совпавший с китом, не пишется. Расходящийся с китом файл движка
    заменяется — копия должна быть целой, одной версии: недостающий файл рядом со старым
    `aurora_common.py` падал бы там, где из кита работал. Исключения: пути из
    `aurora.update_ignore.txt` проект ведёт сам; движок НОВЕЕ кита (по метке копии) только
    достраивается, не откатывается; через ссылки и за пределы проекта не пишется и не удаляется
    (общий движок обновляет полный `kit:update` с предупреждением). Движок в прежней `.opencode/`
    не переезжает — переезд раскладывает данные проекта и идёт полным обновлением.
    → {ok, reason, before, after, created, refreshed, removed, shared, failed, ahead, ignored}.
    """
    res = {"ok": False, "reason": "", "applied": False, "before": "", "after": "", "created": [],
           "refreshed": [], "removed": [], "shared": [], "failed": [], "ahead": False, "ignored": None}
    try:
        with ProjectTree(target) as tree:
            _check_engine_paths(tree)
            return _engine_prepare(tree, apply, res)
    except OSError as e:
        shared = [".aurora"] if (Path(target) / ".aurora").is_symlink() else []
        if shared:
            after = "missing"
        else:
            try:
                after = engine_state(target)["state"]
            except OSError:
                pass
        return {**res, "ok": False, "reason": "unsafe_path", "shared": shared,
                "after": after, "failed": [str(e)]}


def _engine_prepare(tree: ProjectTree, apply: bool, res: dict) -> dict:
    target = tree.root
    if not tree.check_dir("AuroraKnowledgeDB"):
        return {**res, "reason": "not_project"}
    st = engine_state(target)
    res.update(before=st["state"], after=st["state"])
    if st["state"] == "unknown":
        return {**res, "reason": "no_kit"}
    if st["legacy"]:
        return {**res, "reason": "legacy"}
    # «новее кита» знает только метка копии: штамп проекта едет через git и может быть новее и кита этой машины
    res["ahead"] = bool(mark_version(target)) and version_key(mark_version(target)) > version_key(st["kit"])
    ignore = load_ignore(target)
    todo, seen = [], set()
    for c in plan(target, project_fields(target)):
        # путь бывает в плане дважды (скрипт модуля лежит и в манифесте, и в его описании)
        if c.kind != "write" or not c.path.startswith(ENGINE + "/") or c.path in seen:
            continue
        seen.add(c.path)
        dst = target / c.path
        if _symlink_path(target, c.path):
            res["shared"].append(c.path)
            continue
        tree.check_file(c.path)
        if res["ahead"] and dst.exists():
            continue
        todo.append((c, not dst.exists()))
    gone = [r for r in retired_paths() if r.startswith(ENGINE + "/")
            and not _ignored(r, ignore) and not _symlink_path(target, r) and tree.check_file(r)]
    _check_engine_paths(tree, [p for p in engine_targets() if not _symlink_path(target, p)])
    res["ok"] = True
    res["ignored"] = _git_ignored(target, KIT_POINTER)
    if (target / ENGINE / "scripts").is_symlink():
        # The whole script tree is shared: building the rest of the engine would
        # mix a local copy with someone else's code and write a misleading lock.
        res.update(ok=False, reason="unsafe_path", applied=False)
        return res
    pointer_writable = not _ignored(KIT_POINTER, ignore) and not _symlink_path(target, KIT_POINTER)
    mark_writable = (not _ignored(ENGINE_MARK, ignore)
                     and not _symlink_path(target, ENGINE_MARK))
    if apply and not (todo or gone or pointer_writable or mark_writable):
        # Everything under `.aurora/` is owned by the project: a lock or a mark
        # here would be a write into a path the project asked us not to touch.
        res["applied"] = True
        return res
    if not apply:
        res.update(created=[c.path for c, new in todo if new], refreshed=[c.path for c, new in todo if not new],
                   removed=gone)
        return res
    if tree.has_git:
        migration.assert_ignored(tree, [".aurora/"])
    lock = ETX.update_lock(target, tree=tree)
    try:
        locked = lock.acquire(timeout=0.5)
    except OSError as e:
        return {**res, "ok": False, "failed": [f"замок обновления не открыт: {e}"]}
    if not locked:
        return {**res, "ok": False, "reason": "update_running", "failed": ["обновление этого проекта уже идёт"]}
    try:
        tree.bind_lock(lock)
        held = agent_running(target) if (todo or gone) else ""
        if held:
            return {**res, "ok": False, "reason": "agent_running", "held": held,
                    "failed": [f"в проекте идёт прогон агента ({held}): движок подготовится после него"]}
        if todo or gone:
            done = apply_engine(target, [(c.path, c.new_text) for c, _new in todo], gone, kit_version(),
                                copy_version(target) or "?", tree=tree)
            if done["ok"]:
                for c, new in todo:
                    res["created" if new else "refreshed"].append(c.path)
                res["removed"].extend(gone)
            else:
                res["failed"].extend(done["problems"])
        # указатель на кит и метка — тем же правилом: не через ссылку, не в путь, который ведёт проект сам
        for rel, text in ((KIT_POINTER, str(KIT)), (ENGINE_MARK, kit_version())):
            if res["failed"] or _ignored(rel, ignore):
                continue
            if _symlink_path(target, rel):
                res["shared"].append(rel)
                continue
            if rel == ENGINE_MARK and (res["ahead"] or res["shared"]):
                continue                                  # копия не совпала с китом целиком: версию не объявляем
            try:
                _write_if_changed(tree, rel, text + "\n")
            except BoundaryError:
                raise
            except OSError as e:
                res["failed"].append(f"{rel}: {e}")
        if not res["failed"]:
            if not res["ahead"] and not res["shared"]:
                seal_engine(target, kit_version(), tree=tree)
            else:
                ETX.clear_pending(target, tree=tree)
    finally:
        if locked:
            lock.release()
    res["applied"] = True
    res["ok"] = not res["failed"]
    res["ignored"] = _git_ignored(target, KIT_POINTER)
    res["shared"] = sorted(set(res["shared"]))
    res["after"] = engine_state(target)["state"]
    return res


def engine_report(res: dict, apply: bool) -> list:
    """Что сделала (или сделает) подготовка движка — строки для терминала и для «Консоли» панели."""
    lines = []
    for label, mark, rows in (("Создать", "+", res["created"]), ("Заменить (расходится с китом)", "~", res["refreshed"]),
                              ("Убрать (выведены из движка)", "−", res["removed"])):
        if rows:
            lines.append(f"{label}: {len(rows)}")
            lines += [f"  {mark} {rel}" for rel in rows[:40]]
            if len(rows) > 40:
                lines.append(f"  … ещё {len(rows) - 40}")
    lines += [f"  ⚠️ {rel}: ссылка или путь вне проекта — не тронут (общий движок обновляет полный kit:update)"
              for rel in res["shared"]]
    if res["ahead"]:
        lines.append("  ⚠️ движок проекта новее кита — только достроен, существующие файлы не заменены")
    if not apply:
        done = res["created"] or res["refreshed"] or res["removed"]
        lines.append("\n(dry-run) Ничего не записано. Повторите с --apply." if done
                     else "✅ Движок проекта уже актуален — делать нечего.")
        return lines
    lines += [f"   ⚠️ не вышло: {line}" for line in res["failed"][:40]]
    if len(res["failed"]) > 40:
        lines.append(f"   … ещё {len(res['failed']) - 40}")
    lines.append(f"\n{'✅' if res['ok'] else '⚠️'} Движок проекта подготовлен на этом компьютере: создано "
                 f"{len(res['created'])}, заменено {len(res['refreshed'])}, убрано {len(res['removed'])} "
                 f"файлов в .aurora/. Файлы проекта и git не тронуты. Версия движка → {kit_version()}")
    if res["ignored"] is False:
        lines.append("   ⚠️ .aurora/ не закрыта правилом .gitignore — git увидит её как новую папку; "
                     "правило добавит «Версия» → «Применить»")
    return lines


def run_engine_only(target: Path, apply: bool) -> int:
    """`--engine-only`: достроить `.aurora/` и сказать, что сделано. Файлов проекта и git не касается."""
    if not (target / "AuroraKnowledgeDB").is_dir():
        print(f"⚠️  {target} не похоже на проект Aurora (нет AuroraKnowledgeDB/).", file=sys.stderr)
        return 1
    print(f"Aurora update (только движок) — {target}")
    res = engine_prepare(target, apply)
    if res["reason"] == "legacy":
        print("⚠️  Движок проекта ещё в прежней папке .opencode/: его переезд в .aurora/ делает полное "
              "обновление — раздел «Версия» → «Предпросмотр обновления» → «Применить».", file=sys.stderr)
        return 1
    if not res["ok"] and not res["applied"]:
        print(f"⚠️  Движок не подготовлен: {res['reason']}.", file=sys.stderr)
        for line in res["failed"]:
            print(f"   - {line}", file=sys.stderr)
        return 1
    print("\n".join(engine_report(res, apply)))
    return 0 if res["ok"] else 1


def run_rollback(target: Path, apply: bool) -> int:
    """`--rollback`: вернуть файлы движка проекта к состоянию до последнего обновления (из снимка, BL-LCY-07).

    Откатывается только `.aurora/` (копия движка вне git): файлы самого проекта, которые обновление тоже правило
    (`AGENTS.md`, шаблоны, `.gitignore`, конфиг), живут в git — их возвращает git, а здесь они только названы.
    Без `--apply` — просмотр: что вернётся и что уберётся."""
    try:
        with ProjectTree(target) as tree:
            return _run_rollback(tree, apply)
    except OSError as e:
        print(f"⛔ Откат остановлен: {e}", file=sys.stderr)
        return 5


def _run_rollback(tree: ProjectTree, apply: bool) -> int:
    target = tree.root
    if not tree.check_dir("AuroraKnowledgeDB"):
        print(f"⚠️  {target} не похоже на проект Aurora (нет AuroraKnowledgeDB/).", file=sys.stderr)
        return 1
    print(f"Aurora update --rollback — {target}")
    shots = ETX.list_snapshots(target)
    if not shots:
        print("⚠️  Снимков движка этого проекта нет: обновление, которое можно откатить, ещё не делалось "
              f"(снимки лежат в {ETX.backups_root()}).", file=sys.stderr)
        return 1
    snap, man = shots[0]
    files = {rel: rec for rel, rec in (man.get("files") or {}).items()
             if isinstance(rec, dict) and not storage.protected_engine_path(rel)}
    restore_n = sum(1 for rec in files.values() if rec.get("existed"))
    print(f"  снимок {snap.name}: версия до обновления {ETX.clean(man.get('from'))}, после — {ETX.clean(man.get('to'))}")
    print(f"  вернётся файлов движка: {restore_n}; уберётся созданных обновлением: {len(files) - restore_n}")
    effects = [ETX.clean(e, 200) for e in (man.get("effects") if isinstance(man.get("effects"), list) else [])]
    if effects:
        print(f"  Файлы проекта, которые обновление тоже правило ({len(effects)}), в git — откат через git, не отсюда:")
        print("".join(f"     {e}\n" for e in effects[:10]).rstrip("\n"))
        if len(effects) > 10:
            print(f"     … ещё {len(effects) - 10}")
    _check_engine_paths(tree)
    for rel in files:
        if ETX._engine_rel(rel):
            tree.check_file(rel)
    if storage.active(target):
        print("⚠️ Новый локальный штамп и данные останутся на месте. Старый движок может не читать эти пути.")
    if not apply:
        print("\n(dry-run) Ничего не возвращено. Повторите с --apply.")
        return 0
    busy = agent_running(target)
    if busy:
        print(f"\n⛔ В проекте идёт прогон агента: {busy}. Откат движка — после него.", file=sys.stderr)
        return 3
    if tree.has_git:
        migration.assert_ignored(tree, [".aurora/"])
    lock = ETX.update_lock(target, tree=tree)
    try:
        taken = lock.acquire(timeout=0.5)
    except OSError as e:
        print(f"\n⛔ Замок обновления проекта не открыт: {e}", file=sys.stderr)
        return 5
    if not taken:
        print("\n⛔ Обновление этого проекта уже идёт. Откат — после него.", file=sys.stderr)
        return 3
    try:
        tree.bind_lock(lock)
        failed = ETX.restore(target, snap, tree=tree)
        if not failed:
            if not storage.active(target) and ETX.version_text(man.get("project_stamp")):
                try:
                    _write_if_changed(tree, f"{storage.META}/{storage.STAMP}",
                                      man["project_stamp"].strip() + "\n")
                except OSError as e:
                    failed.append(f"{storage.META}/{storage.STAMP}: {e}")
        if not failed:
            ETX.clear_pending(target, tree=tree)
    finally:
        lock.release()
    for line in failed:
        print(f"   ⚠️ не вернулось: {line}", file=sys.stderr)
    if failed:
        return 1
    print(f"\n✅ Движок проекта возвращён к версии {ETX.clean(man.get('from'))}. Проверьте: в панели `kit:doctor`.")
    return 0


# ---------- main ----------

def refresh_hooks(target: Path, *, tree=None) -> str:
    """Переставить git-хук, если он наш. → режим, которым переставлен (пусто — не трогали).

    Хук — это установленная КОПИЯ в `.git/hooks/`, а не файл движка. Обновление движка
    везло новый `aurora_hooks.py` и оставляло в проекте хук, поставленный при заведении.
    На живом проекте так и вышло: храповик, переделанный в ките месяцы назад (абсолютный
    счёт → плотность, отказ → предупреждение), туда не доехал ни разу, и человек воевал
    с поведением, которого в ките уже нет.

    Чужой хук не трогаем: его ставил не движок, и перезаписать его молча — потерять
    чужую работу. Режим сохраняем прежний: его выбирал человек.
    """
    hook = target / ".git" / "hooks" / "pre-commit"
    if not hook.is_file():
        return ""
    try:
        text = hook.read_text(encoding="utf-8", errors="ignore")
    except OSError:
        return ""
    if "линтер базы знаний Авроры" not in text:
        return ""            # чужой хук — не наше дело
    m = re.search(r"режим:\s*([a-z]+)", text)
    mode = m.group(1) if m else "ratchet"
    if tree is not None:
        from aurora_hooks import HOOK, MARKER
        if mode not in ("warn", "block", "ratchet"):
            return ""
        rel = ".git/hooks/pre-commit"
        data = HOOK.format(marker=MARKER, mode=mode).encode("utf-8")
        info = tree.check_file(rel)
        # Bytes alone are not the hook: a lost execute bit makes Git skip it silently.
        if info is None or tree.read(rel) != data or not info.st_mode & 0o111:
            tree.write(rel, data, mode=0o755)
        return mode
    cp = subprocess.run([python_executable(), str(KIT / "scripts/aurora_hooks.py"),
                         "--install", "--mode", mode, "--force"],
                        cwd=str(target), capture_output=True, text=True, encoding="utf-8", errors="replace")
    return mode if cp.returncode == 0 else ""


def tracked_but_ignored(target: Path) -> list:
    """Файлы в git, которые закрывают правила .gitignore ОТ КИТА. Нет git — пусто.

    Только правила кита: свои правила человек пишет сам и знает, что под ними лежит.
    Подсказка «снять с учёта» для его рабочих папок (у одного проекта — сотня файлов
    `Workspaces/…`) звала бы убрать из истории его же работу.
    """
    lp = _lp()
    if lp is not None:
        # Решение принимает git, шаблоны — единый реестр (`local_paths.tracked_local`).
        return lp.tracked_local(target)
    try:
        p = subprocess.run(["git", "-C", str(target), "-c", "core.quotepath=off", "ls-files", "-ci",
                            "--exclude-standard"],
                           capture_output=True, text=True, encoding="utf-8", errors="replace",
                           timeout=30, env=_git_env())
        paths = [l for l in p.stdout.splitlines() if l.strip()] if p.returncode == 0 else []
        if not paths:
            return []
        # Байтами: текстовый режим на Windows превращает `\n` в `\r\n`, и git получал
        # каждый путь с хвостом `\r`.
        v = subprocess.run(["git", "-C", str(target), "-c", "core.quotepath=off", "check-ignore",
                            "-v", "--no-index", "--stdin"],
                           input=("\n".join(paths) + "\n").encode("utf-8"),
                           capture_output=True, timeout=30, env=_git_env())
        v_out = v.stdout.decode("utf-8", "replace")
    except (OSError, subprocess.SubprocessError):
        return []
    sys.path.insert(0, str(KIT / "scripts"))
    try:
        from install_aurora import GITIGNORE_BLOCK
    except Exception:
        return []
    kit_rules = {l.strip() for l in GITIGNORE_BLOCK.splitlines()
                 if l.strip() and not l.strip().startswith("#")}
    out = []
    for line in v_out.splitlines():
        where, _, path = line.partition("\t")
        parts = where.rsplit(":", 2)
        if len(parts) != 3:
            continue
        source, _line, pattern = parts
        # Источник правила — `.gitignore` самого проекта: чужое `Code/*` во вложенном
        # файле закрывает чужие данные и не даёт права советовать снятие с учёта.
        src = Path(source)
        if not src.is_absolute():
            src = Path(target) / src
        try:
            if src.resolve() != (Path(target) / ".gitignore").resolve():
                continue
        except OSError:
            continue
        if pattern.strip() in kit_rules and path.strip():
            out.append(path.strip())
    return out


def refresh_gitignore(target: Path) -> list:
    """Дописать в .gitignore правила кита, появившиеся после заведения проекта.

    Тот же класс, что и с хуком: правило живёт в ките, а в проекте лежит копия, снятая
    при установке. Обновление движка возило новый установщик и не трогало файл — и
    `.aurora/state/` остался вне игнора на проектах, заведённых до этого правила.
    Замок агента попал под контроль версий и после каждого прогона оставлял дерево
    грязным; чекпойнт агента делает `git add -A` и утащил бы его в историю как работу.
    """
    sys.path.insert(0, str(KIT / "scripts"))
    try:
        from install_aurora import merge_gitignore
    except Exception:
        return []
    try:
        return merge_gitignore(target / ".gitignore")
    except (OSError, UnicodeDecodeError):
        return []


RUNLOG_REL = "AuroraKnowledgeDB/meta/run_log.md"
NET_RUNS_REL = "AuroraKnowledgeDB/meta/net-runs.d"
RECENT_FILES_REL = "AuroraKnowledgeDB/meta/recent-files.json"
# Встроенная копия реестра — только на случай, когда `local_paths.py` рядом нет
# (оборванное обновление, откат). Рабочий источник — `local_paths.RULES`.
_LOCAL_STATE_DIRS_LITERAL = (NET_RUNS_REL, "AuroraKnowledgeDB/meta/graphify")
UNTRACK_NET_RUNS_WARNING = (
    "   ⚠️ Снятие снимков сети с учёта уйдёт следующим коммитом: старые клоны после pull\n"
    "      потеряют отслеживаемые файлы net-runs.d. Они остаются в истории: git show <old-sha>:<путь>.\n"
    "      Перед коммитом сохраните копию AuroraKnowledgeDB/meta/net-runs.d."
)
_LOCAL_STATE_RELS_LITERAL = (
    RUNLOG_REL,
    RECENT_FILES_REL,
    NET_RUNS_REL,
    "AuroraKnowledgeDB/meta/retrieval-last.json",
    "AuroraKnowledgeDB/meta/graph.json",
    "AuroraKnowledgeDB/.obsidian/workspace.json",
    "AuroraKnowledgeDB/.obsidian/workspace-mobile.json",
    "AuroraKnowledgeDB/.obsidian/app.json",
    "AuroraKnowledgeDB/.obsidian/appearance.json",
    "AuroraKnowledgeDB/.obsidian/graph.json",
    "AuroraKnowledgeDB/.obsidian/hotkeys.json",
    "AuroraKnowledgeDB/.obsidian/bookmarks.json",
    "AuroraKnowledgeDB/.obsidian/starred.json",
    "AuroraKnowledgeDB/.obsidian/plugins/recent-files-obsidian/data.json",
    "AuroraKnowledgeDB/meta/aurora_version.txt",
    "start-aurora.bat",
    "start-aurora.command",
    "AuroraKnowledgeDB/meta/embeddings.bin",
    "AuroraKnowledgeDB/meta/embeddings.json",
    "AuroraKnowledgeDB/meta/graphify",
)


def __getattr__(name: str):
    """PEP 562: `LOCAL_STATE_RELS`/`LOCAL_STATE_DIRS` — из реестра; литерал запасной.

    Имена и порядок те же, что были объявлены здесь: part_184 создаёт каждый путь
    буквально и сверяет снятие с индексом. Новые производные пути (семантический
    индекс, граф, клоны `Code/*`) приходят из реестра и снимаются тем же шагом.
    """
    if name == "LOCAL_STATE_RELS":
        lp = _lp()
        return tuple(lp.LOCAL_STATE_RELS) if lp is not None else _LOCAL_STATE_RELS_LITERAL
    if name == "LOCAL_STATE_DIRS":
        lp = _lp()
        return tuple(lp.LOCAL_STATE_DIRS) if lp is not None else _LOCAL_STATE_DIRS_LITERAL
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


def untrack_runlog(target: Path, rel: str = RUNLOG_REL) -> bool:
    """Снять один путь политики, только если реестр может сохранить stage человека."""
    lp = _lp()
    return bool(lp and lp.enforce_index(target, within=rel)["removed"])


def clean_local_state(target: Path, *, untrack: bool = True) -> dict:
    """Проверить локальные пути и, если разрешено, снять их с индекса.

    `untrack=False` нужен первому переходу v9: прежние файлы остаются входными
    данными миграции и не должны исчезать из индекса до штампа. Во всех
    остальных случаях `untrack_local` возвращает `[]` и когда снимать нечего, и
    когда индекс не читается. Обновлению нужно различать эти состояния: иначе
    «локальных файлов снято: 0» звучит как успех, а doctor остаётся красным.
    Причина отказа — текст реестра, если он есть.
    """
    state = _git_repo_state(target)
    if state["state"] == "none":
        # Без git индекса нет: снимать нечего, и это не отказ проверки.
        return {"removed": [], "remaining": [], "checked": True, "detail": ""}
    if state["state"] != "repo":
        # «git не ответил» — это не «нечего снимать»: успех по непроверенному индексу
        # объявлять нельзя, иначе обновление скажет «готово» при неубранном журнале.
        return {"removed": [], "remaining": [], "checked": False,
                "detail": state["detail"] or "состояние git не определено"}
    if not untrack:
        # A storage migration keeps its tracked legacy sources: they are inputs,
        # not artifacts to hide. Only the git state itself is checked here.
        return {"removed": [], "remaining": [], "checked": True, "detail": ""}
    lp = _lp()
    if lp is not None:
        return lp.enforce_index(target)
    # Литералы позволяют показать известные пути, но без реестра нет защиты от
    # потери единственной staged-версии. В этом режиме индекс только читаем.
    remaining: list = []
    detail = ""
    try:
        p = subprocess.run(["git", "-C", str(target), "-c", "core.quotepath=off",
                            "ls-files", "-z", "--", *_LOCAL_STATE_RELS_LITERAL],
                           capture_output=True, timeout=30, env=_git_env())
        if p.returncode != 0:
            detail = "индекс git не читается"
        else:
            listed = [x for x in p.stdout.decode("utf-8", "surrogateescape").split("\0") if x]
            remaining = [rel for rel in _LOCAL_STATE_RELS_LITERAL
                         if any(x == rel or x.startswith(rel + "/") for x in listed)]
    except (OSError, subprocess.SubprocessError):
        detail = "индекс git не читается"
    if remaining:
        detail = "реестр локальных путей (local_paths.py) недоступен; stage сохранён"
    return {"removed": [], "remaining": remaining, "checked": not detail, "detail": detail}


def _git_repo_state(target: Path) -> dict:
    """Состояние git проекта: `repo`, `none` или `unknown`. → `{state, detail}`.

    «Нет репозитория» и «git не ответил» — разные вещи: в первом случае индекса нет и
    снимать нечего, во втором проверка не выполнена, и успех по ней объявлять нельзя.
    Раньше оба состояния превращались в `checked=True` без проверки индекса.
    """
    try:
        p = subprocess.run(["git", "-C", str(target), "rev-parse", "--is-inside-work-tree"],
                           capture_output=True, timeout=30, env=_git_env())
    except (OSError, subprocess.SubprocessError) as e:
        return {"state": "unknown",
                "detail": f"git не отработал: {type(e).__name__}: {e}"[:300]}
    err = p.stderr.decode("utf-8", "replace").strip()
    if p.returncode == 0 and p.stdout.strip() == b"true":
        return {"state": "repo", "detail": ""}
    if p.returncode == 0 or "not a git repository" in err or "не найден git репозиторий" in err:
        # bare-репозиторий (work tree нет) или каталог вне git: индекса проекта нет.
        return {"state": "none", "detail": err}
    return {"state": "unknown", "detail": err[:300] or f"rc={p.returncode}"}


def _clean_ok(report: dict) -> bool:
    """Очистка индекса действительно проверена и чиста. → можно ли считать обновление успешным."""
    return bool(report.get("checked", True)) and not report.get("remaining")


def untrack_local_state(target: Path) -> list[str]:
    """Снять с index только объявленные китом локальные файлы, сохранив их на диске."""
    # Явные пути в порядке LOCAL_STATE_RELS, затем каталоги-клоны `Code/*`.
    return list(clean_local_state(target)["removed"])


def _print_clean_report(report: dict) -> None:
    """Сказать об очистке правду: успех — только когда индекс проверен и чист."""
    removed = report.get("removed") or []
    if report.get("checked", True) and not report.get("remaining"):
        if removed:
            print(f"   Локальные файлы сняты с учёта git ({len(removed)}; на диске сохранены)")
            warning = untrack_warning(removed)
            if warning:
                print(warning)
        return
    if not report.get("checked", True):
        print(f"   ⚠️ локальные пути не проверены: {report.get('detail') or 'причина неизвестна'}; "
              "doctor останется красным — повторите обновление")
    else:
        left = report.get("remaining") or []
        shown = ", ".join(left[:3]) + (f" и ещё {len(left) - 3}" if len(left) > 3 else "")
        print(f"   ⚠️ локальные пути остались в индексе: {shown}; снимите их вручную "
              "(git rm -r --cached -f) — doctor останется красным")
    if removed:
        print(f"   Частично снято с учёта git: {len(removed)} (на диске сохранены)")


def untrack_warning(rels) -> str:
    """Что сказать в отчёте после снятия снимков сети с индекса. Пусто для прочих файлов."""
    return UNTRACK_NET_RUNS_WARNING if NET_RUNS_REL in (rels or ()) else ""


def _kb_backfill_path(tree: ProjectTree) -> str:
    import kb_updated as KU

    if not tree.check_dir(".aurora/runs") or KU.read(tree.root):
        return ""
    rel = Path(KU.shard_path(tree.root)).relative_to(tree.root).as_posix()
    tree.check_file(rel)
    return rel


def backfill_kb_updated(target: Path, *, tree=None, rel="") -> str:
    """Дата обновления базы для проекта, где её ещё нет: из истории прогонов этой машины
    (`.aurora/runs`). → дата полного обновления или пусто."""
    sys.path.insert(0, str(KIT / "scripts"))
    try:
        import kb_updated as KU
        if tree is None:
            rec = KU.backfill(target, str(target / ".aurora/runs"))
        elif rel:
            def write_record(_target, record):
                tree.write(rel, (json.dumps(record, ensure_ascii=False, indent=1) + "\n").encode("utf-8"))
            rec = KU.backfill(target, str(target / ".aurora/runs"), writer=write_record)
        else:
            return ""
    except BoundaryError:
        raise
    except Exception:  # noqa: BLE001 — дата не повод ронять обновление движка
        return ""
    return (rec or {}).get("updated", "")


def refresh_gitattributes(target: Path) -> list:
    """Дописать в .gitattributes правила кита — сейчас одно: пусковой .bat без перевода строк.

    Обновление кладёт start-aurora.bat с CRLF, а git с core.autocrlf=input сохранял его в
    истории проекта с LF: на Mac этого не видно, а на Windows клон проекта получал
    пусковой файл, в котором cmd.exe не находит меток goto. У самого кита правило есть
    давно; проекты его не получали.
    """
    sys.path.insert(0, str(KIT / "scripts"))
    try:
        from install_aurora import merge_gitignore, GITATTRIBUTES_BLOCK
    except Exception:
        return []
    try:
        return merge_gitignore(target / ".gitattributes", GITATTRIBUTES_BLOCK)
    except (OSError, UnicodeDecodeError):
        return []


def refresh_all_gitattributes(target: Path) -> list:
    """Дописать в .gitattributes оба правила кита одной атомарной записью."""
    sys.path.insert(0, str(KIT / "scripts"))
    try:
        from install_aurora import merge_gitignore, GITATTRIBUTES_BLOCK, GITATTRIBUTES_MERGE_BLOCK
    except Exception:
        return []
    try:
        return merge_gitignore(target / ".gitattributes",
                               GITATTRIBUTES_BLOCK + GITATTRIBUTES_MERGE_BLOCK)
    except (OSError, UnicodeDecodeError):
        return []


def refresh_merge_driver(target: Path) -> bool:
    """Настроить git merge driver для manifest.json; без git — тихо пропустить."""
    sys.path.insert(0, str(KIT / "scripts"))
    try:
        from install_aurora import configure_merge_driver
    except Exception:
        return False
    try:
        return configure_merge_driver(target)
    except Exception:
        return False


def config_defaults(target: Path, ignore: list) -> tuple:
    """(новый текст, что записать) — значения доверия по умолчанию для конфига проекта.

    Настройка доверия по умолчанию — обычная настройка проекта, и видно её должно быть в
    `aurora.config.yaml`, а не угадывать по поведению движка. Пишется только туда, где
    список пуст или ключа нет; заданное проектом не трогается.
    """
    from fnmatch import fnmatch
    cfg = target / "aurora.config.yaml"
    if not cfg.is_file() or any(fnmatch("aurora.config.yaml", p) for p in ignore):
        return "", []
    sys.path.insert(0, str(KIT / "scripts"))
    try:
        from aurora_setup import fill_trust_defaults
    except Exception:                                    # noqa: BLE001
        return "", []
    try:
        text = cfg.read_text(encoding="utf-8")
    except UnicodeDecodeError:
        return "", []        # не UTF-8: не угадываем, что в нём, и обратно не пишем
    new, done = fill_trust_defaults(text)
    return (new, done) if new != text else ("", [])


CATALOG_REL = "AuroraKnowledgeDB/meta/card_types.md"      # каталог типов карточек: генерируется (card_types.write_catalog)


def catalog_ignored(ignore: list) -> bool:
    from fnmatch import fnmatch
    return any(fnmatch(CATALOG_REL, p) for p in ignore)


def catalog_pending(target: Path, ignore: list, seeds: list) -> bool:
    """Нужно ли пересобрать каталог типов карточек: файла нет, он отстал от шаблонов или от блока `cards:` конфига,
    либо обновление доставит шаблон, которого реестр проекта ещё не видит (новый тип или версия новее). Каталог — не
    чужой файл, а сборка движка: пересобирает его обновление (вместе с `kb:cards --write --apply`), если проект не
    оставил его себе в `aurora.update_ignore.txt`. Шаблон, который реестр и так видит (запасной путь — шаблоны кита),
    каталога не меняет."""
    if catalog_ignored(ignore):
        return False
    sys.path.insert(0, str(KIT / "scripts"))
    try:
        import card_types as CT
        reg = CT.safe_registry(str(target), kit_root=str(KIT))
        if CT.catalog_state(str(target), reg, kit_root=str(KIT)) in ("missing", "stale"):
            return True
        for c in seeds:
            m = CT.TEMPLATE_NAME_RE.match(Path(c.path).name)
            if not (m and c.path.startswith(("TemplatesCommon/", "Templates/"))):
                continue
            seen = reg.types.get(m.group("type"))
            if seen is None or CT.version_key(m.group("version")) > CT.version_key(seen.version):
                return (target / "AuroraKnowledgeDB").is_dir()
        return False
    except Exception:  # noqa: BLE001 — каталог не повод ронять обновление движка
        return False


def rebuild_catalog(target: Path, ignore: list, *, tree=None) -> bool:
    """Собрать каталог типов карточек после того, как шаблоны и конфиг на месте. → записан ли."""
    if catalog_ignored(ignore):
        return False
    sys.path.insert(0, str(KIT / "scripts"))
    try:
        import card_types as CT
        if tree is None:
            return CT.write_catalog(str(target), kit_root=str(KIT))
        reg = CT.safe_registry(str(target), kit_root=str(KIT))
        if CT.write_catalog(str(target), reg, kit_root=str(KIT), dry_run=True):
            tree.write(CATALOG_REL, CT.render_catalog(reg).encode("utf-8"))
            return True
        return False
    except BoundaryError:
        raise
    except Exception as e:  # noqa: BLE001 — каталог не повод ронять обновление движка
        print(f"   ⚠️ каталог типов карточек не собран: {type(e).__name__}: {e}", file=sys.stderr)
        return False


def _check_schema(tree: ProjectTree) -> list[str]:
    dirs = []
    for rel in project_dirs(tree.root):
        delivery_path(rel)
        if not tree.check_dir(rel):
            tree.check_file(f"{rel}/.gitkeep")
            dirs.append(rel)
    for rel in FG.load(KIT):
        delivery_path(rel)
        tree.check_file(f"{rel}/{FG.GUIDE}")
    return dirs


def _apply_schema(tree: ProjectTree, dirs: list[str]) -> None:
    for rel in dirs:
        try:
            tree.write(f"{rel}/.gitkeep", b"", exclusive=True)
        except FileExistsError:
            pass
    for rel, text, _kind in FG.plan(tree.root, KIT):
        _write_if_changed(tree, rel, text)


def _structure_update(tree: ProjectTree, dirs: list[str], guides: list, apply: bool) -> int:
    # The historical schema stamp can still be refreshed while old paths are
    # in use. Neither create a new stamp nor touch the activation marker here.
    legacy = f"{storage.META}/{storage.STAMP}"
    marker = storage.local_rel(storage.STAMP)
    ver = kit_version()
    data = (ver + "\n").encode("utf-8")
    active = marker if tree.check_file(marker) is not None else legacy
    previous = tree.read(active, limit=128) if tree.check_file(active) is not None else None
    refresh = (previous is not None and storage.VERSION.fullmatch(ver) is not None and previous.strip() != data.strip())
    if not (dirs or guides or refresh):
        print("✅ Структура актуальна. Движок и штамп не тронуты.")
    elif not apply:
        print("(dry-run) Ничего не создано. Повторите с --apply.")
    elif not refresh:
        _apply_schema(tree, dirs)
        print("Движок не тронут. Штамп не изменён.")
    else:
        return _refresh_structure_stamp(tree, dirs, marker, legacy, previous, data)
    return 0


def _refresh_structure_stamp(tree: ProjectTree, dirs: list[str], marker: str, legacy: str,
                             previous: bytes, data: bytes) -> int:
    ETX.check_update_lock(tree)
    active = marker if tree.check_file(marker) is not None else legacy
    if tree.has_git:
        git = migration.GitFiles.read(tree, active)
        migration.check_destinations(tree, [ETX.UPDATE_LOCK], git)
        git.source(tree, active)
    lock = ETX.update_lock(tree.root, tree=tree)
    if not lock.acquire(timeout=0.5):
        print("⛔ Обновление этого проекта уже идёт.", file=sys.stderr)
        return 3
    try:
        tree.bind_lock(lock)
        legacy_layout = tree.check_file(marker) is None
        active = legacy if legacy_layout else marker
        if legacy_layout and (tree.check_file(legacy) is None or tree.read(legacy, limit=128) != previous):
            raise BoundaryError(legacy, "прежний штамп изменился при ожидании замка")
        if tree.has_git:
            migration.GitFiles.read(tree, active).source(tree, active)
        _apply_schema(tree, dirs)
        tree.write(active, data)
        print(f"Штамп версии → {data.decode('utf-8').strip()}. Движок не тронут.")
        return 0
    finally:
        lock.release()


def _report_changes(changes: list, retired: list, entries: list) -> None:
    for line in SKIPPED_CONNECTORS:
        print(f"⚠️  Модуль источников пропущен: {line}")
    labels = {
        "write": "Инженерные файлы к перезаписи",
        "seed-write": "Общие шаблоны к замене (свои правки храните в Templates/)",
        "seed-new": "Шаблоны/промпты (сравните варианты .new со своими)",
        "drop": "Устаревшие .new к удалению",
    }
    for kind, label in labels.items():
        rows = [c for c in changes if c.kind == kind]
        if rows:
            print(f"{label}: {len(rows)}")
            for c in rows:
                print(f"  {ascii(c.path)} [{c.note}]")
            if kind == "seed-write" and any(c.note == "общий шаблон кита заменён" for c in rows):
                print("   ⚠️ Свои правки в них потеряются: файл заменяется версией кита.")
    if retired:
        print("Выведены из движка: " + ", ".join(map(ascii, retired)))
    if entries:
        print(f"Прежние локальные пути: {len(entries)}. При переходе старые файлы останутся на месте.")


def _storage_preflight(tree: ProjectTree, activated: bool) -> tuple[list[migration.Copy], migration.GitFiles | None]:
    stamp = migration.STAMP
    if activated:
        if tree.has_git:
            migration.check_destinations(tree, [stamp])
        return [], None  # an ordinary repeat neither reads old pairs nor writes the baseline
    git = migration.GitFiles.read(tree, stamp) if tree.has_git else None
    entries = migration.legacy_inventory(tree, git)
    # Ownership holds in every branch: a file already at a known destination
    # without an exact legacy source is not ours to activate over, with or
    # without Git.
    migration.check_paths(tree, entries, verify_ownership=True)
    if git is not None:
        for rel in (storage_status.BASELINE, storage_status.ATTEMPT):
            tree.check_file(rel)
    elif entries:
        raise BoundaryError(entries[0].source, "для допуска переноса нужен точный Git-worktree")
    return entries, git


def _apply_project_files(tree: ProjectTree, changes: list, retired: list, rewrites: list) -> None:
    # Drop stale .new first, then place the newly planned variants.
    for c in changes:
        if c.kind == "drop":
            tree.unlink(c.path)
    planned = {c.path for c in changes}
    for rel, text in rewrites:
        if rel not in planned and rel not in retired:
            _write_if_changed(tree, rel, text)
    for c in changes:
        if c.kind == "drop":
            continue
        text = c.new_text
        if c.path.endswith(".bat"):
            text = text.replace("\r\n", "\n").replace("\n", "\r\n")
        tree.write(c.path, text.encode("utf-8"), mode=0o755 if c.path.endswith((".command", ".sh")) else None)
    for rel in retired:
        tree.unlink(rel)


def _fixed_paths() -> set[str]:
    fixed = set(storage.LAUNCHERS)
    lp = _lp()
    if lp is not None:
        fixed.update(rel for rel in lp.LOCAL_STATE_RELS if rel.startswith("AuroraKnowledgeDB/.obsidian/"))
    return fixed


def _tracked_fixed_paths(git: migration.GitFiles) -> list[str]:
    fixed = _fixed_paths()
    return [rel for rel in sorted(set(git.head) | set(git.stage)) if rel in fixed
            or rel.startswith("Code/") and rel not in ("Code/README.md", "Code/.gitkeep")]


def _warn_tracked(tracked: list[str]) -> None:
    if tracked:
        print("⚠️ Уже отслеживаемые локальные пути останутся в Git; изоляция не завершена. Индекс не менялся:",
              file=sys.stderr, flush=True)
        for rel in tracked:
            print(f"   {rel!a}", file=sys.stderr, flush=True)


def _deferred(exc: OSError) -> None:
    print(f"\n⛔ Перенос отложен. Действуют прежние пути. {exc}", file=sys.stderr)


def _record_refusal(tree: ProjectTree, exc: OSError) -> bool | None:
    """A refusal must not write a now-unsafe status path or mask the original cause."""
    active = None
    try:
        active = storage_status.has_stamp(tree)
        migration.check_destinations(tree, [storage_status.ATTEMPT])
        storage_status.save_refusal(tree, active, exc)
    except OSError:
        pass
    return active


def _checked_project_version(tree: ProjectTree, active: bool) -> str:
    rel = migration.STAMP if active else f"{storage.META}/{storage.STAMP}"
    try:
        value = tree.read(rel, limit=128).decode("ascii").strip()
    except FileNotFoundError:
        return "(нет штампа, до 1.0.0)"
    except UnicodeError:
        value = ""
    if not storage.VERSION.fullmatch(value):
        raise BoundaryError(rel, "недействительный штамп версии")
    return value


def run(target: Path, apply: bool, structure_only: bool = False, allow_downgrade: bool = False):
    """The updater lock serializes installs of the engine, not legacy data writers."""
    try:
        with ProjectTree(target) as tree:
            return _run(tree, apply, structure_only, allow_downgrade)
    except OSError as e:
        print(f"\n⛔ Обновление остановлено: {e}", file=sys.stderr)
        return 5


def _run(tree: ProjectTree, apply: bool, structure_only: bool, allow_downgrade: bool):
    target = tree.root
    if not tree.check_dir("AuroraKnowledgeDB"):
        print(f"⚠️  {target} не похоже на проект Aurora (нет AuroraKnowledgeDB/).", file=sys.stderr)
        return 1
    print(f"Aurora update{' (только структура)' if structure_only else ''} — {target}")
    dirs = _check_schema(tree)
    if dirs:
        print("Недостающие папки схемы: " + ", ".join(map(ascii, dirs)))
    guides = FG.plan(target, KIT)
    print_guides(guides)
    for rel in outside_mirror_dirs(target):
        print(f"⚠️  Путь зеркала вне проекта — папка не создана: {rel}")
    if structure_only:
        return _structure_update(tree, dirs, guides, apply)
    _check_engine_paths(tree, engine_targets())
    tree.check_file("aurora.config.yaml")
    active = storage_status.has_stamp(tree)
    kv, pv = kit_version(), _checked_project_version(tree, active)
    print(f"  Версия проекта {pv} → kit {kv}")
    st = engine_status(target, kv, kit_engine_api(KIT))
    if st["status"] == "ahead" or st["stamp_ahead"]:
        why = st["reason"] if st["status"] == "ahead" else st["stamp_reason"]
        if apply and not allow_downgrade:
            print(f"⛔ {why}. Для осознанного понижения нужен --allow-downgrade.", file=sys.stderr)
            return 4
        if apply:
            print(f"Понижение разрешено: {why}.")
        else:
            print(f"⚠️  {why}. --apply откажет без `--allow-downgrade`.")
    return _full_update(tree, dirs, pv, kv, apply, activated=active)


def _full_update(tree: ProjectTree, dirs: list[str], pv: str, kv: str, apply: bool, *, activated: bool) -> int:
    from install_aurora import install_ignore

    target = tree.root
    for rel in (".gitignore", ".gitattributes", CATALOG_REL, *storage.LAUNCHERS):
        tree.check_file(rel)
    if activated and tree.has_git and tree.git("check-ignore", "--no-index", "-q", "--", ".aurora/").returncode != 0:
        # An active project with a stale .gitignore: close local state before the
        # destination check, otherwise the existing stamp path looks unprotected.
        install_ignore(tree)
    try:
        entries, _ = _storage_preflight(tree, activated)
    except migration.AdmissionError:
        # A destination with no attested source is a safety refusal, not a
        # missing Git worktree: do not update the engine around it.
        raise
    except BoundaryError as e:
        if activated:
            raise
        # No exact Git worktree: the move cannot be admitted, but the engine
        # update itself is safe on the old layout. Keep the old paths and say so.
        _deferred(e)
        entries = []
        deferred = True
    else:
        deferred = False
    rp = relayout_plan(target)
    moving = bool(rp["moves"] or rp["drop"] or rp["clash"])
    if moving:
        print_relayout(rp)
    hook = tree.check_git_config() and tree.check_file(".git/hooks/pre-commit")
    kb_shard = _kb_backfill_path(tree)
    ignored = load_ignore(target)
    changes = [c for c in plan(target, project_fields(target))
               if c.path not in storage.LAUNCHERS or not tree.check_file(c.path)]
    retired = [r for r in retired_paths() if tree.check_file(r) and not _ignored(r, ignored)]
    old_engine = tree.check_file(f"{LEGACY}/scripts/aurora_update.py") is not None
    if old_engine:
        print(f"⚠️  Скрипты, навыки и ссылки прежнего движка в {LEGACY}/ оставлены без изменений.")
    rewrites = [] if old_engine else relayout_rewrites(target)
    for rel in {*(c.path for c in changes), *(r for r, _ in rewrites)}:
        tree.check_file(rel)
    _report_changes(changes, retired, entries)
    catalog_todo = catalog_pending(target, ignored, [])
    if catalog_todo:
        print(f"\nКарточки базы — каталог типов будет пересобран: {CATALOG_REL}")
    if not (changes or retired or rewrites or dirs or moving or catalog_todo):
        print("✅ Движок и структура уже актуальны — изменений нет.")
        if not apply:
            return 0
    engine = [(c.path, c.new_text) for c in changes if c.path.startswith(ENGINE + "/") and c.kind == "write"]
    gone = [r for r in retired if r.startswith(ENGINE + "/")]
    bad = check_engine_set(target, engine) if (engine or gone) else []
    if not apply:
        if bad:
            print("\n⚠️  Новый набор файлов движка не пройдёт проверку до записи — `--apply` откажет (код 5):")
            print("\n".join(f"   - {line}" for line in bad[:20]))
        print("(dry-run) Ничего не записано.")
        return 0
    if bad:
        print("\n⛔ Движок проекта не обновлён (проверка до записи): проект не тронут.",
              file=sys.stderr)
        for line in bad[:20]:
            print(f"   - {line}", file=sys.stderr)
        return 5
    if (engine or gone or entries) and (busy := agent_running(target)):
        print(f"⛔ В проекте идёт прогон агента: {busy}. Обновление после него.", file=sys.stderr)
        return 3
    ETX.check_update_lock(tree)
    if tree.has_git:
        migration.GitFiles.read(tree, ETX.UPDATE_LOCK).destination(ETX.UPDATE_LOCK)
    # When the existing rule already covers the update lock, keep even the Git
    # rule refresh under the same lock. A new clone must establish ignore first.
    ignored_engine = tree.has_git and tree.git("check-ignore", "--no-index", "-q", "--", ".aurora/").returncode == 0
    if not ignored_engine:
        if tree.has_git and not activated:
            try:
                migration.check_report_rules(tree, installing=True)
            except BoundaryError as e:
                _deferred(e)
                return 7
        install_ignore(tree)
    if tree.has_git:
        migration.assert_ignored(tree, [ETX.UPDATE_LOCK])
    lock = ETX.update_lock(target, tree=tree)
    if not lock.acquire(timeout=0.5):
        print("⛔ Обновление этого проекта уже идёт.", file=sys.stderr)
        return 3
    started = False
    try:
        tree.bind_lock(lock)
        # Another updater may have completed between planning and locking.
        if storage_status.has_stamp(tree) != activated or _checked_project_version(tree, activated) != pv:
            raise BoundaryError(storage.local_rel(storage.STAMP), "проект изменился при ожидании замка, повторите update")
        entries, git = (([], None) if deferred else _storage_preflight(tree, activated))
        rp = relayout_plan(target)
        tree.release_cached_dirs()
        failed_relayout = relayout_moves(target, rp) if (rp["moves"] or rp["drop"] or rp["clash"]) else []
        # Rewrites run after the moves: a project skill that just left
        # `.opencode/skills/` must be fixed at its new home.
        rewrites = relayout_rewrites(target)
        budget = None
        if git is not None:
            migration.check_destinations(tree, [storage_status.ATTEMPT], git)
            storage_status.save_attempt(tree, "running")
            started = True
            budget = migration.Budget(seconds=storage_status.MIGRATION_SECONDS, byte_limit=storage_status.MIGRATION_BYTES)
            migration.check_report_rules(tree, installing=True)
        if ignored_engine:
            install_ignore(tree)
        if git is not None:
            storage_status.check_records(tree, git)
            migration.check_destinations(tree, [migration.STAMP], git)
            migration.check_legacy_ignore(tree, entries, migration.tracked_sources(git))
            migration.verify_admission(tree, entries, git, budget)
            migration.prepare_copies(tree, entries, budget)
        shared = [c for c in changes if not c.path.startswith(ENGINE + "/")]
        rc = _apply_full_update(tree, dirs, pv, kv, engine, gone, shared, retired, rewrites, ignored, hook, kb_shard)
        if rc:
            if started:
                failure = BoundaryError(".aurora/scripts", "не удалось применить движок; см. вывод обновления")
                _record_refusal(tree, failure)
                _deferred(failure)
            return rc
        if rp["drop"] or rp["clash"]:
            tree.release_cached_dirs()
            failed_relayout += relayout_cleanup(target, rp)
        for line in failed_relayout:
            print(f"   ⚠️ не вышло: {line}")
        if budget is not None:
            local = clean_local_state(target, untrack=False)
            if not local["checked"]:
                print(f"⛔ Локальные пути не проверены: {local['detail']}; обновление не подтверждено")
                return 7
            lp = _lp()
            removed = []
            if lp is not None:
                # Launchers and the version stamp are artifacts, not migration
                # sources: hiding them from git is safe even before the move.
                for rel in sorted({*_fixed_paths(), f"{storage.META}/{storage.STAMP}",
                                   storage.local_rel(storage.STAMP)}):
                    removed += lp.untrack_local(target, within=rel)
            if removed:
                print(f"   Локальные файлы сняты с учёта git ({len(removed)}; на диске сохранены)")
            _finish_storage_migration(tree, entries, budget)
        elif not deferred:
            local = clean_local_state(tree.root)
            if local["remaining"]:
                print("⛔ Локальные файлы остались в индексе git: "
                      + ", ".join(map(ascii, local["remaining"])), file=sys.stderr)
                return 7
            if not local["checked"]:
                print(f"⛔ Локальные пути не проверены: {local['detail']}; обновление не подтверждено")
                return 7
            if local["removed"]:
                print(f"   Локальные файлы сняты с учёта git ({len(local['removed'])}; на диске сохранены)")
                warning = untrack_warning(local["removed"])
                if warning:
                    print(warning)
        if budget is None and not deferred and tree.has_git:
            git = migration.GitFiles.read(tree, ".gitignore")
            _warn_tracked(sorted({*_tracked_fixed_paths(git), *tracked_but_ignored(target)}))
        if deferred:
            _write_if_changed(tree, f"{storage.META}/{storage.STAMP}", kv + "\n")
        else:
            stamp_version(tree, kv, activate=not activated, budget=budget)
        if budget is not None:
            print("Новые пути включены. Старые файлы оставлены.")
        print(f"\n✅ Применено: {len(dirs)} папок, {len(engine) + len(shared)} изменений файлов. Версия → {kv}")
        print("   Проверьте: в панели `kit:doctor`, затем git diff")
        return 0
    except OSError as e:
        if not started:
            raise
        active = _record_refusal(tree, e)
        if active is False:
            _deferred(e)
        else:
            text = ("Новые пути включены. Сверка не подтверждена" if active
                    else "Не удалось подтвердить, какие пути действуют")
            print(f"⛔ {text}. {e}", file=sys.stderr)
        return 7
    finally:
        lock.release()


def _finish_storage_migration(tree: ProjectTree, entries: list[migration.Copy], budget: migration.Budget) -> None:
    # New names may have appeared during the engine update. Keep the original
    # admitted inventory too, so disappearing or divergent pairs do not pass.
    # The relayout runs before this check and removes `.opencode/` after moving
    # its contents. The bound tree remembers that directory, so walking it again
    # would report a vanished boundary instead of "no legacy source here".
    with ProjectTree(tree.root) as fresh:
        latest, git = _storage_preflight(fresh, activated=False)
    if git is None:
        raise BoundaryError(tree.root, "для активации нужен тот же Git-worktree")
    before = set(entries)
    added = [entry for entry in latest if entry not in before]
    entries = [*entries, *added]
    storage_status.check_records(tree, git)
    tracked = migration.tracked_sources(git)
    migration.check_legacy_ignore(tree, entries, tracked)
    fixed = _tracked_fixed_paths(git)
    migration.assert_ignored(tree, sorted(_fixed_paths() - set(fixed)))
    migration.verify_admission(tree, entries, git, budget, compare_existing=False)
    migration.prepare_copies(tree, added, budget)
    rows = migration.verified_baseline(tree, entries, budget, git)
    budget.check(storage_status.BASELINE)
    if migration.GitFiles.read(tree, storage_status.BASELINE) != git:
        raise BoundaryError(storage_status.BASELINE, "HEAD или индекс изменились при финальной сверке")
    migration.check_legacy_ignore(tree, entries, tracked)
    migration.assert_ignored(tree, sorted(_fixed_paths() - set(fixed)))
    storage_status.check_records(tree, git)
    migration.check_destinations(tree, migration.check_paths(tree, entries), git)
    tracked = sorted({*tracked, *fixed})
    proof = storage_status.save_baseline(tree, rows, budget)
    storage_status.save_attempt(tree, "ready", budget=budget, proof=proof, tracked=tracked)
    _warn_tracked(tracked)
    # Do not remove or re-copy legacy data after the final check. An old writer
    # may still write before or after stamp_version(), and leaves its own version.


def _apply_full_update(tree, dirs, pv, kv, engine, gone, shared, retired, rewrites, ignored, hook, kb_shard):
    from install_aurora import install_attributes

    target = tree.root
    other_retired = [r for r in retired if r not in gone]
    if engine or gone:
        if ETX.read_pending(target):
            print("⚠️  Прошлое обновление оборвалось на середине; продолжаю движок. Откат: `update --rollback`.")
        effects = [c.path for c in shared] + other_retired + ["схема папок, правила Git и конфиг проекта"]
        done = apply_engine(target, engine, gone, kv, pv, effects, tree=tree)
        if not done["ok"]:
            print(f"⛔ Движок не обновлён ({done['stage']}):", file=sys.stderr)
            for line in done["problems"][:20]:
                print(f"   - {line}", file=sys.stderr)
            if done["restored"]:
                print("   файлы возвращены из снимка", file=sys.stderr)
            return 6 if done["stage"] == "write" else 5
    _apply_project_files(tree, shared, other_retired, rewrites)
    _apply_schema(tree, dirs)
    cfg_text, cfg_done = config_defaults(target, ignored)
    if cfg_done:
        _write_if_changed(tree, "aurora.config.yaml", cfg_text)
    if not _ignored(KIT_POINTER, ignored):
        _write_if_changed(tree, KIT_POINTER, str(KIT) + "\n")
    if rebuild_catalog(target, ignored, tree=tree):
        print("   каталог типов карточек пересобран")
    if hook:
        refresh_hooks(target, tree=tree)
    backfill_kb_updated(target, tree=tree, rel=kb_shard)
    install_attributes(tree)
    refresh_gitignore(target)
    # The launcher rule keeps its own standalone writer; install_attributes already
    # merged it, so this call finds nothing and only proves the rule is present.
    refresh_gitattributes(target)
    configure_merge_driver_common(target, tree=tree)
    stamp_engine(target, kv, tree=tree)
    seal_engine(target, kv, tree=tree)
    return 0


def kit_is_reachable() -> bool:
    """Понятная ошибка вместо трассировки: человек не должен читать стек, чтобы понять,
    что запустил копию скрипта из проекта, а kit лежит в другом месте."""
    if MANIFEST.is_file():
        return True
    print("Обновление берёт файлы из kit'а, а он не найден.\n", file=sys.stderr)
    print(f"  искал: {MANIFEST}", file=sys.stderr)
    hint = Path(__file__).resolve().parents[1] / "kit_path.txt"
    print(f"  подсказка о пути: {hint} — {'есть, но путь не ведёт в kit' if hint.is_file() else 'нет'}",
          file=sys.stderr)
    print("\nЧто делать:", file=sys.stderr)
    print("  1) запустите из самого kit'а:  python3 <kit>/aurora.py update <проект>", file=sys.stderr)
    print("  2) либо запишите путь к kit'у: echo /путь/к/aurora-studio > "
          "<проект>/.aurora/kit_path.txt", file=sys.stderr)
    return False


def main():
    ap = argparse.ArgumentParser(description="Обновить движок Aurora в проекте по манифесту")
    ap.add_argument("target", nargs="?", default=".", help="Корень проекта")
    ap.add_argument("--apply", action="store_true", help="Записать изменения (иначе dry-run)")
    only = ap.add_mutually_exclusive_group()
    only.add_argument("--structure-only", action="store_true",
                      help="Только папки схемы и прежний штамп до переноса; без обновления движка и активации")
    only.add_argument("--engine-only", action="store_true",
                      help="Только движок в .aurora/ этой машины; файлы проекта и git не трогаются")
    ap.add_argument("--allow-downgrade", action="store_true",
                    help="Разрешить обновление, когда движок или штамп проекта НОВЕЕ кита (осознанный откат кита)")
    only.add_argument("--rollback", action="store_true",
                      help="Вернуть движок проекта (.aurora/) к состоянию до последнего обновления из снимка; "
                           "без --apply — только просмотр")
    a = ap.parse_args()
    target = Path(a.target).expanduser()
    if a.rollback:                                  # откату нужны снимки в ~/.aurora, а не кит
        return run_rollback(target, a.apply)
    if not kit_is_reachable():
        return 2
    if a.engine_only:
        return run_engine_only(target, a.apply)
    return run(target, a.apply, a.structure_only, a.allow_downgrade)


if __name__ == "__main__":
    sys.exit(main())

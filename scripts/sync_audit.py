#!/usr/bin/env python3
"""sync_audit.py — зеркала Sources/: целостность и дрейф (фреймворк «Аврора»).

Синк пишет состояние (`sync_state.md` у wiki, `update_log.md` у доски), но никто не
сверяет состояние с диском — и зеркало тихо расходится с реальностью. Скрипт делает
эту сверку машинно (на крупной базе ручной аудит показал 216 «пропавших» и 526
незарегистрированных файлов).

Что проверять, скрипт не знает заранее: список зеркал даёт реестр подключённых модулей
(`sources_registry.py`), а правила сверки — вид хранилища, объявленный модулем:
wiki (дерево страниц с номерами) или board (плоский список задач с ключами).

Что проверяется:
  MISSING     — страница/задача есть в состоянии синка, файла на диске нет
  ORPHAN      — файл на диске есть, в состоянии синка не зарегистрирован
  MOVED       — файл найден по page_id, но лежит не там, где записано состояние
  COLLISION   — один page_id зарегистрирован под разными путями (или путь — дважды)
  STALE       — состояние синка старше N дней (по умолчанию 14)
  ШАПКА С ПОВТОРОМ ПОЛЯ ИЛИ ПОДЛОГОМ — поле записано дважды, в значении знак конца строки,
                `trusted` или отметка веб-зеркала в зеркале, которое их не пишет, шапка не
                закрыта в пределах потолка чтения, оборвана подложной чертой или у заголовка нет
                закрывающей кавычки (след подделки через заголовок)

Запуск из корня проекта:
  python3 .aurora/scripts/sync_audit.py
  python3 .aurora/scripts/sync_audit.py --source Confluence
  python3 .aurora/scripts/sync_audit.py --stale-days 7 --report Artifacts/reports/2026-07-26_sync_audit.md
  python3 .aurora/scripts/sync_audit.py --json      # для панели

Ничего не меняет. Выход: 0 — расхождений нет; 1 — есть (нужен досинк или чистка).

Панель: `sync:audit` · `sync:diff` (флаги --drift)
В отчётах и рекомендациях называйте эту команду так, как она называется в панели
и в реестре, — а не путём к скрипту: человек нажимает кнопку, а не набирает python3.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import sys
from datetime import date, datetime

import sources_registry as R
from aurora_common import (KB_ROOT, TRUSTED, card_sources, file_head, frontmatter, git_guard,
                           head_dupes, head_odd, head_pairs, real_inside, split_frontmatter,
                           walk_md, with_fields)
from card_types import run_script, try_write_card
from sources_core import (ASSET_DIR_RE, SERVICE_RE, cited_by_cards,  # noqa: E402
                          is_promoted_document, nfc)

from aurora_common import file_head_text, head_text
from aurora_common import (WEB_RECOVERY_REQUIRED, file_hash, project_web_recovery, utc_today,
                           web_page_blocked, web_recovery_path)  # noqa: E402
TODAY = date.fromisoformat(utc_today())   # дата в UTC, как у всех записей

ROW_RE = re.compile(r"^\|\s*[^|]*\|\s*(\d{4,})\s*\|([^|]*)\|\s*([^|]+?)\s*\|\s*([A-Z_]+)?\s*\|")
JIRA_ROW_RE = re.compile(r"^\|\s*([A-Z][A-Z0-9]+-\d+)\s*\|([^|]*)\|\s*([^|]+?)\s*\|")
# Строка состояния веб-зеркала: номер, адрес, доверие, файл, статус. Ключ — имя файла.
WEB_ROW_RE = re.compile(r"^\|\s*\d+\s*\|\s*https?://[^|]+\|[^|]*\|\s*([^|/]+?\.md)\s*\|")
# page_id пишется в шапке зеркала (`page_id: 12345`); `- **ID:** 12345` — формат
# прежнего синк-скилла, он ещё встречается в старых проектах
ID_IN_FILE_RE = re.compile(r"^\s*(?:page_id:\s*|-\s*\*\*ID:\*\*\s*)(\d{4,})", re.M)
DATE_RE = re.compile(r"(\d{4}-\d{2}-\d{2})")


def disk_files(root: str) -> dict:
    """{относительный путь: полный путь} для всех .md, кроме служебных файлов синка."""
    out = {}
    for dirpath, _, files in os.walk(root):
        for f in files:
            if not f.endswith(".md") or SERVICE_RE.search(f):
                continue
            full = os.path.join(dirpath, f).replace("\\", "/")
            out[nfc(os.path.relpath(full, root).replace("\\", "/"))] = full
    return out


def foreign_files(root: str, pages=None) -> list:
    """Файлы зеркала, которые не страницы и не служебное: `.md_COLLISION`, `.bak`, копии.

    Зеркало — машинная выгрузка, и всё, что в нём не выгружено синком, — след прежних
    инструментов. Пока аудит смотрел только на `.md`, такой файл был невидим, а папка с
    ним читалась человеком как дубль каталога, переживший `--force --prune`.
    """
    out = []
    for dirpath, _, files in os.walk(root):
        for f in files:
            if f.startswith(".") or f.endswith(".md") or SERVICE_RE.search(f):
                continue
            rel = nfc(os.path.relpath(os.path.join(dirpath, f), root).replace("\\", "/"))
            m = ASSET_DIR_RE.search(rel)
            if m:
                # Схемы страницы — содержимое зеркала, пока есть сама страница. Схемы
                # страницы, которой в состоянии нет, — след прежней раскладки (PRJ-B
                # 29.09.2026: 36 файлов, один с путём длиннее предела).
                page = rel[:m.end() - len("_assets/")]
                if pages is None or {page + ".md", page + "/index.md"} & pages:
                    continue
            out.append(rel)
    return sorted(out)


def parse_wiki_state(root: str, state_name: str):
    """→ (записи с полным путём, записи только с page_id (путь обрезан), дата, нечитаемые строки).

    Синк иногда пишет путь сокращённо («.../Имя.md») — такая запись всё ещё пригодна:
    страницу можно найти на диске по page_id из тела файла.
    """
    state = os.path.join(root, state_name)
    if not os.path.isfile(state):
        return [], [], None, 0
    rows, truncated, bad = [], [], 0
    text = open(state, encoding="utf-8", errors="ignore").read()
    m = DATE_RE.search(text[:400])
    state_date = m.group(1) if m else None
    for line in text.splitlines():
        if not line.startswith("|") or line.startswith("|---") or "Page ID" in line:
            continue
        m = ROW_RE.match(line)
        if not m:
            if re.match(r"^\|\s*\d+\s*\|", line):
                bad += 1
            continue
        page_id, _title, path, status = m.group(1), m.group(2), m.group(3).strip(), (m.group(4) or "")
        path = nfc(path.replace("\\", "/"))
        if not path.endswith(".md"):
            bad += 1
        elif path.startswith(".../") or "/.../" in path:
            truncated.append((page_id, path))
        else:
            rows.append((page_id, path, status))
    return rows, truncated, state_date, bad


def parse_board_state(root: str, state_name: str):
    log = os.path.join(root, state_name)
    if not os.path.isfile(log):
        return [], None
    rows, latest = [], None
    for line in open(log, encoding="utf-8", errors="ignore"):
        m = JIRA_ROW_RE.match(line)
        web = None if m else WEB_ROW_RE.match(line)
        if not m and not web:
            # Веб-зеркало ведёт дату синка в шапке, а не в строках. Аудит понимал только
            # строки задач Jira и писал «нет update_log.md», глядя на файл из сорока строк.
            if line.startswith("**Sync Date:**") and (d := DATE_RE.search(line)):
                latest = max(latest or d.group(1), d.group(1))
            continue
        key = m.group(1) if m else os.path.splitext(web.group(1).strip())[0]
        # дату ищем во всей строке: у прежнего LLM-лога и у нового состояния разные колонки
        d = DATE_RE.search(line)
        if d:
            latest = max(latest or d.group(1), d.group(1))
        rows.append((key, d.group(1) if d else "—"))
    return rows, latest


def days_since(iso: str | None) -> int | None:
    if not iso:
        return None
    try:
        return (TODAY - datetime.strptime(iso, "%Y-%m-%d").date()).days
    except ValueError:
        return None


def audit_wiki(src: dict, stale_days: int, out: list, stats: dict) -> int:
    """Дерево страниц: путь и номер страницы должны сходиться с состоянием синка."""
    root, state_name = src["path"], src["state"]
    if not os.path.isdir(root):
        out.append(f"- зеркала {src['id']} нет ({root}/) — пропущено\n")
        return 0
    rows, truncated, state_date, bad = parse_wiki_state(root, state_name)
    files = {rel: full for rel, full in disk_files(root).items() if not os.path.islink(full)}
    out.append(f"## {src['id']} ({root})\n")
    if not rows and not truncated:
        if not files:
            out.append("- зеркало пустое, синк ещё не запускался — проверять нечего\n")
            return 0
        out.append(f"- **нет {state_name}** или он не разбирается: файлов на диске {len(files)}, "
                   "состояние синка неизвестно → аудит невозможен, зафиксируйте состояние синком.\n")
        stats[src["id"]] = {"kind": "wiki", "path": root, "no_state": True,
                            "files": len(files)}
        return 1

    by_path, by_id = {}, {}
    collisions = []
    for page_id, path, _status in rows:
        if path in by_path and by_path[path] != page_id:
            collisions.append(f"путь `{path}` зарегистрирован за page_id {by_path[path]} и {page_id}")
        by_path[path] = page_id
        by_id.setdefault(page_id, set()).add(path)
    for pid, paths in by_id.items():
        if len(paths) > 1:
            collisions.append(f"page_id {pid} → " + ", ".join(f"`{p}`" for p in sorted(paths)))

    ids_on_disk = {}
    for rel, full in files.items():
        try:
            m = ID_IN_FILE_RE.search(open(full, encoding="utf-8", errors="ignore").read(4000))
        except Exception:
            m = None
        if m:
            ids_on_disk.setdefault(m.group(1), []).append(rel)

    missing, moved, claimed = [], [], set()
    for path, pid in sorted(by_path.items()):
        if path in files:
            claimed.add(path)
            continue
        elsewhere = ids_on_disk.get(pid)
        if elsewhere:
            moved.append((pid, path, elsewhere[0]))
            claimed.update(elsewhere)
        else:
            missing.append((pid, path))
    for pid, path in truncated:
        elsewhere = ids_on_disk.get(pid)
        if elsewhere:
            claimed.update(elsewhere)
        else:
            missing.append((pid, path + "  (путь в состоянии обрезан)"))
    orphans = sorted(rel for rel in files if rel not in claimed)

    # Пути, различающиеся только регистром, — это не потеря страницы, а переименование
    # в источнике, которое не доехало до диска: файловая система macOS и Windows к
    # регистру нечувствительна и оставляет папку под старым именем. Показывать это
    # как MISSING и ORPHAN одновременно — врать про потерю.
    by_ci = {rel.casefold(): rel for rel in orphans}
    recase = []
    for pid, path in list(missing):
        hit = by_ci.get(path.casefold())
        if hit:
            recase.append((pid, hit, path))
            missing.remove((pid, path))
            orphans.remove(hit)
            del by_ci[path.casefold()]
    # то же самое, но найденное по page_id: MOVED сказал бы «перепишите состояние»,
    # хотя переписывать нужно не состояние, а регистр папки на диске
    for pid, path, on_disk in list(moved):
        if path.casefold() == on_disk.casefold():
            recase.append((pid, on_disk, path))
            moved.remove((pid, path, on_disk))

    age = days_since(state_date)
    out.append(f"- зарегистрировано записей: {len(rows) + len(truncated)} "
               f"(полных путей {len(by_path)}, обрезанных — резолв по page_id: {len(truncated)}), "
               f"файлов на диске: {len(files)}")
    out.append(f"- дата состояния: {state_date or '—'}" + (f" ({age} дн. назад)" if age is not None else ""))
    if bad:
        out.append(f"- строк состояния, которые не разобрались: **{bad}**")
    if truncated:
        out.append(f"- ⚠️ синк пишет обрезанные пути ({len(truncated)} строк) — состояние теряет "
                   "проверяемость; синк-скилл должен писать полный путь от корня зеркала")
    foreign = foreign_files(root, {nfc(r) for r in by_path})
    out.append(f"- MISSING: **{len(missing)}** · MOVED: **{len(moved)}** · ORPHAN: **{len(orphans)}** "
               f"· CASE: **{len(recase)}** · COLLISION: **{len(collisions)}** "
               f"· ПОСТОРОННИЕ: **{len(foreign)}**\n")
    stats[src["id"]] = {"kind": "wiki", "path": root, "missing": len(missing),
                        "orphan": len(orphans), "moved": len(moved), "case": len(recase),
                        "collision": len(collisions), "foreign": len(foreign),
                        "state_date": state_date, "age_days": days_since(state_date)}

    problems = (len(missing) + len(orphans) + len(collisions) + len(moved) + len(recase)
                + len(foreign) + bad)
    if foreign:
        out.append(f"### ПОСТОРОННИЕ — файлы, которых синк не выгружал ({len(foreign)})\n")
        out.append("Следы прежних инструментов: `.md_COLLISION`, `.bak`, копии. Зеркало — "
                   "машинная выгрузка, такому в нём не место; папка с ними читается как "
                   "дубль каталога. Схемы без страницы — след прежней раскладки. Убрать: "
                   "`sync:confluence --prune`, без сети — `kb_names.py --apply`.\n")
        for f in foreign[:20]:
            out.append(f"- `{f}`")
        if len(foreign) > 20:
            out.append(f"- … ещё {len(foreign) - 20}")
        out.append("")
    if recase:
        out.append(f"### CASE — путь отличается только регистром ({len(recase)})\n")
        out.append("Страницу переименовали в источнике, а файловая система оставила папку "
                   "под старым именем. Страница на месте, потери нет.\n")
        for pid, on_disk, in_state in recase[:20]:
            out.append(f"- {pid} · на диске `{on_disk}` · в состоянии `{in_state}`")
        if len(recase) > 20:
            out.append(f"- … ещё {len(recase) - 20}")
        out.append("")
    if age is not None and age > stale_days:
        out.append(f"⚠️ STALE: состояние синка старше {stale_days} дней — "
                   f"запустите `{src['command'] or 'синк'}`.\n")
        problems += 1
    if missing:
        out.append(f"### MISSING — в состоянии есть, на диске нет ({len(missing)})\n")
        for pid, path in missing[:40]:
            out.append(f"- {pid} · `{path}`")
        if len(missing) > 40:
            out.append(f"- … ещё {len(missing) - 40}")
        out.append("")
    if moved:
        out.append(f"### MOVED — файл найден по page_id в другом месте ({len(moved)})\n")
        for pid, was, now in moved[:40]:
            out.append(f"- {pid}: состояние `{was}` → диск `{now}`")
        if len(moved) > 40:
            out.append(f"- … ещё {len(moved) - 40}")
        out.append("")
    if orphans:
        out.append(f"### ORPHAN — на диске есть, в состоянии нет ({len(orphans)})\n")
        for rel in orphans[:40]:
            out.append(f"- `{rel}`")
        if len(orphans) > 40:
            out.append(f"- … ещё {len(orphans) - 40}")
        out.append("")
    if collisions:
        out.append(f"### COLLISION ({len(collisions)})\n")
        for c in collisions[:40]:
            out.append(f"- {c}")
        out.append("")
    return problems


def duplicate_head_files(root: str) -> list:
    """Файлы зеркала, где одно поле шапки записано дважды: [(путь, [ключи])].

    Повтор ключа — след подделки через значение соседнего поля (заголовок страницы с
    переводом строки, объявивший себя `trusted: true`): писатели зеркал такого не делают.
    """
    bad = []
    for rel, full in sorted(disk_files(root).items()):
        if os.path.islink(full) or web_page_blocked(full):
            continue                    # чтение через ссылку — вне границы зеркала (AC-18)
        dup = head_dupes(file_head(full)[0] or "")
        if dup:
            bad.append((rel, dup))
    return bad


def odd_head_files(root: str) -> list:
    """Файлы зеркала с подозрительной шапкой: [(путь, [коды причин])] (`aurora_common.head_odd`).

    Не только повтор поля: заголовок с U+2028 и подобными знаками конца строки или одиночное
    `trusted` в зеркале Confluence/Jira, которое такого поля не пишет, — тот же след, а
    дублей поля в нём нет. Писатели зеркал сегодня такого не пишут, но неизменные страницы
    живут на диске (у Confluence до недели, у Jira до правки задачи), поэтому уже записанное
    обнаруживаем и сообщаем, а данные проекта сами не переписываем.
    """
    bad = []
    for rel, full in sorted(disk_files(root).items()):
        if os.path.islink(full) or web_page_blocked(full):
            continue                    # чтение через ссылку — вне границы зеркала (AC-18)
        head, state = file_head(full)
        if state == "none":
            continue
        if any(k == "status" and v.strip().strip('"').strip("'").lower() == "incomplete"
               for k, v in head_pairs(head or "")):
            continue                    # страница не завершена — её шапка ещё не приговор (RFC §3.4)
        # open/split — шапка не закрыта в пределах потолка или оборвана подложной чертой:
        # читалка доверия (`declared_trust`) такому файлу не верит, и мы его называем.
        if state == "open" and not any(k in MIRROR_FIELDS for k, _v in head_pairs(head or "")):
            continue          # обычный документ с `---` в начале: полей зеркала нет, обвинять не в чем
        codes = ([state] if state in ("open", "split", "quote") else []) + head_odd(head or "")
        if codes:
            bad.append((rel, codes))
    return bad


ODD_WHY = {"dup": "поле записано дважды", "break": "в значении знак конца строки",
           "trusted": "`trusted` или отметка веб-зеркала в зеркале, которое их не пишет",
           "open": "шапка не закрыта в пределах потолка чтения (заполнение)",
           "split": "шапку обрывает подложная черта в заголовке",
           "quote": "в заголовке нет закрывающей кавычки (его разорвал перевод строки)"}

# Поля, по которым файл узнаётся как зеркало (веб, Confluence, Jira): без них файл с незакрытой
# шапкой — обычный документ, а не подделка.
MIRROR_FIELDS = ("source_kind", "trusted", "page_id", "key")


def audit_heads(src: dict, out: list, stats: dict, bad: list | None = None) -> int:
    """Предупреждение о подозрительных шапках; каждая такая — проблема зеркала.

    `bad` — находки уже сделанного обхода: web-дерево читается один раз, и аудит не
    перечитывает шапки второй раз (AC-3). Без `bad` дерево обходится и читается здесь.
    """
    if bad is None:
        if not os.path.isdir(src["path"]):
            return 0
        bad = odd_head_files(src["path"])
    if not bad:
        return 0
    out.append(f"- ⚠️ **ШАПКА С ПОВТОРОМ ПОЛЯ ИЛИ ПОДЛОГОМ: {len(bad)}** — доверие такого источника "
               "не объявлено; проверьте заголовок страницы и перезапишите файл "
               "(`sync:web --force`, у остальных зеркал — `--force` их команды):")
    for rel, codes in bad[:20]:
        out.append(f"  - `{rel}`: {', '.join(ODD_WHY[c] for c in codes)}")
    if len(bad) > 20:
        out.append(f"  - … ещё {len(bad) - 20}")
    out.append("")
    stats.setdefault(src["id"], {})["dup_head"] = len(bad)
    return len(bad)


def superseded_documents(files: dict) -> list:
    """[(файл, чем заменён)] — поднятые расшифровки с `superseded_by:` в шапке.

    Убранное в папку с подчёркивания (`_outdated/`) уже разобрано человеком: звать его снова
    «перевести карточки и убрать в архив» значит советовать сделанное.
    """
    out = []
    for rel, full in sorted(files.items()):
        if rel.split("/")[0].startswith("_") or not is_promoted_document(full):
            continue
        head = open(full, encoding="utf-8", errors="ignore").read(800)
        m = re.search(r"^superseded_by:[ \t]*(\S+)", head, re.M)
        if m:
            out.append((rel, m.group(1)))
    return out


def audit_board(src: dict, stale_days: int, out: list, stats: dict) -> int:
    """Плоская доска: ключ задачи — имя файла, состояние — список ключей."""
    root, state_name = src["path"], src["state"]
    if not os.path.isdir(root):
        out.append(f"- зеркала {src['id']} нет ({root}/) — пропущено\n")
        return 0
    rows, latest = parse_board_state(root, state_name)
    # Ссылки за пределы зеркала не читаем и в инвентаре не показываем: тот же пропуск, что
    # у `audit_wiki` (SEC-05/QA-06, AC-18). Здесь, а не в `disk_files`: обход и подсчёт
    # файлов остаются полными, а чтение (`is_promoted_document`, `superseded_documents`)
    # не доходит до цели ссылки.
    files = {rel: full for rel, full in disk_files(root).items() if not os.path.islink(full)}
    # Вложения страниц и поднятые из них расшифровки документов — содержимое зеркала, но не
    # выгруженные страницы: строки в состоянии у них нет и быть не должно. Папка вложений у
    # веб-модуля — `_files/`, а `ASSET_DIR_RE` знает только `X_assets/` из Confluence; по
    # соглашению движка папка с подчёркивания — не источники (так их пропускает и план).
    keys_on_disk = {os.path.splitext(os.path.basename(rel))[0].upper(): rel
                    for rel, full in files.items()
                    if not ASSET_DIR_RE.search(rel) and not rel.split("/")[0].startswith("_")
                    and not is_promoted_document(full)}
    out.append(f"## {src['id']} ({root})\n")
    if not rows:
        if not files:
            out.append("- зеркало пустое, экспорт ещё не запускался — проверять нечего\n")
            return 0
        out.append(f"- **нет {state_name}** или он пуст: файлов на диске {len(files)} — "
                   "состояние синка не ведётся.\n")
        stats[src["id"]] = {"kind": "board", "path": root, "no_state": True,
                            "files": len(files)}
        return 1

    logged = {k.upper(): d for k, d in rows}
    missing = sorted(k for k in logged if k not in keys_on_disk)
    orphans = sorted(k for k in keys_on_disk if k not in logged)
    age = days_since(latest)
    out.append(f"- в логе задач: {len(logged)} · файлов на диске: {len(files)}")
    out.append(f"- последний синк: {latest or '—'}" + (f" ({age} дн. назад)" if age is not None else ""))
    out.append(f"- MISSING: **{len(missing)}** · ORPHAN: **{len(orphans)}**\n")
    stats[src["id"]] = {"kind": "board", "path": root, "missing": len(missing),
                        "orphan": len(orphans), "state_date": latest,
                        "age_days": age}
    # Сирота, на которую ссылается карточка, и сирота, о которой все забыли, — разные
    # случаи: первую нельзя просто удалить, и отчёт обязан это различать, иначе человек
    # гадает, почему `--prune` отработал, а расхождение осталось.
    cited = cited_by_cards(root, [keys_on_disk[k] for k in orphans])
    if cited:
        out.append(f"- из них на **{len(cited)}** ссылаются карточки (`source:`) — поэтому "
                   f"`{src['command'] or 'синк'} --prune` их и не удалил: это оборвало бы провенанс.")
        out.append("  Сначала перенацелить ссылки: `kb:remap-sources --mirror "
                   f"{root}`, потом повторить prune.\n")
    problems = len(missing) + len(orphans)
    if age is not None and age > stale_days:
        out.append(f"⚠️ STALE: лог синка старше {stale_days} дней — "
                   f"запустите `{src['command'] or 'синк'}`.\n")
        problems += 1
    if missing:
        out.append(f"### MISSING ({len(missing)})\n" + ", ".join(missing[:60]) + "\n")
    if orphans:
        out.append(f"### ORPHAN ({len(orphans)})\n" + ", ".join(orphans[:60]) + "\n")
    # Документ, заменённый новой версией (`superseded_by:` в шапке поднятой расшифровки).
    # Доверие у старой версии сохранено, но знание стоит перевести на новую — это не
    # поломка зеркала, поэтому в число проблем не идёт.
    replaced = superseded_documents(files)
    if replaced:
        cited_old = set(cited_by_cards(root, [r for r, _n in replaced]))
        out.append(f"### Документ заменён новой версией ({len(replaced)})\n")
        for rel, new in replaced[:30]:
            out.append(f"- {rel} → {new}"
                       + (" · на старую ссылаются карточки" if rel in cited_old else ""))
        out.append("  Перевести карточки на новую версию (`sources:`), старую убрать в "
                   "`_files/_outdated/`.\n")
    return problems


# ------------------------------------------------------------------ site: дерево страниц сайта

SITE_PAGE = "index.md"
SITE_FILES = "_files"
SITE_MANIFEST = "manifest.json"
SITE_HEAD_BYTES = 4096          # шапка страницы сайта читается тем же окном, что и план


def _site_text(root: str, rel: str) -> str:
    """Текст файла зеркала от начала до конца шапки через `real_inside`;
    ссылка и выход за корень — пусто (AC-18).

    Одно чтение на файл: из этого же текста разбираются и поля страницы, и шапка на
    предмет подлога (`file_head_text`), поэтому обход web-дерева читает файл один раз.
    """
    full = real_inside(root, rel)
    if not full or os.path.islink(full):
        return ""
    return head_text(full, tail=600)
def _site_head_codes(head: str, state: str) -> list:
    """Коды подозрительной шапки по уже прочитанному тексту (AC-3: без второго разбора).

    Правила те же, что у `odd_head_files`: незакрытая шапка без полей зеркала — обычный
    документ, а не подделка.
    """
    if state == "open" and not any(k in MIRROR_FIELDS for k, _v in head_pairs(head)):
        return []
    return ([state] if state in ("open", "split", "quote") else []) + head_odd(head)
def _head_says_incomplete(head: str) -> bool:
    """`status: incomplete` в уже прочитанной шапке: страница не завершена, шапка не приговор."""
    return any(k == "status" and v.strip().strip('"').strip("'").lower() == "incomplete"
               for k, v in head_pairs(head))


def _site_fields(root: str, rel: str) -> dict:
    text = _site_text(root, rel)
    return frontmatter(text) if text.startswith("---") else {}


def parse_site_state(root: str, state_name: str):
    """Журнал `site` → (записи, дата, нечитаемые строки, строки старого плоского формата).

    Девять колонок из RFC §4.4: `# | ID | URL | Query | Trusted | Depth | Parent | Local Path | Status`.
    Пять колонок — прежний плоский `update_log.md`: его строки не смешиваются с деревом, а
    называются отдельно (пока не сделана `--migrate-layout`).
    """
    state = real_inside(root, state_name)
    if not state or os.path.islink(state) or not os.path.isfile(state):
        return [], None, 0, 0
    text = open(state, encoding="utf-8", errors="ignore").read()
    m = DATE_RE.search(text[:400])
    state_date = m.group(1) if m else None
    rows, bad, legacy = [], 0, 0
    for line in text.splitlines():
        if not line.startswith("|") or line.startswith("|---") or "Local Path" in line:
            continue
        cells = [c.strip() for c in line.strip().strip("|").split("|")]
        if not cells or not re.fullmatch(r"\d+", cells[0] or ""):
            continue
        if len(cells) == 5:
            legacy += 1
            continue
        if len(cells) < 9:
            bad += 1
            continue
        rid, url, _query, _trusted, depth, parent, path, status = cells[1:9]
        path = nfc(path.strip('"').strip("'").replace("\\", "/"))
        if not path:
            bad += 1
            continue
        parent = parent.strip('"').strip("'")
        rows.append({"id": rid.strip('"').strip("'"), "url": url, "depth": depth,
                     "parent": "" if parent in ("-", "") else parent,
                     "path": path, "status": status.strip().lower()})
    return rows, state_date, bad, legacy


def _site_inventory(root: str, state_name: str):
    """(страницы, незавершённые папки, файлы, подозрительные шапки, поля корневых `.md`) дерева `site`.

    Страница — `<папка>/index.md` вне `_files/`. `status: incomplete` не читается вовсе:
    такая страница и её вложения не участвуют ни в одной находке.

    Дерево обходится один раз и каждый файл читается один раз (AC-3): тот же прочитанный
    текст идёт и в поля страницы, и в проверку шапки на подлог. На 100k страниц второй
    обход со вторым чтением стоил бы удвоения времени аудита.
    """
    pages, incomplete, files, bad, root_fields = {}, set(), [], [], {}
    for dirpath, dirs, names in os.walk(root, followlinks=False):
        dirs[:] = sorted(d for d in dirs if not d.startswith(".")
                         and not os.path.islink(os.path.join(dirpath, d)))
        for f in sorted(names):
            full = os.path.join(dirpath, f)
            rel = nfc(os.path.relpath(os.path.abspath(full), os.path.abspath(root)).replace("\\", "/"))
            if f.startswith(".") or rel == nfc(state_name) or SERVICE_RE.search(f):
                continue
            link = os.path.islink(full)
            files.append((rel, link))
            if link or not rel.endswith(".md"):
                continue
            is_page = rel.endswith("/" + SITE_PAGE) and "_files/" not in rel
            if is_page and web_page_blocked(full):
                incomplete.add(rel[:-len("/" + SITE_PAGE)])
                continue
            text = _site_text(root, rel)
            head, state = file_head_text(text)
            fm = frontmatter(text) if text.startswith("---") else {}
            if state != "none" and not _head_says_incomplete(head or ""):
                codes = _site_head_codes(head or "", state)
                if codes:
                    bad.append((rel, codes))
            if "/" not in rel:
                root_fields[rel] = fm
            if not is_page:
                continue
            if (fm.get("status") or "").strip().lower() == "incomplete":
                incomplete.add(rel[:-len("/" + SITE_PAGE)])
                continue
            pages[rel] = {"rel": rel, "id": (fm.get("id") or "").strip(),
                          "parent": (fm.get("parent_id") or "").strip(),
                          "kind": (fm.get("source_kind") or "").strip()}
    return pages, incomplete, files, sorted(bad), root_fields


def _site_manifest(root: str, owner: str):
    """`{файл: …}` из `manifest.json` папки `_files`; None — манифеста нет или он не читается."""
    rel = (owner + "/" if owner else "") + SITE_FILES + "/" + SITE_MANIFEST
    full = real_inside(root, rel)
    files_dir = os.path.join(root, owner, SITE_FILES) if owner else os.path.join(root, SITE_FILES)
    if (not full or os.path.islink(files_dir)
            or os.path.islink(os.path.join(files_dir, SITE_MANIFEST))):
        return None
    try:
        with open(full, encoding="utf-8") as f:
            data = json.load(f)
    except (OSError, ValueError):
        return None
    assets = data.get("assets") if isinstance(data, dict) else None
    if not isinstance(assets, dict):
        return None
    return {"shared": bool(data.get("shared")),
            "assets": {nfc(str(name).replace("\\", "/")) for name in assets}}


def _site_foreign(root: str, pages: dict, incomplete: set, files: list, root_fields: dict) -> tuple:
    """(посторонние файлы, строки старого плоского формата). Вложения — по манифестам.

    Корневой `_files` (shared) и поднятые документы сиротами не считаются; файл в `_files`,
    которого нет в манифесте, — FOREIGN. Ссылки не читаются.
    """
    folders = {rel[:-len("/" + SITE_PAGE)] for rel in pages}
    foreign, legacy = [], []
    manifests: dict = {}
    accounted = set()
    for rel, link in files:
        if link or "_files/" not in rel:
            continue
        if rel.startswith(SITE_FILES + "/"):
            owner, inner = "", rel[len(SITE_FILES) + 1:]
        else:
            owner, _sep, inner = rel.partition("/" + SITE_FILES + "/")
        if owner and owner not in folders and owner not in incomplete:
            continue
        if inner == SITE_MANIFEST:
            accounted.add(rel)
            continue
        if owner in incomplete:
            accounted.add(rel)
            continue
        if owner not in manifests:
            manifests[owner] = _site_manifest(root, owner)
        man = manifests[owner]
        if man and nfc(inner) in man["assets"]:
            accounted.add(rel)
    for rel, link in files:
        if link:
            foreign.append(rel)
            continue
        if "_files/" in rel:
            owner = ("" if rel.startswith(SITE_FILES + "/")
                     else rel.split("/" + SITE_FILES + "/", 1)[0])
            if rel in accounted or owner in incomplete:
                continue
            foreign.append(rel)
            continue
        if rel.endswith("/" + SITE_PAGE):
            continue                    # страница (в том числе без id) — дело ORPHAN/COLLISION
        if rel.endswith(".md") and "/" not in rel:
            fm = root_fields.get(rel) or {}
            kind = (fm.get("source_kind") or "").strip().split()[0] if fm.get("source_kind") else ""
            if kind == "web-document":
                continue                # поднятый документ в корне зеркала
            if kind == "web":
                legacy.append(rel)      # плоское зеркало до --migrate-layout
                continue
        foreign.append(rel)
    return sorted(foreign), sorted(legacy)


def _site_parent_problems(pages: dict, rows: list) -> list:
    """Нарушения `parent_id`: родитель не найден или путь страницы не дочерний."""
    disk_by_id, journal_by_id = {}, {}
    for rel, page in pages.items():
        if page["id"]:
            disk_by_id.setdefault(page["id"], []).append(rel)
    for row in rows:
        if row["id"]:
            journal_by_id.setdefault(row["id"], []).append(row["path"])

    def parent_rel(pid: str) -> str:
        got = disk_by_id.get(pid) or journal_by_id.get(pid) or []
        return sorted(got)[0] if got else ""

    def depth(rel: str) -> int:
        return rel.count("/")

    problems, seen = [], set()

    def add(msg: str) -> None:
        if msg not in seen:
            seen.add(msg)
            problems.append(msg)

    def check(rel: str, parent: str, journal_parent: str = "") -> None:
        if parent and journal_parent and parent != journal_parent:
            add(f"`{rel}`: parent_id `{parent}` в шапке, `{journal_parent}` в журнале")
        if parent:
            prel = parent_rel(parent)
            if not prel:
                add(f"`{rel}`: родитель `{parent}` не найден")
                return
            folder = prel[:-len("/" + SITE_PAGE)]
            if not rel.startswith(folder + "/") or depth(rel) != depth(prel) + 1:
                add(f"`{rel}`: родитель `{parent}` лежит в `{prel}`, путь не дочерний")
        elif depth(rel) != 1:
            add(f"`{rel}`: нет parent_id, но путь глубже первого уровня")

    by_path = {row["path"]: row for row in rows}
    disk_ids = {page["id"] for page in pages.values() if page["id"]}
    for rel, page in sorted(pages.items()):
        row = by_path.get(rel)
        check(rel, page["parent"], row["parent"] if row else "")
    for row in rows:
        if row["path"] not in pages and row["id"] not in disk_ids:
            check(row["path"], row["parent"])
    return problems


def _audit_recovery(src, out, stats):
    root = src["path"]
    out.append(f"## {src['id']} ({root})\n- {WEB_RECOVERY_REQUIRED}\n")
    stats[src["id"]] = {"kind": "site", "path": root, "status": "recovery-required",
                        "reason": WEB_RECOVERY_REQUIRED}
    return 1


def audit_site(src: dict, stale_days: int, out: list, stats: dict) -> int:
    """Дерево сайта: журнал `update_log.md` против `index.md` и манифестов вложений."""
    root, state_name = src["path"], src["state"] or "update_log.md"
    if web_recovery_path(root):
        return _audit_recovery(src, out, stats)
    if not os.path.isdir(root):
        out.append(f"- зеркала {src['id']} нет ({root}/) — пропущено\n")
        return 0
    rows_all, state_date, bad, legacy_rows = parse_site_state(root, state_name)
    rows = [r for r in rows_all if r["status"] != "incomplete"]
    pages, incomplete, files, odd_heads, root_fields = _site_inventory(root, state_name)
    if incomplete and web_recovery_path(root):
        return _audit_recovery(src, out, stats)
    # Журнал сказал `incomplete` — страница и её папка не читаются, даже если шапка на
    # диске успела стать `complete`: синк ещё не закрыл транзакцию (RFC §3.4).
    for path in {r["path"] for r in rows_all if r["status"] == "incomplete"}:
        if path.endswith("/" + SITE_PAGE):
            incomplete.add(path[:-len("/" + SITE_PAGE)])
            pages.pop(path, None)
    rows = [r for r in rows
            if not (r["path"].endswith("/" + SITE_PAGE)
                    and r["path"][:-len("/" + SITE_PAGE)] in incomplete)]
    out.append(f"## {src['id']} ({root})\n")
    # Шапки на подлог проверены тем же обходом, что собрал страницы: второй проход по
    # дереву и второе чтение каждой шапки здесь удвоили бы время аудита (AC-3).
    head_problems = audit_heads(src, out, stats, bad=odd_heads)
    foreign, legacy_files = _site_foreign(root, pages, incomplete, files, root_fields)
    if legacy_rows or legacy_files:
        out.append(f"- **старый плоский layout**: строк журнала {legacy_rows}, файлов {len(legacy_files)} — "
                   "дерево `site` не читается до `sync:web --migrate-layout`; файлы не тронуты.\n")
        stats[src["id"]] = {"kind": "site", "path": root, "old_flat": True,
                            "pages": len(pages), "files": len(files)}
        return 1 + bad + head_problems
    if not rows_all:
        if not files:
            out.append("- зеркало пустое, синк ещё не запускался — проверять нечего\n")
            return 0
        out.append(f"- **нет {state_name}** или он не разбирается: страниц на диске {len(pages)}, "
                   "журнал синка неизвестен → аудит невозможен, зафиксируйте состояние синком.\n")
        stats[src["id"]] = {"kind": "site", "path": root, "no_state": True,
                            "pages": len(pages), "files": len(files), "dup_head": head_problems}
        return 1 + head_problems

    by_path, by_id, collisions = {}, {}, []
    for row in rows:
        path = row["path"]
        if path in by_path:
            collisions.append(f"путь `{path}` записан дважды")
        by_path[path] = row
        if row["id"]:
            by_id.setdefault(row["id"], set()).add(path)
    for pid, paths in by_id.items():
        if len(paths) > 1:
            collisions.append(f"id {pid} → " + ", ".join(f"`{p}`" for p in sorted(paths)))
    disk_by_id: dict = {}
    for rel, page in pages.items():
        if page["id"]:
            disk_by_id.setdefault(page["id"], set()).add(rel)
    for pid, rels in disk_by_id.items():
        if len(rels) > 1:
            collisions.append(f"id {pid} на диске → " + ", ".join(f"`{p}`" for p in sorted(rels)))
    disk_ci: dict = {}
    for rel in pages:
        disk_ci.setdefault(rel.casefold(), []).append(rel)
    for rels in disk_ci.values():
        if len(rels) > 1:
            collisions.append("пути различаются только регистром: "
                              + ", ".join(f"`{p}`" for p in sorted(rels)))

    missing, moved, claimed = [], [], set()
    for path, row in sorted(by_path.items()):
        if path in pages:
            claimed.add(path)
            if row["id"] and pages[path]["id"] and row["id"] != pages[path]["id"]:
                collisions.append(f"`{path}`: id `{row['id']}` в журнале, `{pages[path]['id']}` в шапке")
            continue
        elsewhere = sorted(r for r in disk_by_id.get(row["id"], ()) if r not in claimed)
        if elsewhere:
            moved.append((row["id"], path, elsewhere[0]))
            claimed.add(elsewhere[0])
        else:
            missing.append((row["id"], path))
    orphans = sorted(rel for rel in pages if rel not in claimed)

    # Тот же путь, различающийся только регистром, — переименование на нечувствительной
    # к регистру файловой системе, а не потеря страницы.
    recase, disk_ci_orphan = [], {rel.casefold(): rel for rel in orphans}
    for pid, path in list(missing):
        hit = disk_ci_orphan.get(path.casefold())
        if hit:
            recase.append((pid, hit, path))
            missing.remove((pid, path))
            orphans.remove(hit)
            del disk_ci_orphan[path.casefold()]
    still_moved = []
    for pid, was, now in moved:
        if was.casefold() == now.casefold():
            recase.append((pid, now, was))
        else:
            still_moved.append((pid, was, now))
    moved = still_moved
    parent_problems = _site_parent_problems(pages, rows)

    age = days_since(state_date)
    out.append(f"- зарегистрировано записей: {len(rows)} (из них incomplete пропущено: "
               f"{len(rows_all) - len(rows)}) · страниц на диске: {len(pages)} · "
               f"незавершённых папок: {len(incomplete)}\n")
    out.append(f"- дата состояния: {state_date or '—'}"
               + (f" ({age} дн. назад)" if age is not None else "") + "\n")
    if bad:
        out.append(f"- строк состояния, которые не разобрались: **{bad}**\n")
    out.append(f"- MISSING: **{len(missing)}** · MOVED: **{len(moved)}** · ORPHAN: **{len(orphans)}** "
               f"· CASE: **{len(recase)}** · COLLISION: **{len(collisions)}** "
               f"· ПОСТОРОННИЕ: **{len(foreign)}** · PARENT: **{len(parent_problems)}**\n")
    out.append("\n")
    stats[src["id"]] = {"kind": "site", "path": root, "missing": len(missing),
                        "orphan": len(orphans), "moved": len(moved), "case": len(recase),
                        "collision": len(collisions), "foreign": len(foreign),
                        "parent": len(parent_problems), "pages": len(pages),
                        "state_date": state_date, "age_days": age, "dup_head": head_problems}

    problems = (len(missing) + len(orphans) + len(collisions) + len(moved) + len(recase)
                + len(foreign) + len(parent_problems) + bad + head_problems)
    if age is not None and age > stale_days:
        out.append(f"⚠️ STALE: журнал синка старше {stale_days} дней — "
                   f"запустите `{src['command'] or 'синк'}`.\n")
        problems += 1
    if missing:
        out.append(f"### MISSING — в журнале есть, на диске нет ({len(missing)})\n")
        for pid, path in missing[:40]:
            out.append(f"- {pid or '—'} · `{path}`")
        if len(missing) > 40:
            out.append(f"- … ещё {len(missing) - 40}")
        out.append("\n\n")
    if moved:
        out.append(f"### MOVED — страница найдена по id в другом месте ({len(moved)})\n")
        for pid, was, now in moved[:40]:
            out.append(f"- {pid}: журнал `{was}` → диск `{now}`")
        if len(moved) > 40:
            out.append(f"- … ещё {len(moved) - 40}")
        out.append("\n\n")
    if orphans:
        out.append(f"### ORPHAN — на диске есть, в журнале нет ({len(orphans)})\n")
        for rel in orphans[:40]:
            out.append(f"- `{rel}`")
        if len(orphans) > 40:
            out.append(f"- … ещё {len(orphans) - 40}")
        out.append("\n\n")
    if recase:
        out.append(f"### CASE — путь отличается только регистром ({len(recase)})\n")
        for pid, on_disk, in_state in recase[:20]:
            out.append(f"- {pid or '—'} · на диске `{on_disk}` · в журнале `{in_state}`")
        if len(recase) > 20:
            out.append(f"- … ещё {len(recase) - 20}")
        out.append("\n\n")
    if collisions:
        out.append(f"### COLLISION ({len(collisions)})\n")
        for line in collisions[:40]:
            out.append(f"- {line}")
        if len(collisions) > 40:
            out.append(f"- … ещё {len(collisions) - 40}")
        out.append("\n\n")
    if foreign:
        out.append(f"### ПОСТОРОННИЕ — файлы вне журнала и манифестов ({len(foreign)})\n")
        out.append("Shared `_files` и поднятые документы сиротами не считаются; всё остальное — "
                   "след прежних раскладок или чужих файлов. Убрать: `sync:web --prune`.\n")
        for rel in foreign[:20]:
            out.append(f"- `{rel}`")
        if len(foreign) > 20:
            out.append(f"- … ещё {len(foreign) - 20}")
        out.append("\n\n")
    if parent_problems:
        out.append(f"### PARENT — родитель не сходится с путём ({len(parent_problems)})\n")
        for line in parent_problems[:40]:
            out.append(f"- {line}")
        if len(parent_problems) > 40:
            out.append(f"- … ещё {len(parent_problems) - 40}")
        out.append("\n\n")
    return problems


AUDITORS = {"wiki": audit_wiki, "board": audit_board, "site": audit_site}


def drift_collect(only_trusted: bool) -> tuple:
    """→ (дрейф, без хеша, битые источники, всего проверено)."""
    drift, unstamped, broken, total = [], [], [], 0
    for path in walk_md(KB_ROOT, skip_service=True, skip_archive=True):
        try:
            text = open(path, encoding="utf-8", errors="ignore").read()
        except Exception:
            continue
        fm = frontmatter(text)
        # Сверяем каждый источник карточки: накопленная привязана к нескольким зеркалам,
        # и проверка только первого молча пропустила бы пропажу остальных.
        srcs = [s for s in card_sources(text)
                if s and not s.startswith("http") and "/" in s]
        status = (fm.get("status") or "").strip()
        if not srcs:
            continue
        src = srcs[0]
        if only_trusted and status not in TRUSTED:
            continue
        total += 1
        if not os.path.isfile(src):
            broken.append((path, src, status))
            continue
        actual = file_hash(src)
        recorded = (fm.get("source_hash") or "").strip()
        if not recorded:
            unstamped.append((path, src, actual, status))
        elif recorded != actual:
            drift.append((path, src, status, fm.get("owner", "—"), fm.get("verified", "—")))
    return drift, unstamped, broken, total


def stamp(unstamped: list, apply: bool) -> int:
    done = 0
    for path, _src, actual, _status in unstamped:
        text = open(path, encoding="utf-8").read()
        head, rest = split_frontmatter(text)
        if head is None:
            continue
        new = with_fields(text, {"source_hash": actual,
                                 "source_synced": TODAY.isoformat()})
        if apply:
            _done, why_not = try_write_card(path, new, op="header", old_text=text)
            if why_not:
                print(f"  ! отпечаток источника не записан в {path}: {why_not}", file=sys.stderr)
                continue
        done += 1
    return done




def drift_report(a) -> tuple:
    """Дрейф: источник изменился после того, как знание проверили.

    Инвариант 3: синк не перезаписывает проверенное — значит после каждого синка
    остаётся вопрос, какие `verified` карточки построены на страницах, которые с тех
    пор изменились. Сравнение хеша — механика; решение «перепроверить, заменить,
    признать несущественным» — человека.
    """
    drift, unstamped, broken, total = drift_collect(not a.all)
    scope = "все карточки" if a.all else "только verified"
    L = [f"# Дрейф источников — {TODAY.isoformat()}", "",
         f"Проверено карточек с источником: {total} ({scope})", "",
         f"- **дрейф** (источник изменился после сверки): **{len(drift)}**",
         f"- без `source_hash` (сравнивать не с чем): {len(unstamped)}",
         f"- битый `source` (файла нет): {len(broken)}", ""]

    if drift:
        L += ["## Дрейф — перепроверить\n",
              "Источник изменился, карточка осталась прежней. Решает владелец: перепроверить"
              " и обновить `verified`, заменить знание через `kb:supersede` или признать"
              " изменение несущественным (тогда `--stamp`).", "",
              "| Карточка | Статус | Владелец | Проверено | Источник |", "|---|---|---|---|---|"]
        for path, src, status, owner, ver in sorted(drift, key=lambda x: x[3]):
            L.append(f"| {os.path.basename(path)[:-3]} | {status} | {owner} | {ver} | {src[:70]} |")
        L.append("")
    if broken:
        L += [f"## Битые источники ({len(broken)})\n",
              "Страницы больше нет в зеркале: удалена, переименована или вне синкаемых корней.",
              "Перенацелить — `kit:remap-sources`; если исчезла совсем — деприкейтнуть карточку.", ""]
        for path, src, status in broken[:30]:
            L.append(f"- {os.path.basename(path)[:-3]} ({status}) → `{src}`")
        if len(broken) > 30:
            L.append(f"- … ещё {len(broken) - 30}")
        L.append("")
    if unstamped and not a.stamp:
        L += [f"## Без `source_hash` ({len(unstamped)})\n",
              "Дрейф у них не обнаружить. Зафиксировать текущее состояние: "
              "`sync:diff --stamp --apply` — но только после того, как карточки проверены.", ""]

    return "\n".join(L), drift, unstamped


def main() -> int:
    ap = argparse.ArgumentParser(description="Аудит целостности зеркал Sources/")
    ap.add_argument("--stale-days", type=int, default=14, help="через сколько дней синк считается протухшим")
    ap.add_argument("--report", metavar="PATH", help="сохранить отчёт в файл")
    ap.add_argument("--source", metavar="ID", action="append",
                    help="проверять только это зеркало (id из aurora.config.yaml → sources)")
    ap.add_argument("--json", action="store_true", help="машиночитаемый итог (для панели)")
    ap.add_argument("--drift", action="store_true",
                    help="дрейф: источник изменился после того, как знание проверили")
    ap.add_argument("--all", action="store_true",
                    help="дрейф по всем карточкам, а не только verified")
    ap.add_argument("--stamp", action="store_true",
                    help="проставить source_hash там, где его нет (с --apply)")
    ap.add_argument("--apply", action="store_true", help="записать (для --stamp)")
    ap.add_argument("--allow-dirty", action="store_true",
                    help="писать по незакоммиченному дереву (откат станет невозможным)")
    ap.add_argument("--confluence-only", action="store_true",
                    help="то же, что --source Confluence (оставлено для совместимости)")
    ap.add_argument("--jira-only", action="store_true",
                    help="то же, что --source JIRA (оставлено для совместимости)")
    a = ap.parse_args()

    if a.drift or a.stamp:
        blocked = project_web_recovery()
        if blocked:
            print(f"sync_audit: {WEB_RECOVERY_REQUIRED}: {blocked}", file=sys.stderr)
            return 2
        if not os.path.isdir(KB_ROOT):
            print(f"sync_audit: нет {KB_ROOT}/ — запускайте из корня проекта", file=sys.stderr)
            return 1
        text, drift, unstamped = drift_report(a)
        print(text)
        if a.report:
            os.makedirs(os.path.dirname(a.report) or ".", exist_ok=True)
            open(a.report, "w", encoding="utf-8").write(text + "\n")
            print(f"\nОтчёт: {a.report}")
        if a.stamp:
            if a.apply and not git_guard(KB_ROOT, a.allow_dirty, "простановка source_hash"):
                return 2
            n = stamp(unstamped, a.apply)
            print(f"\n{'✅ Проставлено' if a.apply else '(dry-run) К простановке'}: {n} карточек")
            if not a.apply:
                print("Повторите с --apply.")
        return 1 if drift else 0

    if not os.path.isdir("Sources"):
        print("sync_audit: нет папки Sources/ — запускайте из корня проекта", file=sys.stderr)
        return 1

    only = list(a.source or [])
    only += ["Confluence"] if a.confluence_only else []
    only += ["JIRA"] if a.jira_only else []
    sources = [s for s in R.instances() if not only or s["id"] in only]

    out = [f"# Аудит зеркал Sources/ — {TODAY.isoformat()}", ""]
    problems, stats = 0, {}
    if not sources:
        out.append("- подключённых зеркал нет: секция `sources:` в aurora.config.yaml пуста "
                   "или модули не установлены (`sources_registry.py`)\n")
    for src in sources:
        auditor = AUDITORS.get(src["kind"])
        if not auditor:
            out.append(f"## {src['id']} ({src['path']})\n")
            out.append(f"- модуль `{src['module']}` не установлен — правила проверки неизвестны, "
                       "зеркало пропущено\n")
            problems += 1
            continue
        problems += auditor(src, a.stale_days, out, stats)
        if src["kind"] != "site" and stats.get(src["id"], {}).get("status") != "recovery-required":
            # Дерево `site` уже проверил свои шапки одним обходом (`audit_site`), остальные
            # зеркала проверяются здесь: у них своего обхода с чтением шапок нет.
            problems += audit_heads(src, out, stats)

    if a.json:
        print(json.dumps({"problems": problems, "mirrors": stats}, ensure_ascii=False))
        return 1 if problems else 0

    out += ["## Что делать", "",
            "- MISSING → досинхронизировать страницы/задачи (синк по page_id/ключу);",
            "- ORPHAN → либо страница переименована/удалена в источнике (тогда удалить зеркало",
            "  и проверить карточки, чьи `source` на неё ссылались), либо синк не записал состояние;",
            "- MOVED → перезаписать состояние синка (файл на месте, запись устарела);",
            "- CASE → повторить синк: с 1.17.2 он сам выправляет регистр папок;",
            "- COLLISION → страницы с именами, различающимися только регистром/гомоглифами:",
            "  переименовать зеркало и прогнать `kb_fix.py --links`;",
            "- ШАПКА С ПОВТОРОМ ПОЛЯ ИЛИ ПОДЛОГОМ → файл записан до правки заголовков: обычный синк держит",
            "  неизменную страницу из кэша (до недели), поэтому перезапишите её `sync:web --force`",
            "  (у остальных зеркал — `--force` своей команды) или дождитесь недельного обновления.", ""]
    report = "\n".join(out)
    print(report)
    if a.report:
        os.makedirs(os.path.dirname(a.report) or ".", exist_ok=True)
        with open(a.report, "w", encoding="utf-8") as f:
            f.write(report + "\n")
        print(f"Отчёт: {a.report}")
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(run_script(main))

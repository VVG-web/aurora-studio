#!/usr/bin/env python3
"""aurora_cockpit.py — локальный сервер панели управления Aurora.

  python3 cockpit/aurora_cockpit.py            # поднять и открыть в браузере
  python3 cockpit/aurora_cockpit.py --port 8787 --roots ~/work ~/projects

Панель — один self-contained HTML (оболочка `cockpit/ui/index.html`, к ней на лету подставляются
`panel.css` и `panel.js`), сервер — только стандартная
библиотека: контур закрытый, ставить в него нечего.

Что делает сервер и чего не делает:

* находит проекты Авроры (файл `aurora.config.yaml`) в заданных корнях;
* запускает команды движка **из реестра `commands.txt`** — произвольную строку выполнить
  нельзя, аргументы уходят списком, без оболочки;
* слушает только петлевой интерфейс и требует токен сессии: браузер получает его в обмен
  на одноразовый код из адреса, который печатается при старте (`/?c=<код>`), и держит в
  памяти страницы; на каждый запрос токен идёт заголовком, а не строкой адреса;
* флаг `--apply` не подставляет сам: его присылает интерфейс после подтверждения человеком;
* секретов не касается — про токены синка знает только «заполнено» или «пусто».
"""
from __future__ import annotations

import argparse
import base64
import codecs
import functools
import getpass
import hashlib
import hmac
import importlib.util
import json
import os
import platform
import re
import secrets
import shutil
import signal
import stat
import subprocess
import tempfile
import sys
for _s in (sys.stdin, sys.stdout, sys.stderr):
    # Windows: консоль и труба в cp1251/cp866 падают на эмодзи и «—» (UnicodeEncodeError)
    # и портят протокол MCP; движок говорит по-русски и пишет UTF-8 везде.
    try:
        _s.reconfigure(encoding="utf-8", errors="replace")
    except (AttributeError, ValueError, OSError):
        pass
from datetime import datetime, timezone
from pathlib import Path
import threading
import time
import traceback
import urllib.request
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, parse_qsl, quote, urlparse

KIT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
UI = os.path.join(KIT, "cockpit", "ui", "index.html")
sys.path.insert(0, os.path.join(KIT, "scripts"))
from project_storage import path as storage_path  # noqa: E402
from project_tree import ProjectTree, lexical_root  # noqa: E402
import storage_migration_status as local_storage  # noqa: E402
# путь до scripts добавлен выше
from aurora_common import (CODE_DIR, ENGINE_DIRS, attachment_answers_problem, child_env, confluence_block,  # noqa: E402
                           engine_dir, head_value,
                           ext_api_problem, ext_behind, ext_safe_relpath, is_folder_guide, kit_mcp_permission, load_manifest, local_view, mtime_stamp,
                           personal_kit_file, python_executable, real_inside, real_rel, replace_file, same_origin, utc_slug, utc_stamp,
                           write_text_atomic, yaml_scalar, yaml_word)
from aurora_common import (MCP_MASK, MCP_ROLES, MCP_SECRET_MAPS,  # noqa: E402, F401
                           MCP_SAFE_DENY_COMMANDS, confirmation_digest, kit_mcp_mode,
                           mcp_check, mcp_command_verdict, mcp_mask_args, mcp_masked,
                           mcp_route_verdict)
import run_summary as RS                         # noqa: E402 — итог прогона, один на движок
import request_context as RC                     # noqa: E402 — граница секретов и служебного, одна на движок
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import cron as CRON                              # noqa: E402 — расписание: раздел «Cron»
import route_runner as RR                        # noqa: E402 — маршрут: кнопка, расписание, терминал
import task_scheduler as TS                      # noqa: E402 — ресурсы, очередь и параллельные задачи
import watchdog as WD                             # noqa: E402 — сторож зависших после обрыва связи шагов
import net_observe as NO                          # noqa: E402 — снимки сети и VPN вокруг прогонов
import timing as T                               # noqa: E402 — работа и ожидание из снимков
import kb_updated as KBU                          # noqa: E402 — дата обновления базы (1.168.0)
import git_sync as GS                            # noqa: E402 — Git проекта: настройка, состояние
import git_auto as GITA                          # noqa: E402 — автоматика Git: события и тик
import bots as BOTS                              # noqa: E402 — боты проектов: раздел «Боты»
import path_budget as PB                         # noqa: E402 — длина путей на Windows, macOS и Linux
import mcp_tokens as MT                          # noqa: E402 — реестр токенов MCP
import aurora_guard as G                         # noqa: E402 — вход, права, пределы частоты, аудит
import aurora_setup as AS                        # noqa: E402 — настройка проекта: чтение, редакция web seed

# Токен сессии. Страница его не получает «просто так»: он выдаётся в обмен на одноразовый
# код (`issue_launch_code`), а дальше идёт заголовком `X-Aurora-Token`. Переданный новому
# процессу при перезапуске «из панели» сохраняется: иначе открытая вкладка после нажатия
# кнопки перестала бы работать. Знает его тот же, кто и просил перезапуск; при любом другом
# запуске токен новый, и прежние вкладки получают просьбу обновить страницу.
TOKEN = os.environ.pop("AURORA_COCKPIT_TOKEN", "") or secrets.token_urlsafe(24)
# Когда запустился этот процесс. Обновление кита правит файлы на диске, а работающая
# панель продолжает жить прежним кодом: страница отдаётся свежая, а сервер — старый, и
# новая страница начинает просить у него то, чего он ещё не умеет. Сравнить время старта
# с временем правки своего же файла — единственный честный способ это заметить.
STARTED = time.time()
# Каким кодом поднят этот процесс. Снимок делается на импорте — именно поэтому он честен:
# кит могли обновить уже после старта, и тогда работающая панель остаётся вчерашней.
# Метка входит в ключ кэша реестра: без неё старый процесс пишет свой (неполный) реестр
# под тем же ключом, что считает новый код, и панель теряет команды до смены версии.
ENGINE = os.path.getmtime(os.path.abspath(__file__))
JOBS: dict = {}
JOBS_LOCK = threading.Lock()
KEEP_DONE_JOBS = 40      # законченные задания, которые ещё можно открыть в консоли
TASKS = TS.TaskScheduler(store_path=None if os.environ.get("AURORA_TESTS_ISOLATED") else
                         os.path.join(os.path.expanduser("~"), ".aurora", "task-queue.json"))

# Кэш состояния раздела «Код»: полный расчёт `code_state` (обход клонов, языки, индекс,
# артефакты) занимает минуты на большом репозитории. Первый запрос отдаёт форму сразу,
# считает фоновый поток и кладёт результат сюда. Панель опрашивает `/api/code`, пока
# `loading` не сменится на готовое состояние.
_CODE_STATE_CACHE: dict = {}          # {project: {"state": dict, "at": float}}
_CODE_STATE_LOCK = threading.Lock()
_CODE_STATE_TTL = 300.0               # 5 минут — свежесть кэша
_CODE_STATE_BUSY: dict = {}           # {project: True} — фоновый расчёт идёт
_CODE_STATE_GEN: dict = {}            # {project: int} — правка формы отменяет старый фоновый расчёт


def trim_jobs(keep: int = KEEP_DONE_JOBS) -> int:
    """Забыть самые старые законченные задания сверх `keep`. → сколько забыто.

    Каждое задание держит до четырёх тысяч строк вывода и процесс; законченные нигде не
    снимались, и панель, открытая неделями, росла с каждым запуском. Идущие не трогаются.
    Вызывать под `JOBS_LOCK`.
    """
    done = sorted((j for j in JOBS.values() if j["done"]), key=lambda j: j.get("finished", 0))
    for j in done[:max(0, len(done) - keep)]:
        JOBS.pop(j["id"], None)
    return max(0, len(done) - keep)


# Вывод задания в памяти: функции чистые и живут в route_runner — их зовут и панель, и
# исполнитель маршрута, и тестовый двойник панели, а новый атрибут `ck` двойнику не нужен.
JOB_KEEP_LINES = RR.JOB_KEEP_LINES
job_push = RR.job_push
job_slice = RR.job_slice


CACHE: dict = {}
REGISTRY_CACHE = os.path.join(KIT, "cockpit", ".registry-cache.json")

# Документы, которые панель имеет право показать. Всё остальное читать нельзя:
# сервер живёт в репозитории с рабочими данными.
DOC_ROOTS = ("docs", "skills/aurora-vault", "CHANGELOG.md", "commands.txt", "README.md")


# ------------------------------------------------------------------- скины

SKINS_DIR = os.path.join(KIT, "cockpit", "skins")
MODULES_DIR = os.path.join(KIT, "cockpit", "modules")
PROFILES_DIR = os.path.join(KIT, "cockpit", "profiles")       # пресеты ролей кита (BL-ARC-04)
# Выбор профиля на этой машине; `AURORA_PROFILE_FILE` — другой путь (так прогон тестов не видит выбор владельца).
PROFILE_FILE = os.environ.get("AURORA_PROFILE_FILE") or os.path.join(KIT, "local", "profile.json")
# Возможности под фиче-флагом: файл на машине (не в git проекта), `{"profiles": true}`. Включает и
# выключает раздел «Разработка»; `AURORA_FEATURES_FILE` — другой путь (так прогон тестов не видит флаги владельца).
FEATURES_FILE = os.environ.get("AURORA_FEATURES_FILE") or os.path.join(KIT, "local", "features.json")
FEATURES = ("profiles",)        # известные флаги: роли для профилей рабочего места (BL-ARC-04)
# Разделы, которые профиль скрыть не может: «Разработка» держит выключатель ролей, «О проекте» открывает
# «Разработку» (семь нажатий). Спрячь их роль — человек не вернул бы профиль «all». Мостик и «Настройка»
# встроены в ядро и профилю не подчиняются вовсе.
PROFILE_KEEPS = ("dev", "about")


def skins() -> list:
    """Оформление вынесено в файлы: положил свой .css в cockpit/skins/ — он в списке.

    Имя, описание и версия берутся из шапки самого файла (`/* name: … for: … api: … about: … */`),
    чтобы добавление скина не требовало править ни сервер, ни панель.

    `for:` — версия ядра, под которую скин собран. Скин красит то, чего в панели могло
    ещё не быть: новый элемент выйдет в цветах по умолчанию, и понять это по внешнему
    виду нельзя. Если версия не объявлена, считаем скин сегодняшним — так ведут себя
    все скины, написанные до появления поля. Отставание (`behind`) считает общая
    `ext_behind`, та же, что у разделов панели.

    `api:` — версия API расширений (конверт манифеста, BL-ARC-44), по умолчанию 1: старые
    скины без поля читаются как v1. Проверяет её то же правило, что и манифесты
    (`aurora_common.ext_api_problem`): число не целое или из будущего — скин не подключается,
    в ответе `{id, error}`. Так же отвечает файл, который не читается или не UTF-8: один
    плохой скин не роняет список остальных. Не UTF-8 считается только шапка (первые ~2000 знаков).
    """
    out = []
    if not os.path.isdir(SKINS_DIR):
        return out
    for f in sorted(os.listdir(SKINS_DIR)):
        if not f.endswith(".css"):
            continue
        try:
            with open(os.path.join(SKINS_DIR, f), "rb") as fh:
                raw = fh.read(4000)
        except OSError as e:
            out.append({"id": f[:-4], "error": "skin «%s»: файл не читается (%s) — пропущен" % (f[:-4], e)})
            continue
        # Шапка — первые ~2000 знаков: разбираем только её. Посторонний байт не в UTF-8 дальше
        # шапки (комментарий в cp1251 из Windows-редактора) скин не ломает — его CSS отдаёт
        # `skin_css` с errors=ignore; нечитаемой считается сама шапка. Хвост, оборванный на
        # середине знака, — не ошибка кодировки.
        head = codecs.getincrementaldecoder("utf-8")("replace").decode(raw)[:2000]
        end = head.find("*/")
        if "\ufffd" in (head if end < 0 else head[:end]):
            out.append({"id": f[:-4], "error": "skin «%s»: файл не в кодировке UTF-8 — пропущен" % f[:-4]})
            continue
        api = (re.search(r"^[ \t]*(?:/\*)?[ \t]*api:[ \t]*(\S+)", head, re.M) or [None, "1"])[1]
        bad = ext_api_problem(int(api) if api.isdecimal() else api, "skin «%s»" % f[:-4], "api")
        if bad:
            out.append({"id": f[:-4], "error": bad})
            continue
        name = (re.search(r"name:\s*(.+)", head) or [None, f[:-4]])[1].strip()
        about = (re.search(r"about:\s*([\s\S]*?)\*/", head) or [None, ""])[1]
        about = " ".join(x.strip() for x in about.splitlines() if x.strip())
        ver = (re.search(r"for:\s*([0-9][0-9.]*)", head) or [None, kit_version()])[1].strip()
        out.append({"id": f[:-4], "name": name, "about": about, "for": ver, "api": int(api),
                    "behind": ext_behind(ver, kit_version())})
    return out


def skin_css(skin_id: str) -> str:
    """Только файлы из cockpit/skins и только .css — путь снаружи не принимается."""
    name = os.path.basename(skin_id) + ".css"
    path = os.path.join(SKINS_DIR, name)
    return read_text(path, limit=200_000) if os.path.isfile(path) else ""


# ------------------------------------------------------------------- модули панели

# Порядок групп в меню. Группа, которой нет в списке, уезжает в конец: манифест с
# опечаткой не должен прятать раздел, он должен быть заметен.
MODULE_GROUPS = ("machine", "project", "engine")
MODULE_FILES = {".html": "text/html", ".js": "text/javascript",
                ".css": "text/css", ".json": "application/json",
                ".svg": "image/svg+xml"}


def modules() -> list:
    """Разделы панели, подключаемые папкой, — тем же приёмом, что и скины.

    Папка с `module.json` в `cockpit/modules/` появляется в меню сама: ни сервер, ни
    разметку панели править не нужно. Манифест объявляет имя (на каждом языке), группу
    меню, порядок, нужен ли разделу выбранный проект и какие команды движка он зовёт —
    последнее нужно, чтобы по реестру было видно, кто чем пользуется.

    Манифест читает общий загрузчик (`aurora_common.load_manifest`, вид `module`, режим
    «мягкий»). Битый или чужой манифест не роняет панель — по тяжести двух видов:
    - обязательное нарушено (не JSON, id не совпал с папкой, нет имени на языке по
      умолчанию, `api_version` из будущего): раздел не поднимается, в ответе `{id, error}`,
      панель покажет причину строкой, а не пустым меню;
    - необязательное поле не того типа или группа с опечаткой: раздел поднимается с умолчанием
      этого поля, а причина лежит в `warn` — раздел не должен пропадать из-за лишней запятой.

    Профиль рабочего места (`active_profile`) с полем `modules` помечает `hidden: true` каждый
    раздел вне списка: панель не кладёт его в меню и не монтирует. Это видимость, а не права —
    файлы раздела по-прежнему отдаются. Профиль «all» и профиль без `modules` скрывают ничего;
    запись с `error` не скрывается: поломку должно быть видно.
    """
    out = []
    if not os.path.isdir(MODULES_DIR):
        return out
    shown = active_profile().get("modules")     # None — «видно всё»
    for name in sorted(os.listdir(MODULES_DIR)):
        man = os.path.join(MODULES_DIR, name, "module.json")
        if not os.path.isfile(man):
            continue
        m, rep = load_manifest(man, "module", lenient=True)
        if m is None:
            out.append({"id": name, "error": (rep or ["манифест не принят"])[0]})
            continue
        if m.get("id") != name:
            out.append({"id": name, "error": "в манифесте другой id — папка и id обязаны совпадать"})
            continue
        title = m.get("name")
        if not isinstance(title, dict) or not title.get(DEFAULT_LANG):
            out.append({"id": name, "error": "нет имени раздела на языке по умолчанию"})
            continue
        warn = list(rep)
        group = m.get("group", "project")
        if group not in MODULE_GROUPS:
            warn.append("module «%s»: группа «%s» неизвестна — раздел показан в группе project"
                        % (name, group))
            group = "project"
        try:
            order = int(m.get("order") or 100)
        except (ValueError, OverflowError):      # NaN и бесконечность из JSON
            warn.append("module «%s»: order — не конечное число — взято 100" % name)
            order = 100
        ver = str(m.get("for") or kit_version())
        item = {
            "id": name,
            "name": title,
            "group": group,
            "order": order,
            "needs": [x for x in (m.get("needs") or []) if x in ("project", "kit")],
            "commands": [x for x in (m.get("commands") or []) if isinstance(x, str)],
            "for": ver,
            "behind": ext_behind(ver, kit_version()),
            "about": m.get("about", {}),
            # Раздел в разработке: в меню только вместе с «Разработкой» (семь нажатий на
            # «О проекте»).
            "dev": m.get("dev") is True,
            # Свой значок в меню — `icon.svg` в папке раздела; нет файла — панель рисует букву.
            "icon": bool(module_file(name, "icon.svg")),
        }
        if shown is not None and name not in shown and name not in PROFILE_KEEPS:
            item["hidden"] = True
        if warn:
            item["warn"] = warn
        out.append(item)
    out.sort(key=lambda m: (MODULE_GROUPS.index(m.get("group", "project"))
                            if m.get("group") in MODULE_GROUPS else len(MODULE_GROUPS),
                            m.get("order", 100), m["id"]))
    return out


def module_file(mod_id: str, rel: str) -> str:
    """Файл внутри папки модуля. Путь наружу не принимается — как у скинов и вендора."""
    base = inside(MODULES_DIR, os.path.basename(mod_id or ""))
    if not base or not os.path.isdir(base):
        return ""
    full = inside(base, rel)
    ext = os.path.splitext(full)[1].lower() if full else ""
    return full if full and ext in MODULE_FILES and os.path.isfile(full) else ""


def module_strings(mod_id: str, lang: str) -> dict:
    """Строки модуля на одном языке. Нет файла — пусто, это не ошибка."""
    path = module_file(mod_id, os.path.join("i18n", os.path.basename(lang) + ".json"))
    if not path:
        return {}
    try:
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
    except (OSError, ValueError):
        return {}
    return {k: v for k, v in data.items() if isinstance(v, str) and not k.startswith("_")}



# ------------------------------------------------------------------ файлы проекта

VENDOR_DIR = os.path.join(KIT, "cockpit", "vendor")
I18N_DIR = os.path.join(KIT, "cockpit", "i18n")

# Что редактор открывает как текст. Всё остальное — «откройте системным приложением»:
# показать .drawio или .png внутри редактора мы не можем, а притворяться, что можем,
# хуже отказа — человек решит, что файл пустой.
TEXT_EXT = {".md", ".txt", ".yaml", ".yml", ".json", ".csv", ".py", ".sh", ".js", ".css",
            ".html", ".xml", ".ini", ".cfg", ".toml", ".sql",
            # 1.165.0: схемы mermaid, журналы и JSON построчно — с видом справа в редакторе
            ".mmd", ".mermaid", ".log", ".jsonl"}
# Файлы без расширения открываются по имени, а не «любой без расширения»: пустое расширение
# в TEXT_EXT пускало в редактор и `.env`, и `id_ed25519`, и любой двоичный файл без точки.
TEXT_NAMES = {"makefile", "dockerfile", "readme", "license", "licence", "changelog",
              "procfile", "codeowners", ".gitignore", ".gitattributes", ".editorconfig",
              "version", "notice", "authors", "contributors", "copying", "jenkinsfile",
              "gemfile", "rakefile", "vagrantfile", "brewfile", "justfile",
              ".dockerignore", ".nvmrc", ".prettierrc", ".eslintrc", ".npmignore",
              ".python-version", ".node-version", ".ruby-version", ".tool-versions"}
MAX_EDIT = 2_000_000          # потолок на файл: больше — это не документ, а выгрузка

# Только для чтения. Список тот же, что в инвариантах скилла, и это не совпадение:
# редактор — ещё одно место, где инвариант может быть нарушен мышью.
READONLY = (
    ("Deliverables/released", "поставленное неизменяемо: released — то, что уже отдано"),
    ("Raw/contract", "доказательная часть: подписанный документ не правят"),
    ("Raw/meetings", "доказательная часть: протокол не правят задним числом"),
    ("Raw/laws", "доказательная часть: закон не правят"),
    ("Raw/customer", "доказательная часть: письмо заказчика не правят"),
    ("Raw/brd", "доказательная часть: согласованные бизнес-требования не правят задним числом — новая версия кладётся рядом"),
    ("Raw/srs", "доказательная часть: согласованную спецификацию не правят задним числом — новая версия кладётся рядом"),
    ("Raw/Extracted", "машинные транскрипты вложений: правка не переживёт повторную конвертацию — правьте оригинал"),
    ("Sources", "зеркало внешней системы: правку сотрёт следующий синк"),
    ("Code", "клон репозитория кода: правку сотрёт следующая синхронизация — код правят в его репозитории"),
)
# База знаний выводится из источников — правится корректировкой, а не руками. Кроме правил базы
# в `meta/`. Решения, вопросы и рукописные справочники пишет человек, но в `Raw/decisions|questions|reference`:
# в базе от них остаётся зеркало, которое строит движок (`kb:record`), и правка зеркала пропала бы при следующей сборке.
KB_WRITABLE = ("AuroraKnowledgeDB/meta",)
# Разделы записей. Зеркало (`built: machine`, источник — мастер-файл в `Raw/…`) правят в мастере; рукописная карточка
# без зеркальной метки, пока её не перенесли (`kb:record --migrate`), правится на месте, чтобы не остановить работу.
MIRROR_FOLDERS = ("AuroraKnowledgeDB/Decisions", "AuroraKnowledgeDB/Questions", "AuroraKnowledgeDB/Reference")
RECORD_HOMES = ("Raw/decisions", "Raw/questions", "Raw/reference")


def inside(root: str, path: str) -> str:
    """Абсолютный путь внутри проекта — или пусто.

    Символические ссылки разрешаем ДО сравнения: `Artifacts/ac/../../../../etc/passwd`
    отсекается очевидно, а ссылка наружу — нет, и именно она опаснее.
    """
    return real_inside(root, path)


def is_text_file(name: str) -> bool:
    """Открывается ли файл в редакторе как текст: по расширению или по известному имени."""
    low = os.path.basename(name or "").lower()
    return os.path.splitext(low)[1] in TEXT_EXT or low in TEXT_NAMES


def norm_rel(rel: str) -> str:
    """Путь от корня проекта в том виде, в каком его увидит `inside`: без `./`, `a/../`,
    ведущего слэша и с прямыми слэшами.

    Охрана «только для чтения» сверяла приставку с тем, что прислал браузер, а `inside`
    нормализовал путь уже после: `./Sources/x.md` и `Artifacts/../Sources/x.md` проходили
    охрану и записывались в источники.
    """
    rel = os.path.normpath((rel or "").replace("\\", "/").lstrip("/")).replace("\\", "/")
    return "" if rel == "." else rel


def record_master(text: str) -> str:
    """Мастер-файл записи, зеркалом которого служит карточка: путь из `sources` в `Raw/decisions|questions|reference`.
    Пусто — карточка не зеркало записи (рукописная или выведенная из прочих источников)."""
    if not re.search(r"^built:\s*machine\s*$", text or "", re.M):
        return ""
    from aurora_common import card_sources
    for src in card_sources(text or ""):
        low = src.replace("\\", "/")
        if any(low.startswith(h + "/") for h in RECORD_HOMES):
            return low
    return ""


DOCUMENTS_FOLDER = "AuroraKnowledgeDB/Documents"


def document_source(text: str) -> str:
    """Источник единицы цитируемого документа (`sources` в шапке): путь в `Raw/`; пусто — текста нет или источника не названо."""
    if not (text or "").strip():
        return ""
    from aurora_common import card_sources
    return next((s.replace("\\", "/") for s in card_sources(text) if s.replace("\\", "/").startswith("Raw/")), "")


def why_readonly(rel: str, text: str = "") -> str:
    """Почему этот файл нельзя править — словами, а не флагом.

    Пустая строка значит «правится». Причина нужна в заголовке страницы: запрет без
    объяснения человек обходит через системный проводник, и мы теряем и запрет, и след.
    """
    rel = norm_rel(rel)
    low = rel.lower()          # macOS и Windows различают регистр не всегда: `sources/` — тоже источники
    # Снимок, выпуск и архив — доказательство, а не исходник: правится исходник, а версия
    # замораживается заново. Виды артефактов динамические, поэтому проверяется папка, а не
    # перечень видов: `Deliverables/work` — рабочая папка и остаётся правимой.
    if low.startswith("deliverables/"):
        if low == "deliverables/work" or low.startswith("deliverables/work/"):
            pass
        else:
            return ("снимок или выпуск: это доказательство, а не исходник. "
                    "Правьте исходник и замораживайте новую версию")
    for prefix, why in READONLY:
        if low == prefix.lower() or low.startswith(prefix.lower() + "/"):
            return why
    if low.startswith("auroraknowledgedb/"):
        if any(low.startswith(w.lower() + "/") or low == w.lower() for w in KB_WRITABLE):
            return ""
        if low.startswith(DOCUMENTS_FOLDER.lower() + "/"):
            # единица закона или контракта (`kb:cite`): правка пропала бы при пересборке, а исправление человека к ней не применяется
            source = document_source(text)
            if source:
                return f"единица цитируемого документа: закон и контракт не правят — ошибку исправляют в самом источнике {source}, а `kb:cite` обновит единицу"
            return "единица цитируемого документа: закон и контракт не правят — ошибку исправляют в самом источнике в Raw/, а `kb:cite` обновит единицу"
        folder = next((m for m in MIRROR_FOLDERS if low.startswith(m.lower() + "/")), "")
        if folder:
            master = record_master(text)
            if master:
                return (f"зеркало записи: правьте мастер-файл {master} — иначе следующая сборка сотрёт правку")
            # рукописная карточка записи до переноса в `Raw/`: правится на месте. Текста нет (дерево файлов, путь без
            # чтения) — решения и вопросы правимы, как были; справочник закрыт, как был.
            if (text or "").strip():
                if not re.search(r"^built:\s*machine\s*$", text, re.M):
                    return ""
            elif not folder.endswith("/Reference"):
                return ""
        return ("карточка выведена из источников: правится корректирующим артефактом, "
                "а не здесь — иначе следующая сборка сотрёт правку")
    if re.search(r"^kind:\s*document\s*$", text or "", re.M):
        return "тип document: тело переносится дословно и не переписывается никем"
    return ""


# Папки инструментов и движка у корня проекта: `.git` закрыт и на любой глубине (в `RC`), а
# эти — только у корня, внутри них служебное всё, не только секретные имена. Папки движка берём
# у `aurora_common`, а не переписываем: переименуют там — граница не разойдётся.
SERVICE_DIRS = (".git", ".claude") + tuple(ENGINE_DIRS)


def why_service(rel: str) -> str:
    """Почему файл не открывается и не пишется в редакторе совсем: секрет или служебное.

    Пустая строка — можно. Мерка чтения проекта (`request_context.secret_kind` без `strict`):
    `.env*`, ключи, `local/mcp.json`, `.git/` закрыты, а карточка `Credentials.md` в
    глоссарии открывается. Сверху — папки движка и инструментов у корня. В дереве такой файл
    остаётся виден, но не как текст.
    """
    rel = norm_rel(rel)
    if not rel or rel == ".." or rel.startswith("../"):
        return ""
    if rel.split("/", 1)[0].lower() in SERVICE_DIRS:
        return "служебная папка движка и инструментов: в редакторе не открывается"
    kind = RC.secret_kind(rel, strict=False)
    if kind == "secret":
        return "файл с доступами (токены, ключи): в редакторе не открывается и не пишется"
    if kind:
        return "служебное хранилище движка: в редакторе не открывается"
    return ""


def why_service_real(project: str, rel: str, full: str) -> str:
    """`why_service` и по присланному пути, и по реальному: ссылка с обычным именем на `.env`
    не обход. `full` — уже разрешённый `inside`."""
    return why_service(rel) or why_service(real_rel(project, full))


def why_readonly_real(project: str, rel: str, full: str, text: str = "") -> str:
    """`why_readonly` и по присланному пути, и по реальному (`full` — уже разрешённый `inside`).

    Ссылка в разрешённой папке (`Artifacts/x.md` -> `Sources/a.md`) не должна быть обходом:
    запрет смотрит туда, куда запись попадёт на самом деле. Первой называется причина
    присланного пути — человек видел именно его.
    """
    return (why_readonly(rel, text)
            or why_readonly(real_rel(project, full), text))


FILES_LIMIT = 20000     # строк дерева в ответе: на живых проектах 2–4,5 тыс. файлов


def lifecycle_applicable(rel: str, kinds: dict) -> bool:
    """Открывается ли у файла карточка жизненного цикла: только путь и виды, без чтения файла.

    Карточка — у исходников (`Artifacts/<вид>/*.md`, `Deliverables/work/**`) и у доказательств
    (`Deliverables/<вид|released|_archive>/*.md|*.docx`). `README.md` любой папки — проводник,
    а не документ; `Deliverables/work2/...` — не вид. Список видов динамический (`read_kinds`),
    поэтому `deliverable` остаётся legacy-видом для старого `Deliverables/work` без вида.
    """
    nr = norm_rel(rel).replace("\\", "/")
    parts = nr.split("/")
    if not nr or parts[0].casefold() not in ("artifacts", "deliverables"):
        return False
    if parts[-1].casefold() == "readme.md":
        return False
    known = {str(k).casefold() for k in kinds}
    kind = parts[1].casefold() if len(parts) > 1 else ""
    if parts[0].casefold() == "artifacts":
        return (len(parts) >= 3 and kind in known
                and parts[-1].casefold().endswith(".md"))
    if len(parts) < 3:
        return False
    suffix = parts[-1].casefold().rsplit(".", 1)[-1]
    if suffix not in ("md", "docx"):
        return False
    if kind in ("work", "released", "_archive"):
        return True
    return kind in known or kind == "deliverable"


def file_tree(project: str, limit: int = FILES_LIMIT) -> dict:
    """Дерево проекта как есть, с пометками. Скрывать нечего: проводник, который что-то
    прячет, заставляет лезть в системный — а мы ровно от этого и уходим.

    Файлы считаются все, даже когда строк в ответе меньше: счётчик у раздела — это число
    файлов проекта, а не длина списка. До 1.130.0 обход обрывался на 4000-м файле, и у
    проектов на 4 014 и 4 449 файлов счётчик стоял на 4000, а хвост дерева не было видно.
    """
    root = os.path.realpath(project)
    # Виды читаются один раз на дерево: от них зависит, открывается ли карточка жизненного цикла.
    try:
        kinds = AG_KINDS.read_kinds(project) or {}
    except OSError:
        kinds = {}
    # Папки инструментов в дереве проекта не нужны: `.claude`, `.ruff_cache`,
    # `.playwright-mcp` — чужой кэш, он и в git не едет. Отсеивали только файлы с точки
    # и `.git*`, и в живом проекте набралось 22 файла чужого мусора среди двух тысяч
    # карточек.
    skip = {"__pycache__", "node_modules", ".DS_Store"}
    rows, cut, total = [], False, 0
    for cur, dirs, files in os.walk(root):
        dirs[:] = sorted(d for d in dirs if d not in skip and not d.startswith("."))
        rel_dir = os.path.relpath(cur, root).replace("\\", "/")
        if rel_dir == ".":
            rel_dir = ""
        # Клоны репозиториев кода (`Code/<имя>/`) в дерево не разворачиваются: один клон — десятки тысяч файлов,
        # и они съели бы предел строк ответа. Видны описание папки и сами репозитории — в разделе «Код».
        if rel_dir.casefold() == CODE_DIR.casefold():
            dirs[:] = []
        for name in sorted(files):
            if name in skip or name.startswith("."):
                continue
            rel = f"{rel_dir}/{name}" if rel_dir else name
            total += 1
            if len(rows) >= limit:
                cut = True
                continue
            path = os.path.join(cur, name)
            try:
                size = os.path.getsize(path)
            except OSError:
                size = 0
            # ссылка с обычным именем на секрет — не текст: смотрим туда, куда она ведёт
            svc = (why_service_real(project, rel, path) if os.path.islink(path)
                   else why_service(rel))
            # зеркало записи видно в дереве закрытым: для этого читается начало файла (только разделы записей)
            head = (read_text(path, limit=4000) if name.endswith(".md") and not svc
                    and rel.lower().startswith(tuple(m.lower() + "/" for m in MIRROR_FOLDERS)) else "")
            rows.append({"path": rel, "dir": rel_dir, "name": name, "size": size,
                         "text": is_text_file(name) and size <= MAX_EDIT and not svc,
                         # ссылка из `Artifacts/` на снимок закрыта так же, как снимок: сверяем реальный путь
                         "readonly": why_readonly_real(project, rel, path, head),
                         "applicable": lifecycle_applicable(rel, kinds)})
    return {"root": root, "files": rows, "truncated": cut, "count": len(rows), "total": total,
            "recent": recent(project), "create_dirs": create_dirs(project)}


# ---------------------------------------------------- окно выбора пути: «Выбор вместо ввода»
#
# Браузер абсолютного пути из системного окна не отдаёт, поэтому окно выбора своё, в панели, а список папок и файлов
# одного уровня — отсюда. Только чтение: имена, вид и размер, ни байта содержимого. Проект — пути от его корня, граница
# та же, что у «Файлов» (`inside` и `why_service_real`): выход за корень и ссылка наружу — отказ, служебное и файлы
# с доступами не показываются вовсе. Машина — абсолютные пути: корни поиска проектов, папка клона, SSH-ключ.

FS_LIST_LIMIT = 3000      # строк одного уровня: окно — не проводник, тысячи имён в нём ищут фильтром
FS_REFUSE = {"outside": 403, "service": 403, "denied": 403, "missing": 404, "scope": 400, "not_dir": 400}


def fs_machine_roots(system: str = "", exists=os.path.isdir) -> list:
    """Откуда начинать на машине: домашняя папка; на Windows — диски, на macOS — тома (`/Volumes`), на прочих — `/`.

    `system` и `exists` подставляет проверка: ветка Windows должна вызываться и на другой машине без вреда."""
    system = system or platform.system()
    out = [{"path": os.path.expanduser("~"), "name": "~", "kind": "home"}]
    if system == "Windows":
        for letter in "ABCDEFGHIJKLMNOPQRSTUVWXYZ":
            drive = letter + ":\\"
            if exists(drive):
                out.append({"path": drive, "name": letter + ":", "kind": "drive"})
        return out
    out.append({"path": "/", "name": "/", "kind": "root"})
    if system == "Darwin" and exists("/Volumes"):
        try:
            names = sorted(os.listdir("/Volumes"), key=str.casefold)
        except OSError:
            names = []
        out += [{"path": "/Volumes/" + n, "name": n, "kind": "volume"} for n in names if not n.startswith(".")]
    return out


def _fs_hidden(name: str, st) -> bool:
    """Скрытое имя: с точки (POSIX) или с признаком «скрытый» (Windows)."""
    return name.startswith(".") or bool(getattr(st, "st_file_attributes", 0) & 2)


def _fs_entries(folder: str, want: str, show_hidden: bool, keep) -> tuple:
    """Строки одного уровня: сначала папки, потом файлы, по имени. → (строки, обрезано ли).

    `keep(name, full)` — путь строки для ответа или пусто (строку не показывать). Битая ссылка пропускается молча."""
    import stat as _stat
    rows = []
    for name in os.listdir(folder):
        full = os.path.join(folder, name)
        try:
            st = os.stat(full)
        except OSError:
            continue
        is_dir = _stat.S_ISDIR(st.st_mode)
        if (want == "dir" and not is_dir) or (_fs_hidden(name, st) and not show_hidden):
            continue
        path = keep(name, full)
        if path:
            rows.append({"name": name, "kind": "dir" if is_dir else "file",
                         "size": None if is_dir else st.st_size, "path": path})
    rows.sort(key=lambda r: (r["kind"] != "dir", r["name"].casefold()))
    return rows[:FS_LIST_LIMIT], len(rows) > FS_LIST_LIMIT


def fs_list(scope: str, project: str = "", path: str = "", want: str = "any", hidden: bool = False) -> dict:
    """Один уровень папки для окна выбора. → {path, parent, entries: [{name, kind, size, path}], roots, crumbs,
    selected} или {error, code}.

    `want` — `file`, `dir` или `any`: при `dir` файлов нет. Путь, которого нет, или путь файла открывает ближайшую
    существующую папку над ним (файл — выбранным): так поле с уже набранным путём открывает окно на своём месте."""
    want = want if want in ("file", "dir", "any") else "any"
    if scope == "project":
        return _fs_list_project(project, path, want, hidden)
    if scope == "machine":
        return _fs_list_machine(path, want, hidden)
    return {"error": f"неизвестная область выбора: {scope}", "code": "scope"}


def _fs_list_project(project: str, path: str, want: str, hidden: bool) -> dict:
    rel = norm_rel(path)
    full = inside(project, rel) if rel != ".." and not rel.startswith("../") else ""
    if not full:
        return {"error": "путь выходит за пределы проекта", "code": "outside"}
    if rel and why_service_real(project, rel, full):
        return {"error": "служебная папка или файл с доступами: в окне выбора их нет", "code": "service"}
    selected = ""
    while not os.path.isdir(full):
        if not selected and os.path.isfile(full):
            selected = rel.rsplit("/", 1)[-1]
        if not rel:
            return {"error": "папки проекта нет на диске", "code": "missing"}
        rel = rel.rsplit("/", 1)[0] if "/" in rel else ""
        full = inside(project, rel)

    def keep(name, _full):
        sub = f"{rel}/{name}" if rel else name
        real = inside(project, sub)                  # ссылка наружу проекта — не строка окна
        return sub if real and not why_service_real(project, sub, real) else ""
    try:
        rows, cut = _fs_entries(full, want, hidden, keep)
    except PermissionError:
        return {"error": f"нет доступа к папке: {rel or '.'}", "code": "denied"}
    except OSError as e:
        return {"error": f"папка не читается: {rel or '.'} ({type(e).__name__})", "code": "denied"}
    parts = rel.split("/") if rel else []
    name = os.path.basename(os.path.realpath(project))
    return {"scope": "project", "path": rel, "parent": ("/".join(parts[:-1]) if parts else None),
            "entries": rows, "truncated": cut, "selected": selected,
            "roots": [{"path": "", "name": name, "kind": "project"}],
            "crumbs": [{"path": "", "name": name}] + [{"path": "/".join(parts[:i + 1]), "name": p}
                                                      for i, p in enumerate(parts)]}


def _fs_list_machine(path: str, want: str, hidden: bool) -> dict:
    home = os.path.expanduser("~")
    raw = (path or "").strip()
    target = os.path.expanduser(raw) if raw else home
    target = os.path.normpath(target if os.path.isabs(target) else os.path.join(home, target))
    selected = ""
    while not os.path.isdir(target):
        if not selected and os.path.isfile(target):
            selected = os.path.basename(target)
        up = os.path.dirname(target)
        if up == target:
            return {"error": f"папки нет: {raw}", "code": "missing"}
        target = up
    crumbs, cur = [], target
    while True:
        up = os.path.dirname(cur)
        crumbs.append({"path": cur, "name": os.path.basename(cur) or cur})
        if up == cur:
            break
        cur = up
    crumbs.reverse()
    # Внутри домашней папки цепочка начинается с «~»: ступени до неё человеку не нужны.
    at = next((i for i, c in enumerate(crumbs) if os.path.normcase(c["path"]) == os.path.normcase(home)), -1)
    if at > 0:
        crumbs = [{"path": home, "name": "~"}] + crumbs[at + 1:]
    # Скрытое видно по просьбе — или когда сама папка скрытая (`~/.ssh`): иначе ключа в ней не найти.
    show = hidden or any(c["name"].startswith(".") for c in crumbs)
    try:
        rows, cut = _fs_entries(target, want if want == "dir" else ("file" if want == "file" else "any"), show,
                                lambda _n, full: full)
    except PermissionError:
        return {"error": f"нет доступа к папке: {target}", "code": "denied"}
    except OSError as e:
        return {"error": f"папка не читается: {target} ({type(e).__name__})", "code": "denied"}
    up = os.path.dirname(target)
    return {"scope": "machine", "path": target, "parent": None if up == target else up, "entries": rows,
            "truncated": cut, "selected": selected, "home": home, "hidden": show,
            "roots": fs_machine_roots(), "crumbs": crumbs}


# Где заводить файлы законно. Структура папок фиксирована движком, и «создать» в
# `Sources/Confluence` означало бы файл, который сотрёт следующий синк.
MAKEABLE = ("Workspaces", "Raw/decisions", "Raw/questions", "Raw/reference",
            "Raw/corrections", "Raw/project", "Raw/examples", "Deliverables/work", "Artifacts/Backlog")


# Единственный файл в корне проекта, который запись заводит сама: кнопка «.gitignore» раздела
# «Git» открывает правила, а если файла нет — пишет пустой (установка Авроры тоже его пишет).
ROOT_WRITABLE = (".gitignore",)


def create_dirs(project: str) -> list:
    """Куда можно положить новый файл: постоянные места плюс папки видов артефактов."""
    out = list(MAKEABLE)
    try:
        sys.path.insert(0, os.path.join(KIT, "scripts"))
        import make_kinds as MK
        for rec in (MK.read_kinds(project) or {}).values():
            folder = (rec.get("out") or "").strip().strip("/")
            if folder and folder not in out:
                out.append(folder)
    except Exception:                                   # noqa: BLE001
        pass
    return sorted(out)


def why_no_create(project: str, rel: str) -> str:
    """Почему здесь нельзя завести файл — словами."""
    # Нормализуем ДО проверки: `Workspaces/../..` начинается с разрешённой папки и
    # проходило первую проверку, упираясь только во вторую. Защита в глубину сработала,
    # но сообщение человек получал не про то.
    rel = os.path.normpath((rel or "").replace("\\", "/").strip("/")).replace("\\", "/")
    if rel.startswith("..") or rel == ".":
        return "путь ведёт за пределы проекта"
    if not rel.endswith(".md") and "." not in os.path.basename(rel):
        rel += ".md"
    folder = os.path.dirname(rel)
    if not folder:
        return ("в корне проекта файлы не заводят: структура папок фиксирована движком "
                "и одинакова во всех проектах Авроры")
    ok = create_dirs(project)
    if not any(folder == d or folder.startswith(d + "/") for d in ok):
        return ("здесь файлы не заводят. Можно: " + ", ".join(ok)
                + ". Нужен новый вид артефакта — объявите его в «Настройках проекта»")
    return ""


def why_no_create_real(project: str, rel: str, full: str) -> str:
    """`why_no_create` и по присланному пути, и по реальному (`full` — уже разрешённый `inside`).

    Один вход для `file_create` и `file_write`: ссылка-папка в разрешённом месте
    (`Workspaces/lnk` -> `Sources/Confluence`) не выводит создание файла в зеркало внешней
    системы или в базу знаний. Исключение — корневой `.gitignore` и по присланному, и по
    реальному пути.
    """
    asked = os.path.normpath((rel or "").replace("\\", "/").strip("/")).replace("\\", "/")
    real = real_rel(project, full)
    if asked in ROOT_WRITABLE and real in ROOT_WRITABLE:
        return ""
    return why_no_create(project, rel) or why_no_create(project, real)


def file_create(project: str, rel: str, text: str = "") -> dict:
    """Завести файл там, где это законно."""
    rel = (rel or "").replace("\\", "/").strip("/")
    if not rel:
        return {"error": "не сказано, как назвать файл"}
    if "." not in os.path.basename(rel):
        rel += ".md"
    why = why_no_create(project, rel)
    if why:
        return {"error": why}
    full = inside(project, rel)
    if not full:
        return {"error": "путь вне проекта"}
    svc = why_service_real(project, rel, full)
    if svc:
        return {"error": svc}
    # присланный путь уже проверен выше; реальный — после `inside`, как у `file_write`
    why = why_readonly_real(project, rel, full) or why_no_create_real(project, rel, full)
    if why:
        return {"error": why}
    if os.path.exists(full):
        return {"error": "такой файл уже есть — откройте его"}
    try:
        os.makedirs(os.path.dirname(full), exist_ok=True)
        with open(full, "w", encoding="utf-8") as f:
            f.write(text or f"# {os.path.splitext(os.path.basename(rel))[0]}\n\n")
    except OSError as e:
        return {"error": f"не удалось создать: {e.strerror or e}"}
    return {"ok": True, "path": rel}


def file_rename(project: str, rel: str, name: str) -> dict:
    """Переименовать. Ссылки на карточку по имени чинит `kb:repair`, и об этом говорим."""
    name = os.path.basename((name or "").strip())
    if not name or name.startswith("."):
        return {"error": "новое имя пустое или начинается с точки"}
    full = inside(project, rel)
    if not full or not os.path.isfile(full):
        return {"error": "файл не найден в этом проекте"}
    svc = why_service_real(project, rel, full)
    if svc:
        return {"error": svc}
    ro = why_readonly_real(project, rel, full, read_text(full, limit=4000))
    if ro:
        return {"error": f"файл только для чтения: {ro}"}
    if "." not in name:
        name += os.path.splitext(full)[1] or ".md"
    dst = os.path.join(os.path.dirname(full), name)
    # Новое имя тоже не должно стать секретным: `заметка.md` -> `prod.key` вывело бы
    # карточку из-под охраны чтения.
    svc = why_service(real_rel(project, dst))
    if svc:
        return {"error": svc}
    if os.path.exists(dst):
        return {"error": "файл с таким именем уже есть"}
    try:
        os.rename(full, dst)
    except OSError as e:
        return {"error": f"не удалось переименовать: {e.strerror or e}"}
    new_rel = os.path.relpath(dst, os.path.realpath(project)).replace("\\", "/")
    return {"ok": True, "path": new_rel,
            "note": ("Ссылки `[[…]]` на прежнее имя теперь битые — почините базу: "
                     "«Команды» → kb:repair" if new_rel.endswith(".md") else "")}


def file_delete(project: str, rel: str) -> dict:
    """Удалить. В базе знаний — нельзя: устаревшее знание заменяют, а не стирают."""
    full = inside(project, rel)
    if not full or not os.path.isfile(full):
        return {"error": "файл не найден в этом проекте"}
    # Секреты и служебное не стирают через панель: токены git не вернёт. Та же охрана, что у
    # записи и переименования, и по присланному пути, и по реальному (ссылка с обычным именем).
    svc = why_service_real(project, rel, full)
    if svc:
        return {"error": svc, "service": True}
    ro = why_readonly_real(project, rel, full, read_text(full, limit=4000))
    if ro:
        return {"error": f"файл только для чтения: {ro}"}
    if (norm_rel(rel).lower().startswith("auroraknowledgedb/")
            or real_rel(project, full).lower().startswith("auroraknowledgedb/")):
        return {"error": "из базы знаний не удаляют: устаревшее заменяют через "
                         "kb:supersede, неверное правят корректировкой. Инвариант 2"}
    try:
        os.remove(full)
    except OSError as e:
        return {"error": f"не удалось удалить: {e.strerror or e}"}
    return {"ok": True}


def recent(project: str, add: str = "") -> list:
    """Личная история открытий на этой машине в данном клоне."""
    path = storage_path(project, "recent-files.json")
    try:
        with open(path, encoding="utf-8") as f:
            rows = json.load(f)
        rows = [str(x) for x in rows if isinstance(x, str)]
    except (OSError, ValueError):
        rows = []
    if add:
        rows = [add] + [x for x in rows if x != add]
        rows = rows[:12]
        try:
            os.makedirs(os.path.dirname(path), exist_ok=True)
            with open(path, "w", encoding="utf-8") as f:
                json.dump(rows, f, ensure_ascii=False)
        except OSError:
            pass
    return [x for x in rows if os.path.isfile(os.path.join(project, x))]


LOSSY_WHY = ("файл не читается как UTF-8 или cp1251: открыт только на просмотр, "
             "сохранение потеряло бы байты")
EOL_BYTES = {"lf": "\n", "crlf": "\r\n", "cr": "\r"}


def sniff_text(raw: bytes) -> dict:
    """Что за текст лежит в файле: кодировка, окончания строк, текст для редактора.

    Редактор правит текст, а не байты, и сохранение обязано вернуть файлу всё, что у
    него было: окончания строк (иначе одна правка меняет каждую строку в git diff) и
    кодировку (cp1251-таблицы и выгрузки Windows-программ). Кодировку берём по BOM и
    строгой пробной расшифровке: utf-8, затем cp1251. Не расшифровалось строго — файл
    открывается только на просмотр (`strict` ложь): любое сохранение потеряло бы байты.
    Файл, который в основном UTF-8, но с повреждёнными байтами, на cp1251 не переводим:
    cp1251 примет почти что угодно, и правка дописала бы кириллицу в cp1251 среди
    байтов UTF-8 — файл в смешанной кодировке. Смешанные окончания строк (`mixed`)
    при сохранении приводятся к преобладающим: сохранить их по строкам нельзя.
    Текст отдаём с переводом строк в `\\n` — редактор всё равно нормализует их сам.
    """
    crlf = raw.count(b"\r\n")
    n = {"lf": raw.count(b"\n") - crlf, "crlf": crlf, "cr": raw.count(b"\r") - crlf}
    eol = max(("lf", "crlf", "cr"), key=lambda k: n[k])      # при равенстве — lf
    mixed = sum(1 for v in n.values() if v) > 1
    bom = raw.startswith(codecs.BOM_UTF8)
    enc, strict = ("utf-8-sig" if bom else "utf-8"), True
    try:
        text = raw.decode(enc)
    except UnicodeDecodeError:
        text = None
        approx = raw.decode("utf-8", errors="replace")
        good = sum(1 for c in approx if c > "\x7f" and c != "\ufffd")
        bad = approx.count("\ufffd")
        mostly_utf8 = bom or good >= max(bad, 1)
        utf16 = raw.startswith((codecs.BOM_UTF16_LE, codecs.BOM_UTF16_BE))
        if b"\x00" not in raw and not mostly_utf8 and not utf16:   # нули, UTF-16 — не cp1251
            try:
                text, enc = raw.decode("cp1251"), "cp1251"
            except UnicodeDecodeError:
                pass
        if text is None:
            text, strict = approx, False
    if "\r" in text:
        text = text.replace("\r\n", "\n").replace("\r", "\n")
    return {"text": text, "encoding": enc, "eol": eol, "mixed": mixed, "strict": strict,
            "digest": hashlib.sha256(raw).hexdigest()}


def encode_text(text: str, enc: str, eol: str) -> tuple:
    """Обратно в байты файла: его кодировка и его окончания строк → (байты, "").
    Текст не помещается в кодировку файла (в cp1251 нет эмодзи) — (None, знак): это отказ,
    а не молчаливая замена знаков на «?»."""
    text = text.replace("\r\n", "\n").replace("\r", "\n").replace("\n", EOL_BYTES.get(eol, "\n"))
    try:
        return text.encode(enc), ""
    except UnicodeEncodeError as e:
        return None, text[e.start:e.start + 1]


def file_read(project: str, rel: str) -> dict:
    """Файл плюс всё, что нужно знать до правки: можно ли править, что с ним в git,
    опубликован ли он и не отстала ли страница."""
    full = inside(project, rel)
    if not full or not os.path.isfile(full):
        return {"error": "файл не найден в этом проекте"}
    svc = why_service_real(project, rel, full)
    if svc:
        return {"error": svc, "service": True}
    size = os.path.getsize(full)
    ext = os.path.splitext(full)[1].lower()
    # Карточка жизненного цикла приходит вместе с файлом — и для текста, и для docx: страница
    # не угадывает стадию. Импорт ленивый: pandoc при старте панели не нужен.
    import ship_doc as SD
    life = SD.lifecycle_model(project, rel)
    if not is_text_file(full) or size > MAX_EDIT:
        return {"error": "не текстовый файл или слишком большой — откройте системным "
                         "приложением", "binary": True, "size": size, "lifecycle": life}
    try:
        with open(full, "rb") as f:
            sn = sniff_text(f.read(MAX_EDIT + 1))
    except OSError:
        return {"error": "файл не найден в этом проекте"}
    text = sn["text"]
    fm = frontmatter(text) if ext == ".md" else {}
    recent(project, rel)
    ro = why_readonly_real(project, rel, full, text)
    lossy = not sn["strict"]
    # Причина запрета у защищённого файла важнее: «зеркало внешней системы» человеку
    # нужнее, чем «не читается», и интерфейс подменяет её только для чисто нечитаемого.
    only_lossy = lossy and not ro
    if only_lossy:
        ro = LOSSY_WHY
    return {"path": rel, "text": text, "size": size,
            "digest": sn["digest"], "encoding": sn["encoding"], "eol": sn["eol"],
            "eol_mixed": sn["mixed"], "lossy": lossy, "readonly_lossy": only_lossy,
            "readonly": ro, "lifecycle": life,
            "git": git_file_state(project, rel),
            **publish_fields(project, rel, full, fm, text)}


def publish_fields(project: str, rel: str, full: str, fm: dict, text: str) -> dict:
    """Всё, что страница знает о публикации файла: дата, адрес, отстала ли страница и состояние кнопки. Отдают и чтение
    файла, и его запись — после «Сохранить» метка «страница отстала» не ждёт, пока файл откроют заново."""
    stale, known = publish_stale(fm, text)
    return {"published": fm.get("published", ""),
            "published_url": fm.get("published_url", "") or fm.get("confluence_page_id", ""),
            "stale": stale, "stale_known": known,
            "publish": publish_info(project, rel, full, fm, text)}


PUBLISH_CLOSED = ("auroraknowledgedb", "sources", "raw")      # внутренний слой доверия и зеркала: наружу не идут (как в `publish_doc`)


def publish_tree(project: str, rel: str, parent: str, fresh: str, base: str = "") -> dict:
    """Дочерние страницы вики для окна выбора места публикации: активный коннектор роли `wiki`, операция `children`
    с признаком `has_children` (папка это или лист) и кэшем на час, `fresh=1` — заново.

    Откуда начинать спуск, решает не окно, а движок — тот же порядок корня, что у `ship:publish`: страница документа
    (`confluence_page_id` не даёт выбора — страница уже лежит), иначе корень вида/шапки/конфига (`publish_info`).
    `parent` в запросе — спуск внутрь выбранной папки: номер страницы. `base=1` — начать с корня вида/конфига, а не с
    точного места документа: иначе сохранённый `publish_parent` становится корнем окна и выше него не подняться. Ответ —
    страницы контракта роли `wiki`, причины отказа — таблица причин коннектора (панель переводит их каталогом данных)."""
    cur = file_read(project, rel)
    if cur.get("error"):
        return cur
    fm = frontmatter(cur["text"])
    root = str(parent or "").strip().strip("\"'")
    if not root:
        if (fm.get("confluence_page_id") or "").strip().strip('"'):
            return {"fixed": True, "pages": [], "why": "страница уже лежит в Confluence — место задано публикацией"}
        info = cur.get("publish") or {}
        root = str(info.get("base_parent" if base == "1" else "parent") or "").strip()
        if not root:
            why = ("у вида не задана корневая страница публикации" if base == "1"
                   else info.get("why") or "не задана родительская страница вики")
            return {"pages": [], "why": why, "fix": info.get("fix") or ("kinds" if base == "1" else "")}
    # Корень в настройках — номер страницы или адрес (`publish_url` часто ссылкой): приводим к номеру тем же
    # разбором, что публикация, иначе операция справедливо отвечает «нужен номер страницы».
    import connector_ops as CO
    import publish_doc as PD
    pid, named = PD.parent_from(root)
    if not pid and named:
        found = CO.call(project, "wiki", "find_page", {"space": named[0], "title": named[1], "body": False})
        page = ((found.get("result") or {}).get("page") or {}) if found.get("ok") else {}
        pid = str(page.get("id") or "")
        if not pid:
            return {"pages": [], "why": found.get("error") or f"корневая страница «{named[1]}» не найдена в вики",
                    "detail": found.get("detail") or "", "fix": "kinds"}
    if not pid:
        return {"pages": [], "why": "корневая страница публикации не разобрана: нужен номер страницы или адрес с pageId",
                "fix": "kinds"}
    root = pid
    got = CO.call(project, "wiki", "children", {"page_id": root, "deep": True}, fresh=fresh == "1")
    if not got.get("ok"):
        return {"error": got.get("error") or "операция не выполнена", "detail": got.get("detail") or "",
                "kind": got.get("kind") or ""}
    pages = got.get("result") or {}
    return {"root": root, "connector": got.get("connector") or "", "cached": bool(got.get("cached")),
            "pages": pages.get("pages") or [], "complete": bool(pages.get("complete")), "gap": pages.get("gap") or ""}


def publish_place_save(project: str, payload: dict) -> dict:
    """Сохранить место публикации документа — поле `publish_parent` шапки (номер страницы): та же запись, что у
    редактора «Файлов» — слепок (`expect`) обязателен, файл изменился на диске — 409 и ничего не записано.

    Место выбирают окном из дерева вики, поэтому поле одно и в шапке, а не в настройках вида: вид задаёт путь для всех
    документов разом, а это — точное место конкретного документа. `publish_parent` шапки старше `publish_url` вида,
    это уже порядок `ship:publish` (`choose_parent`)."""
    rel = str(payload.get("path") or "")
    cur = file_read(project, rel)
    if cur.get("error"):
        return cur
    expect = payload.get("expect")
    if not isinstance(expect, str) or not expect or expect != cur["digest"]:
        return {"conflict": True, "error": "файл изменился на диске с момента открытия"}
    parent = str(payload.get("parent") or "").strip().strip("\"'")
    if not re.fullmatch(r"\d{1,20}", parent):
        return {"error": "место публикации — номер страницы вики, а не «" + parent[:40] + "»"}
    # Шапку пишем тем же путём, что штамп публикации (`stamp`): чистый текст без BOM и с «\n»,
    # BOM и CRLF при записи возвращает `file_write` — он знает их из файла на диске.
    from aurora_common import set_field, split_frontmatter
    text = cur["text"].lstrip("﻿")
    head, rest = split_frontmatter(text)
    if head is None:
        return {"error": "у документа нет шапки — место публикации пишется только в шапку"}
    new = "---" + set_field(head, "publish_parent", parent) + rest
    if new == cur["text"]:
        return {"ok": True, "digest": cur["digest"], "unchanged": True, "parent": parent}
    res = file_write(project, rel, new, expect=expect)
    if res.get("ok"):
        res["parent"] = parent
    return res


def publish_stale(fm: dict, text: str) -> tuple:
    """Отстала ли опубликованная страница → (отстала, известно ли).

    Сравниваем отпечаток чистовика сейчас с `published_sha`, который записала публикация: правка текста, который
    уходит наружу, меняет отпечаток; правка шапки, допущений и плана — нет, и сразу после публикации метка не горит.
    Файл, опубликованный прежней версией кита, отпечатка не несёт: честный ответ — «неизвестно» (не отстала, но и не
    проверено), а не метка, горевшая у каждого опубликованного файла из-за сравнения по коммиту."""
    if not fm.get("published"):
        return False, True
    sha = (fm.get("published_sha") or "").strip()
    if not sha:
        return False, False
    return clean_sha(text) != sha, True


def publish_info(project: str, rel: str, full: str, fm: dict, text: str) -> dict:
    """Состояние публикации файла, посчитанное сервером: что показать у кнопки «Опубликовать».

    Страница не гадает по глобалам и не повторяет правила движка — она рисует ответ. `state`: `none` — публикация к
    файлу неприменима (не `.md`, внутренний слой, папка вне видов и вне `Deliverables/work`), кнопки нет; `ready` —
    можно; `blocked` — кнопка видна, но серая: `why` называет причину словами, `fix` — где её чинить (`kinds` —
    «Настройки проекта → Артефакты», `project` — «Настройки проекта»). Вид и родитель берутся тем же кодом, что у
    `ship:publish` (`make_kinds.kind_of`), порядок корня — тоже: вид (`publish_url`), шапка (`publish_parent`, наследие),
    конфиг (`--parent` кнопка не задаёт). Путь под корнем и заголовок страницы — по шаблонам вида
    (`make_kinds.publish_target`, тот же код, что у скрипта): `path` — уровни, `title` — заголовок; обязательная
    подстановка без значения в шапке документа — серая кнопка, причина называет поле (`fields`).
    `gate` — коды, по которым ворота ревью не пустят наружу (кнопку не гасит: причину назовёт и команда; слова к кодам
    у страницы в каталоге); `prompt` — промпт публикации вида (сохраняется, модель по нему пока не вызывается)."""
    nr = norm_rel(rel)
    low = nr.casefold()
    # Снимок и docx — доказательство, а не исходник: публиковать их нельзя, кнопки нет.
    # `Deliverables/work` остаётся публикуемым, а `released`, `_archive` и папки видов — нет.
    if os.path.splitext(nr)[1].lower() == ".docx":
        return {"state": "none"}
    if low.startswith("deliverables/") and not low.startswith("deliverables/work/"):
        return {"state": "none"}
    if os.path.splitext(nr)[1].lower() != ".md" or nr.split("/")[0].casefold() in PUBLISH_CLOSED:
        return {"state": "none"}
    try:
        kinds = AG_KINDS.read_kinds(project) or {}
    except OSError:
        kinds = {}
    in_dir, _rec = AG_KINDS.kind_of(kinds, "", full, project)                   # лежит в папке результата вида
    kid, rec = AG_KINDS.kind_of(kinds, fm.get("type") or "", "", project)        # `type:` шапки важнее папки (как у скрипта)
    if not kid:
        kid, rec = in_dir, kinds.get(in_dir) or {}
    page = (fm.get("confluence_page_id") or "").strip().strip('"')
    if not (in_dir or nr.startswith("Deliverables/work/") or page):
        return {"state": "none"}
    out = {"state": "ready", "kind": kid, "kind_title": rec.get("title") or kid,
           "action": "update" if page else "create", "page": page,
           "prompt": (rec.get("publish_prompt") or "").strip(), "review": AG_KINDS.review_profile(rec),
           "parent": "", "parent_from": "", "base_parent": "", "base_from": "",
           "path": [], "title": "", "fields": [], "why": "", "fix": "", "gate": []}
    import confluence_export as CE
    cfg = CE.read_config(project)
    # Корень вида/конфига — отдельно от точного места документа: окно выбора места начинает спуск с него, чтобы
    # после сохранения `publish_parent` можно было вернуться выше и выбрать другое место, а не остаться в папке.
    base = next(((src, str(v).strip().strip("\"'")) for src, v in (
        ("publish_url", rec.get("publish_url")), ("confluence", cfg.get("publish_parent")))
        if str(v or "").strip().strip("\"'")), ("", ""))
    out["base_from"], out["base_parent"] = base
    # Порядок тот же, что у `ship:publish`: `publish_parent` шапки — точное место документа (его пишет окно выбора
    # места) и потому раньше пути вида.
    parents = (("publish_parent", fm.get("publish_parent")), ("publish_url", rec.get("publish_url")),
               ("confluence", cfg.get("publish_parent")))
    parent = next(((src, str(v).strip().strip("\"'")) for src, v in parents if str(v or "").strip().strip("\"'")), ("", ""))
    out["parent_from"], out["parent"] = parent
    exact = parent[0] == "publish_parent"
    target = AG_KINDS.publish_target({**rec, "publish_path": ""} if exact else rec,
                                    AG_KINDS.publish_context(text, full, kid, AG_KINDS.project_name(project),
                                                             rec.get("out") or "", project))
    out["path"], out["title"], out["fields"] = target["levels"], target["title"], target["missing"]
    problem = (target["problems"] or [("", "")])[0]
    if not cfg.get("base_url"):
        out.update({"state": "blocked", "fix": "project",
                    "why": "Опубликовать нельзя: в настройках проекта не задан адрес Confluence."})
    elif not page and not parent[1] and kid:
        out.update({"state": "blocked", "fix": "kinds",
                    "why": "Опубликовать некуда: у вида этого документа не задана родительская страница в Confluence."})
    elif not page and not parent[1]:
        out.update({"state": "blocked", "fix": "project",
                    "why": "Опубликовать некуда: не задана родительская страница в Confluence, а у документа нет вида артефакта."})
    elif problem[0] == "missing-field":
        # Причина называет каждое поле, поля шапки этого документа, встроенные подстановки и три выхода (`missing_why`).
        have = AG_KINDS.header_fields(text)
        out.update({"state": "blocked", "fix": "kinds", "have": have,
                    "why": AG_KINDS.missing_why(kid, target["missing"], have,
                                                AG_KINDS.case_slips(target["missing"], have))})
    elif problem[0] == "empty-title":
        out.update({"state": "blocked", "fix": "kinds",
                    "why": f"Опубликовать нельзя: заголовок страницы по шаблону вида «{kid}» выходит пустым."})
    elif problem[0] == "too-long":
        out.update({"state": "blocked", "fix": "kinds",
                    "why": "Опубликовать нельзя: заголовок страницы или раздела длиннее 255 знаков — Confluence его не примет."})
    if out["review"]:
        try:
            import review_run as RR
            out["gate"] = [gid for gid, _why in RR.publish_gate(text)]
        except Exception:  # noqa: BLE001 — ворота ревью нечем проверить: кнопку не гасим, причину назовёт команда
            out["gate"] = []
    return out


def publish_plan(project: str, rel: str) -> dict:
    """План публикации — сухой прогон `ship:publish <файл> --json`: пространство, корень, цепочка разделов (есть /
    будет создан / отказ), заголовок, создание или обновление, версия страницы, ворота. Панель показывает его карточкой
    «что и куда уйдёт» до отправки. Ничего не пишет ни в Confluence, ни в файл.

    Связи нет — отказ с причиной (кнопка «Отправить» всё равно пройдёт проверку соединений сама). Движок проекта
    старше выпуска, где у публикации появился план (`--json`), — `old: True`: страница показывает прежний предпросмотр."""
    full = inside(project, rel)
    if not full or not os.path.isfile(full):
        return {"error": "файл не найден в этом проекте"}
    svc = why_service_real(project, rel, full)
    if svc:
        return {"error": svc, "service": True}
    script = script_path(project, "publish_doc.py")
    try:
        with open(script, encoding="utf-8", errors="replace") as f:
            if '"--json"' not in f.read():
                return {"old": True, "error": "движок проекта старше — план публикации не считается: обновите проект"}
    except OSError:
        return {"error": "в проекте нет скрипта публикации — обновите проект"}
    if net_enabled():
        chk = net_check_command(project, "ship:publish")
        if not chk.get("ok"):
            return {"error": "нет связи с Confluence — план публикации не посчитан", "net": chk.get("blocked") or []}
    try:
        p = subprocess.run([python_executable(), script, norm_rel(rel), "--json"], cwd=project, env=child_env(project),
                           capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=120)
    except subprocess.TimeoutExpired:
        return {"error": "план публикации не посчитан: Confluence не ответил за 120 с"}
    except OSError as e:
        return {"error": f"план публикации не посчитан: {e.strerror or e}"}
    line = next((ln for ln in reversed((p.stdout or "").splitlines()) if ln.startswith("{")), "")
    try:
        plan = json.loads(line) if line else None
    except ValueError:
        plan = None
    if not isinstance(plan, dict):
        tail = [ln for ln in ((p.stderr or "") + "\n" + (p.stdout or "")).splitlines() if ln.strip()]
        return {"error": "план публикации не посчитан: " + (tail[-1].strip()[:300] if tail else f"код {p.returncode}")}
    plan["log"] = [ln for ln in (p.stderr or "").splitlines() if ln.strip()][-40:]
    return {"plan": plan}


# --------------------------------------------------------------- карточка жизненного цикла
#
# Карточка «Файлов» только читает модель и запускает существующие `ship:release` /
# `ship:export` через `/api/run`. Второго пути выпуска нет: у `/api/ship/*` есть только
# чтение плана, сама запись идёт через `/api/run` с `ship:release`.

LIFECYCLE_REFUSE = {"outside": 404, "service": 403}
SHIP_REFUSE = {"outside": 404, "bad-action": 400}
DOWNLOAD_LIMIT = 50 * 1024 * 1024        # 50 МБ: больше — не документ для копии


def lifecycle_read(project: str, rel: str) -> dict:
    """Модель карточки для `Artifacts/**` и `Deliverables/**`: стадии, версии, проблемы.

    Только локальная сессия (проверяет маршрут), только путь внутри проекта и не служебный
    файл: карточка называет пути и версии проекта, а ссылка с обычным именем на секрет —
    не обход. Сам расчёт — у `ship_doc.lifecycle_model`, чтобы схема не разошлась с `--verify`.
    """
    full = inside(project, rel)
    if not full or not os.path.isfile(full):
        return {"error": "файл не найден в этом проекте", "code": "outside"}
    svc = why_service_real(project, rel, full)
    if svc:
        return {"error": svc, "code": "service", "service": True}
    import ship_doc as SD                  # лениво: pandoc при старте панели не нужен
    return SD.lifecycle_model(project, rel)


SHIP_ACTIONS = ("freeze", "release", "both")


def ship_plan(project: str, payload: dict) -> dict:
    """Сухой прогон выпуска: что будет заморожено, что выйдет docx, что запишется.

    `apply=False` у `ship_doc.freeze`/`ship_doc.release` только считает имена и назначение:
    ни снимка, ни docx, ни записи в жизненном цикле, ни замка. Запускает выпуск отдельно
    `/api/run` с `ship:release` — второго пути нет.
    """
    rel = str(payload.get("path") or "")
    action = str(payload.get("action") or "both")
    if action not in SHIP_ACTIONS:
        return {"ok": False, "action": action, "steps": [], "code": "bad-action",
                "error": "действие выпуска — freeze, release или both",
                "problems": [{"code": "bad-action", "detail": action}]}
    full = inside(project, rel)
    if not full or not os.path.isfile(full):
        return {"ok": False, "action": action, "steps": [], "code": "outside",
                "error": "файл не найден в этом проекте",
                "problems": [{"code": "outside", "detail": rel}]}
    version = str(payload.get("version") or "")
    date = str(payload.get("date") or "")
    reference = str(payload.get("reference") or "")
    import ship_doc as SD                  # лениво: pandoc при старте панели не нужен
    try:
        if action == "freeze":
            res = SD.freeze(project, rel, version, date, False, quiet=True)
        else:
            # `release` без `apply` сам считает заморозку, если её ещё нет: шаг `both`
            # поэтому — это тот же план, что и `release`, а не второй путь выпуска.
            res = SD.release(project, rel, version, date, reference, False)
    except Exception as e:      # noqa: BLE001 — план не должен ронять панель
        return {"ok": False, "action": action, "steps": [], "code": "plan",
                "error": f"план не посчитан: {type(e).__name__}",
                "problems": [{"code": "plan", "detail": f"{type(e).__name__}: {e}"[:300]}]}
    if not res.get("ok"):
        code = str(res.get("code") or "plan")
        why = str(res.get("why") or "")
        return {"ok": False, "action": action, "steps": [], "code": code, "error": why,
                "problems": [{"code": code, "detail": why}]}
    plan = res.get("plan") or {}
    got_version = str(plan.get("version") or "")
    snap = str(plan.get("path") or "")
    if action == "freeze":
        steps = [{"action": "freeze", "path": snap, "version": got_version}]
    else:
        paths = [str(x) for x in (res.get("steps") or [])]
        snap = snap or (paths[0] if paths else "")
        docx = paths[1] if len(paths) > 1 else os.path.splitext(snap)[0] + ".docx"
        steps = [{"action": "freeze", "path": snap, "version": got_version},
                 {"action": "export", "path": docx},
                 {"action": "release", "version": got_version}]
    out = {"ok": True, "action": action, "steps": steps, "problems": []}
    if got_version:
        out["version"] = got_version
    if plan.get("kind"):
        out["kind"] = str(plan.get("kind"))
    return out


def publish_script_create(project: str, kind: str, apply: bool = True) -> dict:
    """Собрать скрипт страницы вида по промпту публикации. Генератор берётся из кита, а не из проекта: кнопка
    работает и до обновления движка проекта. Модель читает промпт, заготовку и последний документ вида, проверяет
    скрипт дважды и только потом (при `apply`) пишет `Scripts/Generated/<вид>.py` и отпечатки."""
    kind = str(kind or "").strip()
    if not re.fullmatch(r"[a-z][a-z0-9\-]{1,30}", kind):
        return {"error": "вид артефакта — латиница, цифры и дефис"}
    script = os.path.join(KIT, "scripts", "publish_script.py")
    if not os.path.isfile(script):
        return {"error": "в движке нет генератора скриптов публикации — обновите Аврору"}
    cmd = [python_executable(), script, "--kind", kind, "--project", project, "--json"]
    if apply:
        cmd.append("--apply")
    try:
        p = subprocess.run(cmd, cwd=project, env=child_env(project), capture_output=True, text=True,
                           encoding="utf-8", errors="replace", timeout=900)
    except subprocess.TimeoutExpired:
        return {"error": "модель не собрала скрипт за 15 минут — попробуйте ещё раз"}
    except OSError as e:
        return {"error": f"генератор скриптов не запустился: {e.strerror or e}"}
    line = next((ln for ln in reversed((p.stdout or "").splitlines()) if ln.lstrip().startswith("{")), "")
    try:
        res = json.loads(line) if line else None
    except ValueError:
        res = None
    if not isinstance(res, dict):
        tail = (p.stderr or p.stdout or "").strip().splitlines()
        return {"error": "генератор не вернул отчёт: " + (tail[-1] if tail else f"код {p.returncode}")}
    if not res.get("ok"):
        return {"error": str(res.get("why") or "скрипт не проверен"), **res}
    return res


KINDS_EXAMPLE_DOCS = 20         # по скольким последним документам вида форма собирает поля шапки


def kinds_example(project: str, kind: str, overrides: dict) -> dict:
    """Пример пути для формы видов: «для документа <последний документ вида>: Корень › Раздел › Заголовок».

    Считает сервер тем же кодом, что публикация (`make_kinds.publish_target`), по значениям формы — несохранённым
    тоже, — чтобы человек видел, куда ляжет страница, до публикации. Без сети: корень — заголовок из адреса или номер
    страницы. Документа вида ещё нет — уровни и заголовок остаются шаблонами. Документы ищутся и в подпапках папки
    вида (кроме папок других видов). `fields` — поля шапки, которые есть у последних документов вида (объединение, без
    значений); `unknown` — поля, на которые ссылается шаблон, а у документов вида их нет ни у одного."""
    kinds = AG_KINDS.read_kinds(project) or {}
    rec = {**(kinds.get(kind) or {}), **{k: str(v) for k, v in (overrides or {}).items()
                                          if k in ("publish_url", "publish_path", "publish_title", "out")}}
    rel_out = (rec.get("out") or "").strip().strip("/")
    folder = os.path.join(project, rel_out) if rel_out else ""
    others = {os.path.normcase(os.path.normpath(os.path.join(project, (r.get("out") or "").strip().strip("/"))))
              for k, r in kinds.items() if k != kind and (r.get("out") or "").strip().strip("/")}
    docs = []
    if folder and os.path.isdir(folder) and not AG_KINDS.out_problem(rec.get("out") or ""):
        for top, dirs, names in os.walk(folder):
            dirs[:] = [d for d in dirs if not d.startswith(".")
                       and os.path.normcase(os.path.normpath(os.path.join(top, d))) not in others]
            for name in names:
                path = os.path.join(top, name)
                if name.endswith(".md") and not is_folder_guide(name) and os.path.isfile(path):
                    docs.append((os.path.getmtime(path), name, path))
    out = {"kind": kind, "doc": "", "root": AG_KINDS.root_label(rec.get("publish_url") or ""), "levels": [],
           "title": "", "missing": [], "fields": [], "unknown": [],
           "problems": [c for _k, c in AG_KINDS.check(project, {kind: rec})
                        if c.startswith(("publish_path", "publish_title"))]}
    if not docs:
        out["levels"] = [x.strip() for x in str(rec.get("publish_path") or "").split(AG_KINDS.PATH_SEP) if x.strip()]
        out["title"] = str(rec.get("publish_title") or "").strip() or "{title}"
        return out
    docs.sort(reverse=True)
    for _m, _name, path in docs[:KINDS_EXAMPLE_DOCS]:
        out["fields"] += [f for f in AG_KINDS.header_fields(read_text(path, limit=MAX_EDIT)) if f not in out["fields"]]
    wanted = AG_KINDS.slot_names(str(rec.get("publish_path") or "") + " " + str(rec.get("publish_title") or ""))
    out["unknown"] = [m for m in wanted if m not in AG_KINDS.BUILTIN_SLOTS and m not in out["fields"]]
    path = docs[0][2]
    ctx = AG_KINDS.publish_context(read_text(path, limit=MAX_EDIT), path, kind, AG_KINDS.project_name(project),
                                   rec.get("out") or "", project)
    target = AG_KINDS.publish_target(rec, ctx)
    out.update(doc=os.path.relpath(path, project).replace("\\", "/"), levels=target["levels"], title=target["title"],
               missing=target["missing"])
    return out


def clean_preview(project: str, rel: str) -> dict:
    """Ровно то, что уйдёт наружу: тело документа до строки-маркера.

    Считаем тем же кодом, что режет публикация (`aurora_common.clean_copy`), а не своей
    копией правила: разойдись они — предпросмотр показывал бы одно, а заказчик получал
    другое, и заметили бы это на опубликованной странице.
    """
    full = inside(project, rel)
    if not full or not os.path.isfile(full):
        return {"error": "файл не найден в этом проекте"}
    svc = why_service_real(project, rel, full)
    if svc:
        return {"error": svc, "service": True}
    from aurora_common import clean_copy, MADE_MARK
    text = read_text(full, limit=MAX_EDIT)
    body = strip_frontmatter(text)
    clean = clean_copy(body)
    return {"path": rel, "clean": clean, "chars": len(clean),
            "cut": len(body) - len(clean), "marked": MADE_MARK in body}


def strip_frontmatter(text: str) -> str:
    """Тело без шапки: наружу уходит документ, а не служебные поля движка."""
    m = re.match(r"^---\r?\n[\s\S]*?\r?\n---\r?\n?", text or "")
    return text[m.end():] if m else (text or "")


def file_changed_since_publish(project: str, rel: str, fm: dict) -> bool:
    """Опубликован и с тех пор изменён — значит страница у заказчика отстала.

    Сравниваем не даты, а коммиты: дата публикации и дата правки могут совпасть до дня,
    а страница всё равно будет старой.
    """
    commit = (fm.get("published_commit") or "").strip()
    # Значение пришло из шапки файла, а шапку пишет и чужая рука (зеркало, присланный
    # документ). Значение с `-` в начале git прочёл бы как опцию (`--output=файл` усекает
    # файл), поэтому до git доходит только хеш коммита; «—» и прочее — «не выяснили».
    if not re.fullmatch(r"[0-9a-fA-F]{4,64}", commit):
        return False
    r = subprocess.run(["git", "-C", project, "diff", "--quiet", commit, "--", rel],
                       capture_output=True, text=True, encoding="utf-8", errors="replace")
    return r.returncode == 1        # 0 — не менялся, 1 — менялся, прочее — не выяснили


def file_write(project: str, rel: str, text: str, expect: str = "") -> dict:
    """Запись с проверкой расхождения и без шанса оставить половину файла.

    Пишем во временный файл рядом и переименовываем: обрыв на середине оставит целым
    прежний документ, а не обрубок. `expect` — слепок того, что человек открывал: если
    на диске уже другое (агент дописал, `git pull` принёс чужое), молча не затираем.
    """
    full = inside(project, rel)
    if not full:
        return {"error": "путь вне проекта"}
    svc = why_service_real(project, rel, full)
    if svc:
        return {"error": svc, "service": True}
    exists = os.path.isfile(full)
    ro = why_readonly_real(project, rel, full, read_text(full, limit=4000) if exists else "")
    if ro:
        return {"error": f"файл только для чтения: {ro}"}
    if not exists:
        # Новый файл — только там, где его можно завести (как `file_create`): иначе запись
        # создавала файлы в корне проекта и в папках, структуру которых держит движок.
        # Смотрим и присланный путь, и реальный: ссылка-папка не выводит в чужой каталог.
        # Исключение — только корневой `.gitignore` и по присланному, и по реальному пути.
        why = why_no_create_real(project, rel, full)
        if why:
            return {"error": why}
    if not is_text_file(full):
        return {"error": "не текстовый файл"}
    if len(text) > MAX_EDIT:        # дешёвый предохранитель; потолок по байтам — после кодирования
        return {"error": "файл больше потолка редактора"}
    # Пишем файлу его же кодировку и окончания строк: редактор отдаёт текст с `\n`, а
    # после одной правки CRLF-файла в git diff иначе оказывается каждая строка.
    enc, eol = "utf-8", "lf"
    if os.path.isfile(full):
        if os.path.getsize(full) > MAX_EDIT:
            return {"error": "файл больше потолка редактора"}
        try:
            with open(full, "rb") as f:
                sn = sniff_text(f.read())
        except OSError as e:
            return {"error": f"не удалось прочитать файл: {e.strerror or e}"}
        if not sn["strict"]:
            return {"error": "файл не читается как UTF-8 или cp1251: сохранение потеряло бы байты"}
        if expect and sn["digest"] != expect:
            return {"conflict": True, "disk": sn["text"],
                    "error": "файл изменился на диске с момента открытия"}
        enc, eol = sn["encoding"], sn["eol"]
    data, bad = encode_text(text, enc, eol)
    if data is None:
        return {"error": f"знака «{bad}» нет в кодировке файла ({enc}): файл не сохранён"}
    if len(data) > MAX_EDIT:        # потолок — по байтам, которые лягут на диск (cp1251, CRLF)
        return {"error": "файл больше потолка редактора"}
    # Отказ файловой системы — обычный исход, а не исключительный: длинное имя, полный
    # диск, папка без прав. Трассировка вместо ответа означает для человека «панель
    # сломалась», хотя сломался его путь; и временный файл остался бы лежать рядом.
    tmp = full + ".aurora-tmp"
    try:
        os.makedirs(os.path.dirname(full), exist_ok=True)
        with open(tmp, "wb") as f:
            f.write(data)
        replace_file(tmp, full)
    except OSError as e:
        try:
            os.remove(tmp)
        except OSError:
            pass
        return {"error": f"не удалось записать файл: {e.strerror or e}"}
    out = {"ok": True, "digest": hashlib.sha256(data).hexdigest(),
           "encoding": enc, "eol": eol, "git": git_file_state(project, rel)}
    if os.path.splitext(full)[1].lower() == ".md":
        out["lint"] = lint_one(project, rel)
        out.update(publish_fields(project, rel, full, frontmatter(text), text))
    return out


def lint_one(project: str, rel: str) -> dict:
    """Линтер по одному файлу — сразу после сохранения, но сохранение не блокирует.

    Не давать сохранить, пока есть находки, — верный способ заставить человека править
    файл мимо панели. Молчать — значит копить находки к общему прогону, когда уже не
    помнишь, что менял.
    """
    script = os.path.join(project, engine_dir(project), "scripts", "kb_lint.py")
    if not os.path.isfile(script):
        return {}
    # Сохранение не зависит от линтера. Он читает базу целиком, и на большой базе или
    # при своей поломке висел до потолка в две минуты — а файл к тому моменту уже
    # записан. Человек видел ошибку после успешного сохранения и сохранял снова.
    try:
        r = subprocess.run([python_executable(), script, "--only", rel],
                           cwd=project, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=20)
    except subprocess.TimeoutExpired:
        return {"rc": None, "lines": ["линтер не ответил за 20 секунд — файл сохранён, "
                                      "проверьте базу отдельно: kb:lint"]}
    except OSError as e:
        return {"rc": None, "lines": [f"линтер не запустился: {e}"]}
    lines = [l for l in (r.stdout or "").splitlines() if l.strip()]
    return {"rc": r.returncode, "lines": lines[:20]}


def reveal(project: str, rel: str, mode: str = "folder") -> dict:
    """Показать в папке или открыть системным приложением.

    Путь проверяем сами и передаём списком, без оболочки: имя файла — это чужой текст,
    и `; rm -rf` в нём не должен ничего значить.
    """
    full = inside(project, rel)
    if not full or not os.path.exists(full):
        return {"error": "файл не найден в этом проекте"}
    if sys.platform == "darwin":
        cmd = ["open", "-R", full] if mode == "folder" else ["open", full]
    elif os.name == "nt":
        cmd = (["explorer", f"/select,{full}"] if mode == "folder"
               else ["cmd", "/c", "start", "", full])
    else:
        cmd = ["xdg-open", os.path.dirname(full) if mode == "folder" else full]
    try:
        subprocess.Popen(cmd)
    except OSError as e:
        return {"error": f"не удалось открыть: {e}"}
    return {"ok": True, "how": " ".join(cmd[:2])}


def backend_models(n: str) -> dict:
    """Список моделей одного провайдера (по номеру). Ключ наружу не отдаём — только имена."""
    import agent_core as AG
    cfg = agent_cfg()
    try:
        num = int(n)
    except ValueError:
        return {"error": "неизвестный шлюз"}
    b = next((x for x in cfg["backends"] if x["n"] == num), None)
    if not b:
        return {"error": f"шлюза №{num} нет в кольце"}
    return AG.models_of(b)


# ---------------------------------------------------------------- модели кита

def models_data() -> dict:
    """Настройка моделей кита (`local/models.json`) — одна на все проекты машины."""
    import agent_core as AG
    import model_config as MC
    return MC.load(KIT, AG.kit_env(KIT))


def agent_cfg() -> dict:
    """Конфигурация движка из настройки кита — то, чем будут работать все проекты."""
    import model_config as MC
    return MC.to_config(models_data())


MODEL_ENV_RE = re.compile(r"^AURORA_(AGENT|EMBED|OCR)_")


def project_model_leftovers(projects: list) -> list:
    """Проекты, в `.env.aurora.local` которых остались переменные моделей. С 1.153.0 они не
    действуют — настройка моделей одна на кит. Файл не правим (это файл человека), а
    называем имена переменных: значения не выходят наружу никогда."""
    from aurora_common import ENV_FILE, load_env
    out = []
    for p in projects:
        path = os.path.join(p["path"], ENV_FILE)
        if not os.path.isfile(path):
            continue
        keys = sorted(k for k in load_env(path) if MODEL_ENV_RE.match(k))
        if keys:
            out.append({"name": p["name"], "path": p["path"], "keys": keys})
    return out


def models_state(projects: list) -> dict:
    """Раздел «Модели»: настройка кита без ключей, и что из неё следует для движка."""
    import agent_core as AG
    import model_config as MC
    data = models_data()
    cfg = MC.to_config(data)
    pool = AG.pool(cfg) if cfg["backends"] else []
    return {
        "models": MC.masked(data),
        "error": data.get("error", ""),
        "path": str(MC.models_path(KIT)),
        "types": list(MC.PROVIDER_TYPES),
        # Порог «Тяжёлый — от» при пустом поле: страница показывает то, что действует, а не ноль.
        "heavy_tokens_default": AG.HEAVY_TOKENS,
        "engine_roles": {c: [r for r, _n in MC.ENGINE_ROLES[c]] for c in MC.CAPABILITIES},
        # Сколько запросов пойдёт на самом деле: потолок прогона обрезает сумму ширин.
        "slots": len(pool),
        "slot_split": [[n, pool.count(n)] for n in sorted(set(pool))],
        # То же по идентификатору провайдера (роль «Писатель»): страница пишет у карточки, сколько потоков он получит.
        "slots_by_provider": {b["provider"]: pool.count(b["n"]) for b in cfg["backends"]},
        # Кольцо векторов — с отсеянными запасными другой модели: видно, куда пойдёт запрос.
        "embed_ring": [{"n": r["n"], "model": r.get("model", ""), "why": r["why"]}
                       for r in AG.embed_ring(cfg)],
        "projects": [p["name"] for p in projects],
        "leftovers": project_model_leftovers(projects),
        "venv": dict(zip(("ok", "version"), AG.venv_status())),
        # Слепок файла настройки: страница шлёт его обратно при записи (`expect`), и чужая правка не теряется.
        "stamp": MC.file_stamp(KIT),
        # Профили соединений для привязки провайдера: только имена, адресов probe здесь нет.
        "net_profiles": [p["name"] for p in net_service().config().get("profiles") or []],
        "health_checks": list(MC.HEALTH_CHECKS),
    }


def llm_calls_state(lang: str) -> dict:
    """«Где работают модели»: каталог вызовов (`scripts/llm_calls.json`) на языке интерфейса
    и живые цепочки ролей из настройки кита — для вкладки «Модели → Где работают» и подсказок
    к кнопкам. Ключей в ответе нет: только имена провайдеров и моделей."""
    import llm_calls as LC
    import model_config as MC
    out = LC.for_panel(lang)
    data = models_data()
    names = {p["id"]: p.get("name") or p["id"] for p in data.get("providers") or []}
    defaults = {r: n for c in MC.CAPABILITIES for r, n in MC.ENGINE_ROLES[c]}
    roles = {}
    for cap in MC.CAPABILITIES:
        for r in ((data.get("capabilities") or {}).get(cap) or {}).get("roles") or []:
            roles[r["id"]] = {
                "cap": cap, "name": r.get("name") or r["id"],
                "default_name": r.get("name") == defaults.get(r["id"]),
                "thinking": (r.get("thinking", True) is not False) if cap == "llm" else None,
                "chain": [{"provider": names.get(b.get("provider"), b.get("provider") or ""),
                           "model": b.get("model") or ""}
                          for b in r.get("backends") or []
                          if b.get("enabled", True) is not False and b.get("model")]}
    out.update(roles=roles, default_role=dict(MC.DEFAULT_ROLE))
    return out


def models_save(payload: dict) -> dict:
    """Записать настройку кита целиком. Ключ маской — «не трогали»: подставляем прежний."""
    import model_config as MC
    new = payload.get("models")
    if not isinstance(new, dict):
        return {"ok": False, "error": "настройка не разобрана"}
    old = models_data()
    dropped: list = []
    expect = payload.get("expect")
    clean = MC.unmask(new, old, dropped)
    kw = {"replace_broken": True} if payload.get("replace_broken") is True else {}
    r = MC.save(KIT, clean, expect, **kw) if isinstance(expect, str) else MC.save(KIT, clean, **kw)
    if r.get("ok") and dropped:      # провайдер иначе дал бы 401 без объяснения
        r["notes"] = list(r.get("notes") or []) + [models_key_note(pid) for pid in dropped]
    return r


def models_key_note(pid: str) -> str:
    """Замечание после сохранения: у провайдера сменился адрес, прежний ключ не перенесён."""
    return f"у провайдера {pid} сменился адрес: ключ введите заново"


def models_list(payload: dict) -> dict:
    """Список моделей провайдера — и заведённого, и только что вписанного в форму.

    Ключ приходит из формы (новый провайдер ещё не сохранён) или маской — тогда берём
    сохранённый. Наружу уходят только имена моделей."""
    import agent_core as AG
    import model_config as MC
    url = str(payload.get("url") or "").strip().rstrip("/")
    if not url.startswith(("http://", "https://")):
        return {"error": "адрес провайдера — http(s)://…"}
    secret = str(payload.get("key") or "")
    if secret == MC.MASK or not secret:
        # Маска или пусто — ключ сохранённого провайдера, если он есть.
        old = next((p for p in models_data()["providers"]
                    if p["id"] == payload.get("id")), None) or {}
        secret = old.get("key", "")
        # Сохранённый ключ принадлежит своему серверу: на другой адрес из формы (опечатка,
        # подмена запроса) он не уходит — ключ вводят заново (BL-SEC-05).
        if secret and not same_origin(url, str(old.get("url") or "")):
            return {"error": "адрес отличается от сохранённого у этого провайдера: "
                             "сохранённый ключ на него не отправляется — введите ключ заново"}
    got = AG.models_of({"n": 0, "url": url, "key": secret})
    return {k: v for k, v in got.items() if k in ("models", "error")}


# ------------------------------------------------------- проверка соединения

NET_CTX: dict = {"project": ""}      # проект, который сейчас показан в шапке: по нему фоновая проверка считает «требуемое»


def net_service():
    """Сервис доступности кита (`connectivity.py`): один на процесс панели."""
    import connectivity as CN
    svc = CN.service(KIT)
    if svc.required_fn is None:
        svc.required_fn = lambda: net_required(NET_CTX["project"])
    return svc


def net_enabled() -> bool:
    """Включена ли проверка соединений (по умолчанию нет — тогда запуск идёт как раньше)."""
    try:
        return net_service().enabled
    except Exception:  # noqa: BLE001 — связь — подсказка: сбой не останавливает запуск
        return False


def net_check_command(project: str, cmd: str, hold: bool = False) -> dict:
    """Хватает ли связи команде в проекте → {ok, blocked[], state}. Сбой самой проверки — «хватает». `hold` — в ожидании:
    последнее известное «недоступно» держится, пока не придёт положительный ответ."""
    try:
        import conn_gate as GATE
        return GATE.check_command(cmd, project, svc=net_service(), hold=hold)
    except Exception:  # noqa: BLE001
        return {"ok": True, "blocked": []}


def net_check_route(project: str, sc_id: str, write: bool, resume: dict | None = None) -> dict:
    """Хватает ли связи шагам маршрута → {ok, items[{cmd, blocked}], total}: только шаги, которым не хватает.
    Продолжение (`resume.skipSigs`) пройденные шаги не проверяет."""
    try:
        import conn_gate as GATE
        sc = RR.scenario(sys.modules[__name__], sc_id)
        steps = RR.plan(sys.modules[__name__], sc, write) if sc else []
        skip = (resume or {}).get("skipSigs") if isinstance(resume, dict) else None
        cmds = [st["cmd"] for st in RR.pending_steps(steps, skip if isinstance(skip, list) else [])]
        rows = GATE.check_steps(cmds, project, svc=net_service())
    except Exception:  # noqa: BLE001
        return {"ok": True, "items": [], "total": 0}
    bad = [{"cmd": r["cmd"], "blocked": r["blocked"]} for r in rows if not r["ok"]]
    return {"ok": not bad, "items": bad, "total": len(rows), "title": (sc or {}).get("title", "")}


def net_wait_for(job: dict, project: str, cmd: str) -> bool:
    """Задание ждёт связь (диалог «встать в очередь»): строка в консоль и ожидание без предела до восстановления или
    «Прервать». → True, если связь вернулась и команду можно запускать."""
    import conn_gate as GATE
    v = net_check_command(project, cmd)
    if v.get("ok", True):
        return True
    why = "; ".join(GATE.reason_line(r) for r in v["blocked"])
    with JOBS_LOCK:
        job_push(job, f"⏳ {cmd}: нужное недоступно — {why}. Стою в очереди и начну сам, когда связь вернётся.")
    job["waiting"] = True
    started = time.time()
    wait: dict = {}
    ok = GATE.wait_restored(lambda: net_check_command(project, cmd, hold=True),
                            stop=job["cancel"], poll=RR.NET_POLL_S, result=wait)
    job["waiting"] = False
    job["net_wait_ms"] = max(0, int(round(float(wait.get("waited_s") or 0) * 1000)))
    if job["cancel"].is_set():
        ok = False                           # «Прервать» пришло одновременно с возвращением связи: человек главнее
    with JOBS_LOCK:
        job_push(job, f"✓ связь вернулась (ждали {int(time.time() - started)} с) — запускаю" if ok
                 else "■ ожидание прервано: команда не запускалась")
    return ok


def net_required(project: str):
    """Что нужно делу выбранного проекта — его включённые источники и провайдеры моделей; без проекта — None."""
    if not project or not os.path.isfile(os.path.join(project, "aurora.config.yaml")):
        return None
    try:
        import conn_gate as GATE
    except ImportError:
        return None
    try:
        return GATE.required_for(project, net_service())
    except Exception:  # noqa: BLE001 — сводка важнее разбора проекта
        return None


def net_state(project: str = "") -> dict:
    """Раздел «Проверка соединения»: настройка с отпечатком файла, сводка и пределы формы. Сеть не трогает."""
    import connectivity as CN
    svc = net_service()
    cfg = svc.config()
    return {"config": cfg, "stamp": CN.file_stamp(KIT), "snapshot": svc.snapshot(net_required(project)),
            "path": str(CN.config_path(KIT) or ""), "error": cfg.get("error", ""),
            "runtime": net_runtime(),
            "limits": {"probes": CN.MAX_PROBES, "interval": CN.LIMITS["interval"], "timeout": CN.LIMITS["timeout"],
                       "fail_after": CN.LIMITS["fail_after"], "ok_after": CN.LIMITS["ok_after"],
                       "quorum": CN.LIMITS["quorum"]},
            "defaults": dict(CN.DEFAULTS), "types": list(CN.PROBE_TYPES), "aggregates": list(CN.AGGREGATES),
            "policies": list(CN.POLICIES), "internet": CN.INTERNET}


def net_brief(project: str = "") -> dict:
    """Короткая сводка для значка в шапке: включено ли, состояние, какие профили лежат."""
    NET_CTX["project"] = project
    snap = net_service().snapshot(net_required(project))
    return {"enabled": snap["enabled"] or bool(snap.get("error")), "state": snap["state"], "reasons": snap["reasons"],
            "down": [r["name"] for r in snap["profiles"] if r.get("required") and r["state"] == "offline"],
            "error": bool(snap.get("error"))}


def net_save(payload: dict) -> dict:
    """Записать настройку соединений целиком (профили, probe, правила, политика). Кит — один на машину."""
    import connectivity as CN
    cfg = payload.get("config")
    if not isinstance(cfg, dict):
        return {"ok": False, "code": "bad_config", "error": "настройка не разобрана"}
    # Слепка нет в запросе — страница устарела или это не страница: для существующего файла это конфликт, а не разрешение.
    expect = payload.get("expect")
    res = CN.save(KIT, cfg, expect if isinstance(expect, str) else "", replace_broken=payload.get("replace") is True)
    if res.get("ok"):
        net_service().config()
    return res


def net_probe(payload: dict) -> dict:
    """«Проверить»: черновик probe из формы (ничего не пишет), сохранённый probe или профиль, либо всё сразу."""
    import connectivity as CN
    svc = net_service()
    draft = payload.get("draft")
    if isinstance(draft, dict):
        settings = payload.get("settings") if isinstance(payload.get("settings"), dict) else None
        return {"result": CN.try_probe(draft, settings)}
    pid = str(payload.get("probe") or "")
    if pid:
        saved = next((p for p in svc.config().get("probes") or [] if p.get("id") == pid), None)
        if saved is None:
            return {"result": {"ok": False, "problems": [{"code": "unknown_probe", "where": "probe",
                                                          "text": "такого probe нет в сохранённой настройке"}]}}
        return {"result": CN.try_probe({k: v for k, v in saved.items() if k != "profile"}, svc.config().get("settings"))}
    only = str(payload.get("profile") or "") or None
    svc.check(only=only, budget=None, force=True)
    return {"snapshot": svc.snapshot(net_required(str(payload.get("project") or "")))}


def net_runtime() -> dict:
    """Чем запущена панель и что записано в runtime: для подписи «кто не доверяет сертификату»."""
    try:
        import aurora_runtime as RT
        st = RT.status()
        rt = st.get("runtime") or {}
        return {"process": st.get("process_python") or "", "effective": st.get("effective_python") or "",
                "install": rt.get("install") or "",
                "process_install": RT.detect_install(st.get("process_python") or ""),
                "needs_reload": bool(st.get("needs_reload"))}
    except Exception:  # noqa: BLE001 — раздел связи важнее подписи
        return {}


def net_tls(payload: dict) -> dict:
    """Диагностика: какой из найденных Python доверяет сертификату адреса."""
    import aurora_runtime as RT
    return RT.certificate_trust(str(payload.get("url") or ""))


def net_access(project: str, lang: str = "") -> dict:
    """Группа «Режим доступа источников» в «Настройках проекта»: источники с режимами, слепок блока, профили."""
    import conn_gate as GATE
    out = GATE.access_state(project)
    titles = data_catalogue(lang or DEFAULT_LANG).get("connectors") or {}
    for src in out["sources"]:
        src["title"] = (titles.get(src["module"]) or {}).get("title") or src["title"]
    out["profiles"] = [p["name"] for p in net_service().config().get("profiles") or []]
    return out


def net_access_save(project: str, payload: dict, lang: str = "") -> dict:
    """Записать блок `source_access:` конфига проекта; остальной конфиг не тронут."""
    import conn_gate as GATE
    expect = payload.get("expect")
    res = GATE.save_access(project, payload.get("access"), expect if isinstance(expect, str) else "",
                           replace_lossy=payload.get("replace_lossy") is True)
    if res.get("ok"):
        res["state"] = net_access(project, lang)
    return res


def ingest_settings(project: str) -> dict:
    """Группа «Извлечение знаний из вложений» в «Настройках проекта»: настройки, умолчания и слепок раздела."""
    import ingest_config as IC
    return IC.state(project)


def ingest_settings_save(project: str, payload: dict) -> dict:
    """Записать раздел `ingest:` конфига проекта; остальной конфиг не тронут, устаревший слепок — отказ."""
    import ingest_config as IC
    expect = payload.get("expect")
    res = IC.save(project, payload.get("settings"), expect if isinstance(expect, str) else "")
    if res.get("ok"):
        res["state"] = IC.state(project)
    return res


def connector_roles(project: str, lang: str = "") -> dict:
    """Коннекторы ролей проекта (трекер задач, вики): кто активен и почему, из кого выбрать, слепок блока `connectors:`."""
    import connector_ops as CO
    out = CO.state(project)
    titles = data_catalogue(lang or DEFAULT_LANG).get("connectors") or {}
    for row in out["roles"].values():
        for c in row["choices"]:
            c["title"] = (titles.get(c["id"]) or {}).get("title") or c["title"]
    return out


def connector_roles_save(project: str, payload: dict, lang: str = "") -> dict:
    """Записать блок `connectors:` конфига проекта; остальной конфиг не тронут, устаревший слепок — конфликт (409)."""
    import connector_ops as CO
    res = CO.save(project, payload.get("roles"), payload.get("expect"))
    if res.get("ok"):
        res["state"] = connector_roles(project, lang)
    return res


def task_options(project: str, q: dict) -> dict:
    """Типы задач и эпики проекта трекера для формы задачи документа: из кэша на час, `fresh=1` — заново."""
    import task_doc as TD
    return TD.options(project, (q.get("project_key") or [""])[0], (q.get("fresh") or [""])[0] == "1")


def task_doc_state(project: str, q: dict, lang: str = "") -> dict:
    """Блок «Задача» документа (`path`) или будущего документа вида (`kind`): трекер, умолчания вида и коннектора, блок
    `task:` шапки, уже заведённая задача и слепок файла — по нему «Сохранить» пишет блок тем же путём, что редактор."""
    import task_doc as TD
    rel = (q.get("path") or [""])[0]
    text, digest = "", ""
    if rel:
        cur = file_read(project, rel)
        if cur.get("error"):
            return cur
        text, digest = cur["text"], cur["digest"]
    out = TD.doc_state(project, rel, (q.get("kind") or [""])[0], text)
    titles = data_catalogue(lang or DEFAULT_LANG).get("connectors") or {}
    tr = out["tracker"]
    tr["title"] = (titles.get(tr["id"]) or {}).get("title") or tr["title"]
    return dict(out, path=rel, digest=digest)


def task_doc_save(project: str, payload: dict) -> dict:
    """«Сохранить» блока «Задача»: блок `task:` в шапку документа той же записью, что у редактора «Файлов» — слепок
    (`expect`) обязателен, файл изменился на диске — 409 и ничего не записано."""
    import task_doc as TD
    rel = str(payload.get("path") or "")
    cur = file_read(project, rel)
    if cur.get("error"):
        return cur
    expect = payload.get("expect")
    if not isinstance(expect, str) or not expect or expect != cur["digest"]:
        return {"conflict": True, "error": "файл изменился на диске с момента открытия"}
    task = payload.get("task") if isinstance(payload.get("task"), dict) else {}
    new = TD.with_task(cur["text"], task)
    if new == cur["text"]:
        return {"ok": True, "digest": cur["digest"], "unchanged": True, "task": TD.task_block(new)}
    res = file_write(project, rel, new, expect=expect)
    if res.get("ok"):
        res["task"] = TD.task_block(new)
    return res


def task_create(project: str, payload: dict) -> dict:
    """«Создать задачу» для документа — та же логика, что `ship:task --apply`."""
    import task_doc as TD
    over = payload.get("task") if isinstance(payload.get("task"), dict) else {}
    res = TD.run(project, str(payload.get("path") or ""), apply=True, over=over)
    res.pop("lines", None)
    return res


def net_commands(project: str) -> dict:
    """Зависимости команд для закладки «Команды»: что нужно (VPN-профили, модель, источники) и работает ли без сети."""
    import conn_gate as GATE
    deps = GATE.load_deps()
    sources = GATE.source_instances(project) if project else []
    providers = GATE.models_used()
    out = {}
    for cmd in deps:
        req = GATE.command_requirements(cmd, project, deps, sources, providers)
        d = GATE.deps_of(cmd, deps)
        out[cmd] = {"types": req["types"], "profiles": req["profiles"], "llm": req["llm"],
                           "llm_profiles": req["llm_profiles"], "llm_internet": req["llm_internet"],
                           "internet": req["internet"],
                           "offline": req["offline_capable"], "variant": req["offline_variant"],
                           "modules": d["requires_sources"], "sources": [x["id"] for x in req["sources"]]}
    return {"commands": out}


def corrections_state(project: str) -> dict:
    """Исправления человека: сколько действует и сколько под вопросом.

    Под вопросом — не «сломалось», а «источник обновился после того, как человек написал
    исправление». Само противоречие видит только человек: движок называет повод и ждёт
    решения, а не решает сам. Пока не ответили, исправление продолжает действовать —
    снимать проверенное по подозрению значит менять его на неподтверждённое.
    """
    script = os.path.join(project, engine_dir(project), "scripts", "kb_corrections.py")
    folder = os.path.join(project, "Raw", "corrections")
    if not os.path.isfile(script) or not os.path.isdir(folder):
        return {"count": 0, "ask": 0, "items": []}
    try:
        r = subprocess.run([python_executable(), script, "--check"], cwd=project,
                           capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=120)
    except (OSError, subprocess.SubprocessError):
        return {"count": 0, "ask": 0, "items": []}
    items = []
    for line in (r.stdout or "").splitlines():
        m = re.match(r"^- `([^`]+)` → \[\[([^\]]+)\]\]", line.strip())
        if m:
            items.append({"name": m.group(1), "card": m.group(2)})
    total = len([f for f in os.listdir(folder)
                 if f.endswith(".md") and not f.startswith("_")])
    return {"count": total, "ask": len(items), "items": items[:50]}


def graph_state(project: str, rebuild: bool = False) -> dict:
    """Граф базы из кэша, с отметкой, когда он посчитан.

    Показываем из локального кэша: обход базы на живом проекте — это
    полторы тысячи карточек и несколько секунд, а экран, который открывается через
    несколько секунд, человек открывать перестанет. Отметка времени и кнопка пересчёта
    честнее, чем свежесть любой ценой: видно, насколько картинка отстала.
    """
    path = storage_path(project, "graph.json")
    script = os.path.join(project, engine_dir(project), "scripts", "kb_graph.py")

    def build() -> str:
        """Пересчитать. Пустая строка — получилось; иначе причина словами."""
        if not os.path.isfile(script):
            return "в проекте нет kb_graph.py — обновите движок проекта"
        before = os.path.getmtime(path) if os.path.isfile(path) else 0
        try:
            r = subprocess.run([python_executable(), script, "--cards-json", path,
                                "--allow-dirty"],
                               cwd=project, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=600)
        except (OSError, subprocess.SubprocessError) as e:
            return f"граф не посчитался: {e}"
        if os.path.isfile(path) and os.path.getmtime(path) > before:
            return ""
        tail = (r.stderr or r.stdout or "").strip()
        # Отставший движок проекта — самый частый случай, и argparse объясняет его так,
        # что человек идёт искать поломку в панели. Называем причину.
        if "unrecognized arguments" in tail and "--cards-json" in tail:
            return ("движок проекта не умеет строить граф базы: обновите его — "
                    "«Версия» → «Обновить движок проекта»")
        return "граф не посчитался: " + (tail[-300:] or "причина неизвестна")

    why = build() if (rebuild or not os.path.isfile(path)) else ""
    try:
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
    except (OSError, ValueError):
        # Кэш — производная, а не работа человека: битый файл чиним сами, а не
        # заставляем удалять его руками. Один раз: если и пересчёт не помог — говорим.
        why = why or build()
        try:
            with open(path, encoding="utf-8") as f:
                data = json.load(f)
        except (OSError, ValueError) as e:
            return {"error": why or f"кэш графа не прочитан: {e}"}
    if why:
        # Пересчёт сорвался, но прежняя картинка есть — отдаём её и говорим, что она
        # прежняя. Потерять рабочий граф из-за неудачной кнопки хуже, чем показать
        # вчерашний.
        data["stale_reason"] = why
    data["when"] = mtime_stamp(path)
    return data


# --------------------------------------------------------------------------- языки

DEFAULT_LANG = "ru"


def languages() -> list:
    """Какие языки есть. Новый язык = новый файл в `cockpit/i18n/`, править сервер и
    панель для этого не нужно — тот же приём, что у тем оформления."""
    out = []
    if not os.path.isdir(I18N_DIR):
        return out
    for f in sorted(os.listdir(I18N_DIR)):
        if not f.endswith(".json"):
            continue
        try:
            with open(os.path.join(I18N_DIR, f), encoding="utf-8") as fh:
                data = json.load(fh)
        except (OSError, ValueError):
            continue
        out.append({"id": f[:-5], "name": data.get("_name") or f[:-5],
                    "keys": len([k for k in data if not k.startswith("_")])})
    return out


def i18n_catalogue(lang: str) -> dict:
    """Каталог строк одного языка плюс список доступных.

    Ключа нет в переводе — панель берёт русский, а не пустоту и не имя ключа: половина
    экрана на английском хуже, чем весь экран по-русски.
    """
    lang = os.path.basename(lang or DEFAULT_LANG)
    path = os.path.join(I18N_DIR, lang + ".json")
    warning = ""
    if not os.path.isfile(path):
        path, lang = os.path.join(I18N_DIR, DEFAULT_LANG + ".json"), DEFAULT_LANG
    try:
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
    except (OSError, ValueError) as e:
        # Битый каталог откатываем целиком и называем причину. Молча оставить его
        # выбранным значило бы показать русский экран под именем другого языка —
        # человек решил бы, что перевода просто нет, и чинить бы не стал.
        warning = f"каталог «{lang}» не разобран ({e}) — показан русский"
        data, lang = {}, DEFAULT_LANG
    base = data
    if lang != DEFAULT_LANG:
        try:
            with open(os.path.join(I18N_DIR, DEFAULT_LANG + ".json"), encoding="utf-8") as f:
                base = {**json.load(f), **data}
        except (OSError, ValueError):
            pass
    # Строки модулей приезжают в том же каталоге: раздел несёт свои надписи сам, а
    # панель собирает их в один словарь при запуске. Ключ ядра главнее одноимённого
    # ключа модуля — иначе чужой раздел мог бы переписать надписи всей панели.
    strings = {}
    for m in modules():
        if m.get("error"):
            continue
        strings.update(module_strings(m["id"], DEFAULT_LANG))
        if lang != DEFAULT_LANG:
            strings.update(module_strings(m["id"], lang))
    strings.update(base)
    return {"lang": lang, "strings": strings, "languages": languages(),
            "default": DEFAULT_LANG, "warning": warning}


def data_catalogue(lang: str) -> dict:
    """Тексты, которые отдаёт сам сервер, — на языке интерфейса: {раздел: {ключ: текст}}.

    Строки интерфейса живут в `cockpit/i18n/<язык>.json`, а описания 91 команды, названия
    скинов и маршруты — это данные, и пришли они из реестра на русском. Перевод лежит
    рядом, в `cockpit/i18n/data/<язык>.json`: новый язык — новый файл. Ключа нет — остаётся
    русский оригинал, как и в каталоге строк: неполный перевод не прячет текст.
    """
    lang = os.path.basename(lang or DEFAULT_LANG)
    if lang == DEFAULT_LANG:
        return {}
    try:
        with open(os.path.join(I18N_DIR, "data", lang + ".json"), encoding="utf-8") as f:
            data = json.load(f)
    except (OSError, ValueError):
        return {}
    return {k: v for k, v in data.items() if not k.startswith("_") and isinstance(v, dict)}


def request_lang(q: dict) -> str:
    """Язык, который просит страница: `?lang=en`. Не язык — русский, а не ошибка."""
    lang = ((q.get("lang") or [""])[0] or "").strip().lower()
    return lang if re.fullmatch(r"[a-z]{2,3}", lang) else DEFAULT_LANG


# Сообщения сервера — «error», «why», «note» в ответах — пишутся по-русски в одном месте
# кода и показываются человеку как есть. Переводятся они в одной точке, перед отправкой:
# перевод — `data/<язык>.json` → `messages`, ключ — сама русская строка, где каждая
# подстановка записана как `{}` (так её видит `kit_i18n.message_skeletons`). Строка с
# подстановками ищется по образцу: что подставлено — берётся из русского текста и тоже
# переводится, если это сообщение (причина отказа вложена в «Маршрут не начат: …»).
MESSAGE_KEYS = ("error", "why", "note", "warning", "hint", "wait", "python_error", "readonly")
# Причины runtime приходят из `aurora_runtime`/`agent_core` и тоже показываются человеку.
# Держим их отдельно: общий перечень ключей сверяется с `kit_i18n.MESSAGE_KEYS`.
MESSAGE_EXTRA = ("reason", "fallback_why")
MESSAGE_LISTS = ("errors", "warns", "blocker_why", "notes", "warn")  # находки доктора и предупреждения раздела: список сообщений под одним ключом
_MATCHERS: dict = {}


def _cause_messages(lang: str) -> dict:
    """Тексты причин сбоя вызова модели: русский образец → перевод. Их пишет таблица причин движка
    (`agent_core.CAUSES`, поля `ru` и `en`), поэтому отдельного перевода в каталоге данных у них нет."""
    if lang != "en":
        return {}
    try:
        import agent_core as AG
    except ImportError:
        return {}
    skel = lambda t: re.sub(r"\{\w+\}", "{}", t).strip()          # noqa: E731
    out = {}
    for row in AG.CAUSES.values():
        if row.get("en"):
            out[skel(row["ru"])] = skel(row["en"])
        if row.get("label") and row.get("label_en"):
            out[row["label"]] = row["label_en"]
    # сведение «у другого пользователя этой машины есть установка» за любой причиной области venv
    note = getattr(AG, "OTHERS_NOTE", None)
    if note:
        out[skel("{}" + note["ru"])] = skel("{}" + note["en"])
    # Причины операций коннекторов и задачи документа — свои таблицы того же вида (`ru`, `en`).
    for name in CAUSE_TABLES:
        try:
            rows = getattr(importlib.import_module(name), "CAUSES", {})
        except ImportError:
            continue
        out.update({skel(row["ru"]): skel(row["en"]) for row in rows.values() if row.get("en")})
    return out


CAUSE_TABLES = ("connector_ops", "task_doc")     # модули движка с таблицей причин `CAUSES` (ru и en)


def _message_matchers(lang: str):
    """[(образец, перевод)] для языка: сначала строки без подстановок, потом по длине."""
    if lang not in _MATCHERS:
        table = dict(data_catalogue(lang).get("messages") or {})
        table.update(_cause_messages(lang))
        exact = {k: v for k, v in table.items() if "{}" not in k}
        pattern = []
        for k, v in table.items():
            if "{}" in k:
                rx = "(.*?)".join(re.escape(part) for part in k.split("{}"))
                pattern.append((len(k), re.compile(rx, re.S), v))
        pattern.sort(key=lambda x: -x[0])
        _MATCHERS[lang] = (exact, [(rx, v) for _n, rx, v in pattern])
    return _MATCHERS[lang]


def translate_message(text: str, lang: str, depth: int = 0) -> str:
    """Сообщение сервера на языке интерфейса; не нашлось — как есть, по-русски."""
    if lang == DEFAULT_LANG or not isinstance(text, str) or depth > 3:
        return text
    exact, patterns = _message_matchers(lang)
    if text in exact:
        return exact[text]
    for rx, template in patterns:
        m = rx.fullmatch(text)
        if m:
            vals = [translate_message(g, lang, depth + 1) for g in m.groups()]
            return re.sub(r"\{\}", lambda _m, it=iter(vals): next(it, ""), template)
    return text


def translate_payload(payload, lang: str, depth: int = 0):
    """Ответ сервера с переведёнными сообщениями: только значения под ключами сообщений."""
    if lang == DEFAULT_LANG or depth > 6:
        return payload
    if isinstance(payload, dict):
        out = {}
        for k, v in payload.items():
            if (k in MESSAGE_KEYS or k in MESSAGE_EXTRA) and isinstance(v, str):
                out[k] = translate_message(v, lang)
            elif k in MESSAGE_LISTS and isinstance(v, list):
                out[k] = [translate_message(x, lang) if isinstance(x, str) else x for x in v]
            else:
                out[k] = translate_payload(v, lang, depth + 1)
        return out
    if isinstance(payload, list):
        return [translate_payload(v, lang, depth + 1) for v in payload]
    return payload


def _tr_text(text, table: dict):
    """Точное совпадение, иначе — по началу: ключ, оканчивающийся на «: », переводит приставку."""
    if not isinstance(text, str) or not text or not table:
        return text
    if text in table:
        return table[text]
    for k, v in table.items():
        if k.endswith(": ") and text.startswith(k):
            return v + text[len(k):]
    return text


def localized_environment(env: dict, lang: str) -> dict:
    """Что стоит на машине — с пояснениями «что даёт» на языке интерфейса."""
    tr = data_catalogue(lang).get("install") or {}
    if not tr:
        return env
    return {**env, "items": [{**i, "name": _tr_text(i["name"], tr),
                              "enables": _tr_text(i["enables"], tr),
                              "install": _tr_text(i.get("install"), tr)} for i in env["items"]]}


def localized_extras(state: dict, lang: str) -> dict:
    """Надстройки движка: пояснение и сообщение о сбое сети — на языке интерфейса."""
    tr = data_catalogue(lang).get("install") or {}
    if not tr:
        return state
    return {**state, "extras": [{**x, "enables": _tr_text(x.get("enables"), tr),
                                 "error": _tr_text(x.get("error"), tr)}
                                for x in state.get("extras", [])]}


def localized_sources(data: dict, lang: str) -> dict:
    """Модули источников: название и описание коннектора — из его перевода, если он есть.

    Не только они: манифест несёт и пояснения полей настройки, способа входа и роли в базе
    (`settings[].what`, `auth.what`, `role_what`). Их перевод — по самому русскому тексту,
    как у маршрутов: одна фраза встречается у нескольких коннекторов.
    """
    cat = data_catalogue(lang)
    tr = cat.get("connectors") or {}
    texts = cat.get("connector_texts") or {}
    if not tr and not texts:
        return data

    def say(text):
        return texts.get(text) or text

    def one(m):
        t = tr.get(m.get("id") or m.get("module") or "") or {}
        out = {**m, "title": t.get("title") or m.get("title"), "what": t.get("what") or m.get("what")}
        if m.get("role_what"):
            out["role_what"] = say(m["role_what"])
        if isinstance(m.get("auth"), dict) and m["auth"].get("what"):
            out["auth"] = {**m["auth"], "what": say(m["auth"]["what"])}
        if isinstance(m.get("settings"), list):
            out["settings"] = [{**s, "what": say(s["what"])} if isinstance(s, dict) and s.get("what") else s
                               for s in m["settings"]]
        return out
    return {**data, "installed": [one(m) for m in data.get("installed", [])],
            "instances": [({**i, "title": (tr.get(i.get("module") or "") or {}).get("title")
                            or i.get("title")}) for i in data.get("instances", [])]}


def localized_kinds(data: dict, lang: str) -> dict:
    """Реестр видов артефактов: названия видов, которые дал движок, — на языке интерфейса.

    Название вида, заведённое человеком в конфиге проекта, не трогается: переводится только то,
    что совпадает с названием из движка (`make_kinds.KNOWN`) — по идентификатору вида.
    """
    tr = data_catalogue(lang).get("kinds") or {}
    if not tr or "kinds" not in data:
        return data
    known = data.get("known") or {}
    kinds = {}
    for k, rec in (data.get("kinds") or {}).items():
        if tr.get(k) and rec.get("title") == known.get(k):
            rec = {**rec, "title": tr[k]}
        kinds[k] = rec
    # Причины состояния скрипта приходят кодами: русский текст остаётся для ru, английский собирается здесь.
    scripts = data.get("scripts") or {}
    if lang != "ru" and scripts:
        why_en = {"missing": "no script", "no-meta": "no fingerprints: the script was added or moved by hand",
                  "prompt-changed": "the publishing prompt changed after the script was built",
                  "template-changed": "the page skeleton changed after the script was built",
                  "script-changed": "the script itself changed after it was built",
                  "no-script-sha": "the fingerprints have no script hash"}
        scripts = {k: ({**st, "why": "; ".join(why_en.get(c, c) for c in st.get("why_codes") or [])}
                       if st.get("why_codes") else st) for k, st in scripts.items()}
    docx = data.get("docx") or {}
    if lang != "ru" and docx:
        why_en = {
            "missing": "not built yet",
            "example-missing": "the example file is missing",
            "template-missing": "the template file is missing",
            "example-changed": "the example changed after the reference was built",
            "template-changed": "the template changed after the reference was built",
            "reference-changed": "the reference file changed after it was built",
            "meta-invalid": "the reference metadata cannot be read",
            "meta-missing": "there are no fingerprints: the script was added by hand",
            "plan-invalid": "the plan does not match the W5 schema",
            "plan-changed": "the plan changed after it was built",
            "plan-missing": "the plan file cannot be read",
            "checks-missing": "the docx_checks file is missing",
            "checks-invalid": "the docx_checks file cannot be read",
            "checks-changed": "docx_checks changed after the script was built",
            "source-missing": "the plan source is missing",
            "source-changed": "the plan source changed after it was built",
            "required-missing": "the document lacks required sections",
            "no-source": "there is no source document",
            "no-checks": "docx_checks is not set",
            "no-sections": "the document has no headings",
            "invalid": "the Word files did not pass validation",
            "stale": "the inputs changed",
        }
        translated = {}
        for kind, pair in docx.items():
            row = {}
            for which in ("reference", "script"):
                state = (pair or {}).get(which) or {}
                row[which] = ({**state, "why": "; ".join(why_en.get(c, c) for c in state.get("why_codes") or [])}
                              if state.get("why_codes") else state)
            translated[kind] = row
        docx = translated
    return {**data, "known": {k: tr.get(k) or v for k, v in known.items()}, "kinds": kinds,
            "scripts": scripts, "docx": docx}


def kinds_for_client(data: dict, auth=None) -> dict:
    """`/api/kinds` для удалённого токена без локальных Word-статусов.

    Сам реестр видов удалённому MCP нужен (`/api/kinds` входит в REMOTE_READ_PATHS),
    а `docx` — состояние файлов на этой машине: эталон, план и их отпечатки. Оно
    остаётся только сессии панели; локальный запрос без токена (`auth is None`) его видит.
    """
    if auth is not None and getattr(auth, "kind", "") != "session" and "docx" in data:
        return {k: v for k, v in data.items() if k != "docx"}
    return data


def localized_skins(rows: list, lang: str) -> list:
    """Названия и описания скинов на языке интерфейса; ключ — имя файла без `.css`."""
    tr = data_catalogue(lang).get("skins") or {}
    return [{**r, "name": (tr.get(r["id"]) or {}).get("name") or r["name"],
             "about": (tr.get(r["id"]) or {}).get("about") or r["about"]} for r in rows]


def localized_scenarios(routes: list, lang: str) -> list:
    """Маршруты с текстами на языке интерфейса. Перевод — по самому русскому тексту.

    Ключ — исходная строка из `scenarios.txt`: одна и та же фраза стоит в нескольких
    маршрутах, и переводится она один раз. Правили русский текст — перевод по нему
    перестал находиться, и `kit:i18n --check` называет эту строку, а экран до тех пор
    показывает русскую (неполный перевод не прячет текст).
    """
    tr = data_catalogue(lang).get("scenarios") or {}
    if not tr:
        return routes

    def one(text):
        return tr.get(text) or text
    out = []
    for r in routes:
        steps = []
        for s in r["steps"]:
            s = dict(s)
            if s.get("why"):
                s["why"] = one(s["why"])
            if s.get("manual"):
                s["title"] = one(s["title"])
            steps.append(s)
        out.append({**r, "title": one(r["title"]), "when": one(r["when"]), "steps": steps})
    return out


def localized_commands(rows: list, lang: str) -> list:
    """Реестр команд на языке интерфейса: описание команды, пояснения флагов и их значений.

    Пояснение флага пишется один раз — в `--help` самого скрипта, по-русски, — и переводится
    здесь по самому тексту (`flags`), метапеременные вроде «ПУТЬ» — по таблице `flag_args`.
    Нет перевода — остаётся русский оригинал: неполный перевод не прячет текст.
    """
    data = data_catalogue(lang)
    names, helps, metas = (data.get("commands") or {}, data.get("flags") or {},
                           data.get("flag_args") or {})
    if not (names or helps or metas):
        return rows

    def meta(text):
        return metas.get(text) or text
    return [{**r, "what": names.get(r["cmd"]) or r["what"],
             "flag_help": {f: helps.get(h) or h for f, h in (r.get("flag_help") or {}).items()},
             "flag_args": {f: meta(a) for f, a in (r.get("flag_args") or {}).items()},
             "args": " ".join(meta(t) for t in (r.get("args") or "").split())
                     if isinstance(r.get("args"), str) else r.get("args")} for r in rows]


# ------------------------------------------------------------------- git проекта

def git_out(project: str, *args, timeout: int = 60) -> tuple:
    """(код, stdout, stderr) от git в проекте. Ни один вызов не идёт через оболочку."""
    try:
        r = subprocess.run(["git", "-C", project, *args], capture_output=True,
                           text=True, encoding="utf-8", errors="replace", timeout=timeout)
        return r.returncode, (r.stdout or "").strip(), (r.stderr or "").strip()
    except (OSError, subprocess.SubprocessError) as e:
        return 1, "", str(e)


def git_file_state(project: str, rel: str) -> str:
    """Состояние одного файла: изменён, новый, зафиксирован или вне git.

    `--ignored` обязателен: без него `git status` молчит и про чистый файл, и про файл
    в `.gitignore` — и панель объявляла «зафиксирован» то, чего в git нет вовсе. Человек
    правил бы такой файл в уверенности, что работа под защитой истории. Найдено на живом
    проекте: `Workspaces/*` закрыт `.gitignore`, а редактор показывал «зафиксирован».
    """
    rc, out, _ = git_out(project, "status", "--porcelain", "--ignored=matching", "--", rel)
    if rc != 0:
        return "нет git"
    if not out:
        return "зафиксирован"
    code = out[:2]
    if code.startswith("!"):
        return "вне git (.gitignore)"
    if "?" in code:
        return "новый"
    return "изменён"


def git_state(project: str) -> dict:
    """Что не зафиксировано и насколько разошлись с удалённым.

    Панель годами писала человеку «сделайте коммит», не умея его сделать. При этом
    двенадцать скриптов движка отказываются работать по незакоммиченному дереву — и
    правка одной карточки блокировала `kb:reset`, `kb:fix`, `kb:moc`, `kb:schema`.
    Для человека, который не открывает терминал, это тупик, а не защита.
    """
    if not os.path.isdir(os.path.join(project, ".git")):
        return {"repo": False, "why": "проект не под git — фиксировать нечего"}
    rc, out, _ = git_out(project, "status", "--porcelain")
    rows = []
    for line in out.splitlines():
        if len(line) < 4:
            continue
        code, path = line[:2], line[3:].strip().strip('"')
        rows.append({"path": path, "new": "?" in code, "code": code.strip()})
    _, branch, _ = git_out(project, "branch", "--show-current")
    _, remote, _ = git_out(project, "remote")
    ahead = 0
    if branch and remote:
        rc2, cnt, _ = git_out(project, "rev-list", "--count", f"@{{u}}..HEAD")
        ahead = int(cnt) if rc2 == 0 and cnt.isdigit() else 0
    return {"repo": True, "branch": branch, "dirty": rows[:200], "count": len(rows),
            "remotes": remote.split() if remote else [], "ahead": ahead,
            "hook": hook_mode(project)}


def hook_mode(project: str) -> str:
    """Режим pre-commit: по нему понятно, чего ждать от фиксации."""
    path = os.path.join(project, ".git", "hooks", "pre-commit")
    text = read_text(path, limit=4000) if os.path.isfile(path) else ""
    if "aurora" not in text:
        return "нет"
    return next((m for m in ("ratchet", "block", "warn") if f"режим: {m}" in text), "?")


def git_commit(project: str, message: str, paths: list = None,
               skip_ratchet: bool = False) -> dict:
    """Зафиксировать. `skip_ratchet` снимает ТОЛЬКО храповик.

    Не `--no-verify`: он снял бы заодно `commit-msg`, который не пускает внутренние
    названия в историю. Пропустить проверку качества базы — решение человека; выпустить
    имя заказчика в git — необратимая утечка, и её обходной кнопкой не открывают.
    """
    message = " ".join((message or "").split())
    if not message:
        return {"error": "без сообщения коммита фиксировать нельзя: через месяц по такой "
                         "истории не понять, что произошло"}
    if not os.path.isdir(os.path.join(project, ".git")):
        return {"error": "проект не под git"}
    add = (["add", "--"] + list(paths)) if paths else ["add", "-A"]
    rc, _, err = git_out(project, *add)
    if rc != 0:
        return {"error": f"git add: {err[:400]}"}
    rc, out, _ = git_out(project, "diff", "--cached", "--name-only")
    if rc == 0 and not out:
        return {"error": "нечего фиксировать: изменений в дереве нет"}
    env = dict(os.environ)
    if skip_ratchet:
        env["AURORA_SKIP_RATCHET"] = "1"
        message += "\n\n[храповик пропущен из панели]"
    try:
        r = subprocess.run(["git", "-C", project, "commit", "-m", message],
                           capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=300, env=env)
    except (OSError, subprocess.SubprocessError) as e:
        return {"error": str(e)}
    tail = ((r.stdout or "") + "\n" + (r.stderr or "")).strip()
    if r.returncode != 0:
        # Узнаём храповик по названию его же обхода: текст отказа менялся («плотность
        # ошибок» → «в том, что вы коммитите, ошибок N — они ваши»), и привязка к тексту
        # отвалилась молча. Панель переставала предлагать «зафиксировать всё равно» ровно
        # тогда, когда это нужно, и показывала человеку сырой вывод хука.
        # `AURORA_SKIP_RATCHET` хук называет ровно там, где отказ можно снять; отказ по
        # внутренним названиям снимается иначе (`--no-verify`) и сюда не попадает.
        return {"error": "коммит не прошёл", "tail": tail[-1500:],
                "ratchet": "AURORA_SKIP_RATCHET" in tail}
    _, head, _ = git_out(project, "rev-parse", "--short", "HEAD")
    return {"ok": True, "commit": head, "tail": tail[-800:]}


def git_push(project: str, remote: str = "") -> dict:
    """Отправить. Отказ показываем целиком: у push свои причины падать — нет сети,
    чужие изменения, нет прав, — и молчаливая неудача здесь опаснее, чем у сохранения:
    человек уверен, что работа уехала."""
    if not os.path.isdir(os.path.join(project, ".git")):
        return {"error": "проект не под git"}
    if GS.load_saved(project):
        # Настроен раздел «Git» — отправляем его путём: тем же входом (токен, ключ,
        # сертификат), что и кнопка раздела, и с той же записью в журнал проекта.
        res = GS.push(project, do_commit=False)
        if res["ok"]:
            return {"ok": True, "remote": GS.load(project)["remote"], "tail": res["summary"]}
        prob = res.get("problem") or {}
        return {"error": f"{prob.get('title', 'отправка не прошла')} — {prob.get('fix', '')}",
                "tail": prob.get("raw", ""), "code": prob.get("code", "")}
    _, remotes, _ = git_out(project, "remote")
    names = remotes.split()
    if not names:
        return {"error": "у проекта нет удалённого репозитория — отправлять некуда"}
    target = remote if remote in names else names[0]
    rc, out, err = git_out(project, "push", target, timeout=300)
    tail = (out + "\n" + err).strip()
    if rc != 0:
        return {"error": f"отправка не прошла ({target})", "tail": tail[-1500:]}
    return {"ok": True, "remote": target, "tail": tail[-800:] or "уже всё отправлено"}

# ----------------------------------------------------- Git проекта: раздел «Git»

GITAUTO = None


def git_auto():
    """Автоматика Git. Без main() — не тикающая: события и решения работают, тика нет."""
    global GITAUTO
    if GITAUTO is None:
        GITAUTO = GITA.GitAuto(sys.modules[__name__], lambda: find_projects(load_roots()))
    return GITAUTO


def git_auto_wanted(project: str, action: str, trigger: str) -> bool:
    """Маршруту: обновлять ли проект перед ним и отправлять ли после."""
    try:
        return GITA.GitAuto.wanted(GS.load_saved(project, own_repo=True), action, trigger)
    except Exception:  # noqa: BLE001 — сломанная настройка Git не роняет маршрут
        return False


def gitsync_state(project: str) -> dict:
    """Всё для раздела «Git»: состояние, настройка (секреты — маской), журнал действий."""
    return {"status": GS.status(project), **GS.masked_settings_view(project),
            "log": GS.read_log(project, 40), "last": GS.read_last(project),
            "modules": {m: GS.module_state(m, Path(KIT)) for m in GS.PROVIDERS},
            "options": {"providers": list(GS.PROVIDERS), "auths": list(GS.AUTHS),
                        "strategies": list(GS.STRATEGIES), "update_on": list(GS.UPDATE_ON),
                        "push_on": list(GS.PUSH_ON), "placeholders": list(GS.PLACEHOLDERS),
                        "min_every": GS.MIN_EVERY},
            "ticking": GITAUTO is not None and getattr(GITAUTO, "started", False)}


def code_index_state(project: str) -> dict:
    """Индекс кода по репозиториям: что построено и сколько сущностей. Только чтение."""
    import code_repos as CREPO
    from aurora_common import engine_dir
    import codeidx.store as CIDX
    try:
        clean, _probs = CREPO.check(CREPO.read_repos(project))
        rows = []
        for name in clean:
            path = os.path.join(project, engine_dir(project), "cache", "code", name, "index.sqlite")
            row = {"name": name, "built": os.path.isfile(path)}
            if row["built"]:
                with CIDX.Store(path) as st:
                    row.update(st.status())
            rows.append(row)
        return {"repos": rows}
    except Exception as e:  # noqa: BLE001 — сломанный индекс не роняет раздел
        return {"repos": [], "failed": f"{type(e).__name__}: {e}"[:300]}


def code_find_state(project: str, text: str, kind: str = "", limit: int = 30) -> dict:
    """Поиск по индексам всех репозиториев раздела «Код». Только чтение."""
    import code_repos as CREPO
    from aurora_common import engine_dir
    import codeidx.query as CQ
    import codeidx.store as CIDX
    clean, _probs = CREPO.check(CREPO.read_repos(project))
    rows, missing = [], []
    for name in clean:
        path = os.path.join(project, engine_dir(project), "cache", "code", name, "index.sqlite")
        if not os.path.isfile(path):
            missing.append(name)
            continue
        with CIDX.Store(path) as st:
            for rec in CQ.find(st, text, kind=kind, limit=max(1, limit)):
                rows.append({"repo": name, **rec})
    return {"query": text, "results": rows[:max(1, limit)], "missing": missing}


def code_artifacts_state(project: str, lang: str = "ru") -> dict:
    """Виды артефактов по коду из TemplatesCode/PromptCode: что включено и куда пишется."""
    try:
        import code_artifacts as CA
        rows, problems = CA.check(project)
        out = []
        for rec in rows.values():
            row = {k: v for k, v in rec.items() if k != "body"}
            row["title"] = rec["title_en"] if lang == "en" else rec["title"]
            for field in ("template_path", "prompt_path"):
                try:
                    row[field] = os.path.relpath(row[field], project)
                except ValueError:
                    pass
            out.append(row)
        return {"kinds": out, "problems": problems,
                "digest": CA.overrides_digest(project),
                "overrides": CA.read_overrides(project)}
    except Exception as e:  # noqa: BLE001 — сломанный реестр не роняет раздел
        return {"kinds": [], "problems": [{"kind": "", "field": "", "code": "failed",
                                           "message": f"{type(e).__name__}: {e}"[:300]}]}


def code_artifacts_save(project: str, kinds, expect: str = "", lang: str = "ru") -> tuple:
    """Сохранить проектные переопределения видов Code; устаревший слепок — 409."""
    try:
        import code_artifacts as CA
        res = CA.save(project, kinds if isinstance(kinds, dict) else None, str(expect or ""))
    except Exception as e:  # noqa: BLE001 — форма получает причину, а не оборванный ответ
        return {"ok": False, "code": "failed", "error": f"{type(e).__name__}: {e}"[:300]}, 400
    if not res.get("ok"):
        return res, 409 if res.get("conflict") else 400
    # Настройки видов изменились: кэш полного состояния «Код» больше не правда.
    # Без этого следующая отрисовка возвращала старые галочки, и сохранение
    # выглядело так, будто ни на что не влияет.
    with _CODE_STATE_LOCK:
        _CODE_STATE_CACHE.pop(project, None)
        _CODE_STATE_GEN[project] = _CODE_STATE_GEN.get(project, 0) + 1
    return {**res, "state": code_artifacts_state(project, lang)}, 200


def _code_groups_state(project: str) -> dict:
    """Метаданные GitLab-групп без сети: URL, выбранные, known и слепок формы."""
    try:
        import code_groups as CG
        return CG.state(project)
    except Exception as e:  # noqa: BLE001 — сломанный блок групп не роняет весь раздел Code
        return {"groups": [], "digest": "", "problems": [{"name": "", "field": "", "code": "failed",
                                                           "message": f"{type(e).__name__}: {e}"[:300]}]}


def code_pack_state(project: str, story: str = "", lang: str = "ru") -> dict:
    """Пакет требований истории: список историй и, если назван номер, сам пакет. Только чтение."""
    try:
        import code_pack as CP
        stories = CP.list_stories(project)
        pack = CP.build_pack(project, story) if story else None
        return {"stories": stories, "pack": pack}
    except Exception as e:  # noqa: BLE001 — сломанный источник не роняет раздел
        return {"stories": [], "pack": None,
                "error": f"{type(e).__name__}: {e}"[:300]}


def _code_state_full(project: str, lang: str = "ru") -> dict:
    """Раздел «Код»: реестр репозиториев (вход — маской), его слепок для формы, замечания к записанному и состояние
    клонов без сети — то же, что печатает `code:status`. Числа считает движок, раздел их только показывает."""
    import code_repos as CREPO
    st = CREPO.state(project)
    try:
        import code_sync as CSYNC
        status = CSYNC.status(project)
    except Exception as e:  # noqa: BLE001 — сломанный клон не роняет раздел: форма реестра нужна, чтобы его починить
        status = {"repos": [], "failed": f"{type(e).__name__}: {e}"[:300]}
    by = {r["name"]: r for r in status.get("repos") or []}
    for row in st["repos"]:
        row["status"] = by.get(row["name"]) or {}
    if status.get("failed"):
        st["status_failed"] = status["failed"]
    try:
        cfg = net_service().config()
        st["profiles"] = [str(x.get("name")) for x in cfg.get("profiles") or [] if isinstance(x, dict) and x.get("name")]
    except Exception:  # noqa: BLE001 — без проверки соединений режимы доступа выбираются без списка профилей
        st["profiles"] = []
    st["index"] = code_index_state(project)
    st["artifacts"] = code_artifacts_state(project, lang)
    st["groups"] = _code_groups_state(project)
    return st


def _code_state_fallback(project: str, error: str) -> dict:
    """Минимальное состояние, когда полный расчёт упал: панель перестаёт опрашивать.

    Раньше исключение в фоне глоталось: кэш оставался пустым, `code_state` снова
    возвращал `loading: true`, и панель опрашивала сломанный проект вечно. Теперь
    ошибка кэшируется как готовое состояние с `loading: false` и текстом причины.
    """
    try:
        import code_repos as CREPO
        st = CREPO.state(project)
    except Exception:  # noqa: BLE001 — даже реестр не прочитался: отдаём пустой скелет
        st = {"repos": [], "digest": "", "problems": [],
              "options": {"providers": [], "auths": []}}
    st["index"] = {"repos": []}
    st["artifacts"] = {"kinds": [], "problems": [], "digest": "", "overrides": {}}
    st["groups"] = {"groups": [], "digest": "", "problems": []}
    st["profiles"] = []
    st["loading"] = False
    st["failed"] = error
    return st


def _code_state_bg(project: str, lang: str = "ru", gen: int | None = None) -> None:
    """Фоновый расчёт полного состояния «Код»: кладёт результат в кэш и снимает флаг занятости."""
    try:
        st = _code_state_full(project, lang)
        at = time.time()
    except Exception as e:  # noqa: BLE001 — фоновый поток не должен ронять панель
        st = _code_state_fallback(project, f"{type(e).__name__}: {e}"[:300])
        # Не долбить сломанный проект каждые три секунды: повтор через 30 с.
        at = time.time() - _CODE_STATE_TTL + 30.0
    with _CODE_STATE_LOCK:
        # Пока считали, человек сохранил настройки: старый результат уже не правда.
        # Не кладём его в кэш, иначе следующая отрисовка вернёт прежние галочки.
        if gen is not None and _CODE_STATE_GEN.get(project, 0) != gen:
            _CODE_STATE_BUSY.pop(project, None)
            return
        _CODE_STATE_CACHE[project] = {"state": st, "at": at}
        _CODE_STATE_BUSY.pop(project, None)


def code_state(project: str, lang: str = "ru") -> dict:
    """Раздел «Код»: форма отдаётся сразу, тяжёлый расчёт идёт в фоне.

    Если кэш свежий — возвращается он. Иначе отдаётся базовое состояние с `loading: True`
    и запускается фоновый поток, который положит полный результат в кэш. Панель
    опрашивает `/api/code`, пока `loading` не сменится на готовое состояние.
    """
    import code_repos as CREPO
    now = time.time()
    with _CODE_STATE_LOCK:
        entry = _CODE_STATE_CACHE.get(project)
        busy = _CODE_STATE_BUSY.get(project)
    if entry and now - entry["at"] < _CODE_STATE_TTL:
        return entry["state"]
    # Кэш устарел или его нет: базовое состояние сразу, полный расчёт — в фоне.
    st = CREPO.state(project)
    st["index"] = {"repos": []}
    st["artifacts"] = {"kinds": [], "problems": [], "digest": "", "overrides": {}}
    st["groups"] = _code_groups_state(project)
    st["profiles"] = []
    st["loading"] = True
    if not busy:
        with _CODE_STATE_LOCK:
            _CODE_STATE_BUSY[project] = True
            gen = _CODE_STATE_GEN.get(project, 0)
        threading.Thread(target=_code_state_bg, args=(project, lang, gen), daemon=True).start()
    return st


def code_action(action: str, project: str, payload: dict) -> tuple:
    """Записи раздела «Код» → (ответ, код HTTP). Реестр пишется только со слепком (`expect`), расхождение — 409."""
    import code_repos as CREPO
    if action == "repos":
        expect = payload.get("expect", "")
        res = CREPO.save(project, payload.get("repos") if isinstance(payload.get("repos"), dict) else None,
                         expect if isinstance(expect, str) else None, payload.get("credentials"))
        if res.get("ok"):
            # Реестр изменился: старый снимок состояния больше не годится.
            with _CODE_STATE_LOCK:
                _CODE_STATE_CACHE.pop(project, None)
                _CODE_STATE_GEN[project] = _CODE_STATE_GEN.get(project, 0) + 1
            res = {**res, "state": code_state(project)}
        return res, (200 if res.get("ok") else 409 if res.get("conflict") else 500 if res.get("failed") else 400)
    if action == "check":
        return CREPO.check_remote(project, str(payload.get("name") or ""), payload.get("repo") or {},
                                  payload.get("credentials") if isinstance(payload.get("credentials"), dict) else None), 200
    return {"error": "неизвестный маршрут"}, 404


def code_group_action(action: str, project: str, payload: dict) -> tuple:
    """GitLab-группы Code: discovery и сохранение выбора. Сеть только в discovery."""
    try:
        import code_groups as CG
        url = str(payload.get("url") or "").strip()
        name = str(payload.get("name") or "").strip()
        if not name and url:
            name = url.rstrip("/").rsplit("/", 1)[-1]
            if name.lower().endswith(".git"):
                name = name[:-4]
        why = CG.name_problem(name)
        if why:
            return {"ok": False, "error": why, "field": "name"}, 400
        include = payload.get("include_subgroups", True)
        if isinstance(include, str):
            include = include.strip().lower() not in ("false", "0", "no", "off", "")
        if action == "discover":
            if not url:
                return {"ok": False, "error": "url_required", "field": "url"}, 400
            res = CG.discover(project, name, url, bool(include), payload.get("credentials"))
        elif action == "save":
            projects = payload.get("projects")
            res = CG.save_selection(project, name, url, payload.get("selected") or [],
                                    bool(include), str(payload.get("repo_expect") or ""),
                                    payload.get("credentials"),
                                    projects if isinstance(projects, list) else [])
        else:
            return {"error": "неизвестный маршрут"}, 404
        if res.get("ok"):
            with _CODE_STATE_LOCK:
                _CODE_STATE_CACHE.pop(project, None)
                _CODE_STATE_GEN[project] = _CODE_STATE_GEN.get(project, 0) + 1
        code = 200 if res.get("ok") else 409 if res.get("conflict") else 400
        return res, code
    except Exception as e:  # noqa: BLE001 — форма получает причину, а не оборванный ответ
        return {"ok": False, "error": "failed", "detail": f"{type(e).__name__}: {e}"[:300]}, 400


def code_detect_action(project: str, payload: dict) -> tuple:
    """Одна ссылка Code: репозиторий или группа GitLab. Сеть только на чтение."""
    try:
        import code_groups as CG
        res = CG.detect(project, str(payload.get("text") or ""), payload.get("credentials"))
        return res, 200
    except Exception as e:  # noqa: BLE001 — форма получает причину, а не оборванный ответ
        return {"ok": False, "error": "failed", "detail": f"{type(e).__name__}: {e}"[:300]}, 400


def cert_action(url: str, payload: dict) -> dict:
    """Сертификат сервера по адресу: показать отпечаток или довериться ему по отпечатку (на этой машине)."""
    https = GS.https_origin(url)
    if not https:
        return {"ok": False, "error": "сертификат проверяется только у адреса https://"}
    if payload.get("action") == "trust":
        return {**GS.save_cert(https, str(payload.get("sha256") or "")), "scope": "machine"}
    info = GS.cert_info(https)
    info.pop("pem", None)
    return info


def gitsync_cert(project: str, payload: dict) -> dict:
    """Сертификат сервера проекта: показать отпечаток или довериться ему по отпечатку."""
    s = GS.load(project)
    url = str(payload.get("url") or s.get("instance") or GS.repo_url(s, GS.cred_load(project)))
    https = GS.https_origin(url)
    if payload.get("action") == "trust" and payload.get("scope") != "machine" and https:
        # Сервер проекта: доверие ещё и записывается в настройку Git проекта, если он под git.
        return GS.trust_cert(project, https, str(payload.get("sha256") or ""),
                             str(payload.get("remote") or "") or None)
    return cert_action(url, payload)


def gitmods_state(fresh: bool = False) -> dict:
    """Модули Git-провайдеров для «Установки»: что стоит, что в ките, что на GitHub."""
    try:
        slug, branch, _web = kit_repo()
        gh = GS.github_versions(slug, branch, fresh)
    except Exception as e:  # noqa: BLE001 — без сети список всё равно показывается
        return {"modules": GS.module_rows(Path(KIT), {}),
                "error": f"GitHub не ответил: {str(e)[:160]}"}
    return {"modules": GS.module_rows(Path(KIT), gh)}


# ----------------------------------------------------------- боты проекта: «Боты»

def bots_state(project: str) -> dict:
    """Всё для раздела «Боты»: боты с расписанием и итогом, что можно выбрать в боте."""
    rows = BOTS.list_bots(project)
    for b in rows:
        b["id"] = BOTS.bot_id(project, b["file"])
    return {"bots": rows, "mcp": BOTS.mcp_names(project), "skills": BOTS.skill_names(project),
            "roles": BOTS.llm_roles(), "choices": BOTS.model_choices(),
            "projects": [{"slug": p["slug"], "name": p["name"]}
                         for p in BOTS.knowledge_projects()],
            "presets": [{"id": i, "cron": c} for i, c in BOTS.PRESETS], "dir": BOTS.BOTS_DIR}


def bot_file(project: str, rel: str) -> dict:
    bot = BOTS.read(project, rel)
    if not bot:
        return {"error": "бота нет"}
    return {"file": bot["file"], "meta": bot["meta"], "body": bot["body"],
            "problems": BOTS.validate(project, bot["meta"], bot["body"]),
            "schedule": BOTS.schedule(bot["meta"]), "last": BOTS.last_run(project, bot["file"]),
            "id": BOTS.bot_id(project, bot["file"]), "mtime": bot["mtime"]}


def _bot_cron_mark(project: str, rel: str) -> None:
    """Сохранённый бот с расписанием: прошедшую минуту его расписания не догоняем."""
    task = next((t for t in CRON.bot_tasks([{"path": project, "name": ""}]) if t["bot"] == rel), None)
    if task:
        CRON.mark_bot_past(task)


def bots_action(action: str, project: str, payload: dict) -> dict:
    """Правка ботов из раздела. Пишется только `bots/*.md` проекта."""
    rel = str(payload.get("file") or "")
    name = str(payload.get("name") or "")
    if action == "validate":
        meta = BOTS.clean_meta(payload.get("meta") or {})
        return {"problems": BOTS.validate(project, meta, str(payload.get("body") or "")),
                "schedule": BOTS.schedule(meta)}
    if action == "save":
        res = BOTS.write(project, rel, payload.get("meta") or {}, str(payload.get("body") or ""))
        if res.get("ok"):
            _bot_cron_mark(project, res["file"])
        return res
    if action == "create":
        return BOTS.create(project, name)
    if action == "example":
        res = BOTS.create_example(project)
        if res.get("ok"):
            _bot_cron_mark(project, res["file"])
        return res
    if action == "duplicate":
        return BOTS.duplicate(project, rel, name)
    if action == "rename":
        return BOTS.rename(project, rel, name)
    if action == "delete":
        return BOTS.delete(project, rel)
    return {"ok": False, "error": "нет такого действия"}


# ----------------------------------------------------------- профили рабочего места

# Профиль — набор того, что человек видит: разделы панели и сценарии. Это видимость, а не
# права: скрытое остаётся рабочим (расписание Cron и запуск маршрута из терминала не
# зависят от профиля). Пресеты ролей — файлы `cockpit/profiles/<id>.json` в ките, выбор —
# `local/profile.json` на машине (`{"id": "..."}`). Профиль «all» — «всё, как есть»:
# он задан кодом, файла не требует, и им становится любой неясный выбор.
ALL_PROFILE = "all"


def _profile_all() -> dict:
    return {"id": ALL_PROFILE, "name": "Всё", "about": "Все разделы и сценарии кита",
            "modules": None, "scenarios": None}


def _text_lists(m: dict, key: str, pre: str, warn: list):
    """Список строк из поля профиля: нет поля — None («без ограничения»); не строки отброшены."""
    if key not in m:
        return None
    items = [x for x in m[key] if isinstance(x, str) and x.strip()]
    if len(items) != len(m[key]):
        if not items:       # ни одной годной строки: список непустой, но смысла не несёт — как «поля нет»
            warn.append("%s: в списке «%s» нет ни одной непустой строки — поле не применено" % (pre, key))
            return None
        warn.append("%s: в списке «%s» не только непустые строки — лишнее отброшено" % (pre, key))
    return items


def profiles() -> list:
    """Профили: «all» из кода и пресеты `cockpit/profiles/*.json` — тем же приёмом, что разделы.

    Манифест читает общий загрузчик (`load_manifest`, вид `profile`, режим «мягкий»); имя файла
    без `.json` и есть `id`. Битый пресет не роняет панель: запись `{id, error}`; поле не того
    типа — пресет поднимается с умолчанием поля, причина в `warn` записи. Файл `all.json`
    имя «all» не перебивает: оно занято кодом.
    """
    out = [_profile_all()]
    if not os.path.isdir(PROFILES_DIR):
        return out
    for fname in sorted(os.listdir(PROFILES_DIR)):
        name, ext = os.path.splitext(fname)
        man = os.path.join(PROFILES_DIR, fname)
        if ext != ".json" or not os.path.isfile(man):
            continue
        if name == ALL_PROFILE:
            out.append({"id": name, "error": "имя «all» занято профилем «всё» — файл не используется"})
            continue
        m, rep = load_manifest(man, "profile", lenient=True)
        if m is None:
            out.append({"id": name, "error": (rep or ["манифест не принят"])[0]})
            continue
        if m.get("id") != name:
            out.append({"id": name, "error": "в манифесте другой id — имя файла и id обязаны совпадать"})
            continue
        warn = list(rep)
        pre = "profile «%s»" % name
        if not isinstance(m["name"], (str, dict)) or not m["name"]:
            out.append({"id": name, "error": "пустое name — у профиля должно быть название"})
            continue
        item = {"id": name, "name": m["name"], "about": m.get("about", ""),
                "modules": _text_lists(m, "modules", pre, warn),
                "scenarios": _text_lists(m, "scenarios", pre, warn)}
        if warn:
            item["warn"] = warn
        out.append(item)
    return out


def _unknown_module_ids(row: dict) -> list:
    """Предупреждения о `id` в `modules` пресета, которым не соответствует ни одна папка `cockpit/modules`.

    Поле `modules` прячет разделы, поэтому опечатка («Work» вместо «work») прячет всё: без строки
    человек не поймёт, почему меню опустело. Сверка здесь, а не в загрузчике: папки разделов
    знает только панель. Встроенные разделы в списке не нужны — профиль их не трогает.
    """
    ids = row.get("modules")
    if not ids:
        return []
    try:
        known = {n for n in os.listdir(MODULES_DIR) if os.path.isfile(os.path.join(MODULES_DIR, n, "module.json"))}
    except OSError:
        return []
    out = []
    for i in dict.fromkeys(ids):      # дубль id — одна строка, не две
        if i not in known:
            out.append("profile «%s»: «%s» в modules — не раздел из cockpit/modules (встроенные разделы профиль не прячет)"
                       % (row["id"], i))
    return out


def _unknown_scenario_ids(row: dict) -> list:
    """Предупреждения о `id` в `scenarios` пресета, которым не соответствует ни один маршрут `scenarios.txt`.

    Опечатка в списке молча прятала бы маршрут от роли, которой он нужен: строка говорит об этом вслух.
    """
    ids = row.get("scenarios")
    if not ids:
        return []
    known = {r["id"] for r in all_scenarios()}
    out = []
    for i in dict.fromkeys(ids):      # дубль id — одна строка, не две
        if i not in known:
            out.append("profile «%s»: «%s» в scenarios — не маршрут из cockpit/scenarios.txt" % (row["id"], i))
    return out


def feature_on(name: str) -> bool:
    """Включён ли флаг в `local/features.json` машины. Нет файла, он не читается, флага нет — выключен."""
    try:
        with open(FEATURES_FILE, "rb") as f:
            data = json.loads(f.read(1 << 16).decode("utf-8-sig"))
    except (OSError, ValueError):
        return False
    return isinstance(data, dict) and data.get(name) is True


def feature_set(name: str, on) -> dict:
    """Включить или выключить флаг на этой машине; остальные флаги файла не трогаются.

    Файл `local/` закрыт `.gitignore` и обновлением кита не затрагивается: флаг переживает обновление
    и не попадает в git проекта. Незнакомое имя флага не пишется.
    """
    if name not in FEATURES:
        return {"ok": False, "error": "неизвестная возможность: %s" % name}
    try:
        with open(FEATURES_FILE, "rb") as f:
            data = json.loads(f.read(1 << 16).decode("utf-8-sig"))
        if not isinstance(data, dict):
            data = {}
    except (OSError, ValueError):
        data = {}
    data[name] = bool(on)
    try:
        os.makedirs(os.path.dirname(FEATURES_FILE) or ".", exist_ok=True)
        write_text_atomic(FEATURES_FILE, json.dumps(data, ensure_ascii=False, indent=2) + "\n")
    except OSError as e:
        return {"ok": False, "error": "не удалось записать local/features.json: %s" % e}
    return {"ok": True, "name": name, "enabled": bool(on)}


def profile_choose(want) -> dict:
    """Записать выбор роли в `local/profile.json`. При выключенном флаге не пишет ничего."""
    if not feature_on("profiles"):
        return {"ok": False, "error": "роли для профилей выключены: включите их в разделе «Разработка»"}
    ok_ids = {p["id"] for p in profiles() if "error" not in p}
    if not isinstance(want, str) or want not in ok_ids:
        return {"ok": False, "error": "нет такого профиля среди принятых пресетов: %s" % (want,)}
    try:
        os.makedirs(os.path.dirname(PROFILE_FILE) or ".", exist_ok=True)
        write_text_atomic(PROFILE_FILE, json.dumps({"id": want}, ensure_ascii=False) + "\n")
    except OSError as e:
        return {"ok": False, "error": "не удалось записать local/profile.json: %s" % e}
    return {"ok": True, "active": want}


def active_profile() -> dict:
    """Профиль этой машины: запись `local/profile.json`; без неё и при любой неясности — «all».

    Нет файла, он не читается, нет `id`, пресета с таким `id` нет или он отвергнут — берётся
    «all», а причина (кроме «файла нет», это обычное состояние) — в поле `warn`. Исключений
    не бросает: выбор профиля не должен уронить панель. Флаг `profiles` выключен (по умолчанию) —
    всегда «all», а `local/profile.json` не читается вовсе.
    """
    base = dict(_profile_all(), warn=[])
    if not feature_on("profiles"):
        return base
    try:
        if not os.path.isfile(PROFILE_FILE):
            return base
        with open(PROFILE_FILE, "rb") as f:
            data = json.loads(f.read(1 << 16).decode("utf-8-sig"))
    except (OSError, ValueError) as e:
        base["warn"].append("local/profile.json не читается (%s) — взят профиль «all»" % e)
        return base
    want = data.get("id") if isinstance(data, dict) else None
    if not isinstance(want, str) or not want.strip():
        base["warn"].append("local/profile.json: нет поля id — взят профиль «all»")
        return base
    if want == ALL_PROFILE:
        return base
    row = next((p for p in profiles() if p["id"] == want), None)
    if row is None:
        base["warn"].append("профиль «%s» не найден среди пресетов — взят профиль «all»" % want)
        return base
    if "error" in row:
        base["warn"].append("профиль «%s» не принят: %s — взят профиль «all»" % (want, row["error"]))
        return base
    return dict(row, warn=list(row.get("warn", [])) + _unknown_module_ids(row) + _unknown_scenario_ids(row))


def profiles_state(lang: str) -> dict:
    """Ответ `/api/profiles`: пресеты кита, выбранный на машине, и всё непринятое строками `warn`.

    `enabled` — включены ли роли (флаг `profiles`). Выключены: только «all», без предупреждений
    пресетов и без чтения `local/profile.json` — поведение ровно как до ролей.
    """
    if not feature_on("profiles"):
        return {"profiles": localized_profiles([_profile_all()], lang), "active": ALL_PROFILE,
                "warn": [], "enabled": False}
    rows, act = profiles(), active_profile()
    warn = []
    for r in rows:
        if "error" in r:
            warn.append("профиль «%s» не принят: %s" % (r["id"], r["error"]))
        warn.extend(r.get("warn", []))
        if "error" not in r:
            warn.extend(_unknown_module_ids(r))
            warn.extend(_unknown_scenario_ids(r))
    # Предупреждения пресета выбранного профиля уже в строке пресета: второй раз их не берём.
    warn.extend(w for w in act["warn"] if w not in warn)
    return {"profiles": localized_profiles([r for r in rows if "error" not in r], lang),
            "active": act["id"], "warn": warn, "enabled": True}


def localized_profiles(rows: list, lang: str) -> list:
    """`[{id, name, about}]` на языке интерфейса: «all» — из каталога, пресет — из своего манифеста."""
    tr = data_catalogue(lang).get("profiles") or {}

    def pick(v):
        if isinstance(v, dict):
            return v.get(lang) or v.get(DEFAULT_LANG) or next(iter(v.values()), "")
        return v or ""
    return [{"id": r["id"],
             "name": (tr.get(r["id"]) or {}).get("name") or pick(r["name"]),
             "about": (tr.get(r["id"]) or {}).get("about") or pick(r.get("about"))} for r in rows]


# --------------------------------------------------------------- быстрый старт

def scenarios(all_routes: bool = False) -> list:
    """Сценарии рутинной работы, которые видит человек: последовательность шагов вместо поиска по 49 командам.

    Лежат в `cockpit/scenarios.txt` — обычный текст, который правит человек, а не код.
    Шаг без команды (строка с «-») — работа человека или ассистента: её панель не
    запускает, но и пропускать её в сценарии нечестно.

    Список режет профиль машины (`active_profile`): с `scenarios` в профиле остаются только
    названные маршруты, в прежнем порядке файла; профиль «all» оставляет всё. `all_routes=True`
    — без среза: так читает тот, кто запускает, а не показывает (расписание, терминал).
    """
    rows = all_scenarios()
    keep = None if all_routes else active_profile().get("scenarios")
    return rows if keep is None else [r for r in rows if r["id"] in keep]


def scenarios_payload(lang: str, everything: bool = False) -> list:
    """Маршруты для `/api/scenarios`. `everything` — все, скрытые профилем с пометкой `hidden`.

    Панель запускает маршруты по зашитому id (плитки «Починить», «Обновить базу»), возобновляет
    их и подписывает историю: профиль только прячет, поэтому ей нужен полный список, а показывает
    она лишь не помеченные. Без `everything` — то, что видит человек.
    """
    if not everything:
        return localized_scenarios(scenarios(), lang)
    shown = {r["id"] for r in scenarios()}
    return [r if r["id"] in shown else dict(r, hidden=True)
            for r in localized_scenarios(all_scenarios(), lang)]


def all_scenarios() -> list:
    """Все сценарии кита из `cockpit/scenarios.txt` — без среза по профилю."""
    path = os.path.join(KIT, "cockpit", "scenarios.txt")
    out, cur = [], None
    for line in read_text(path).splitlines():
        line = line.rstrip()
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        m = re.match(r"\[([\w-]+)\]\s*([^|]+?)\s*(?:\|\s*(.*))?$", line.strip())
        if m:
            # Третье поле заголовка — вкладка. Обслуживание базы и продуктивность это
            # разные занятия и разные дни: держать их в одном списке значит заставлять
            # искать нужное среди чужого.
            tail = [x.strip() for x in (m.group(3) or "").split("|")]
            # Третье поле — пометка «опасный» (1.188.1): маршрут сносит собранное на первом шаге, и повтор такого
            # маршрута с начала расписание не запускает.
            cur = {"id": m.group(1), "title": m.group(2).strip(),
                   "when": tail[0] if tail else "",
                   "group": (tail[1] if len(tail) > 1 else "") or "база",
                   "destructive": "опасный" in tail[2:],
                   "steps": []}
            out.append(cur)
            continue
        if cur is None:
            continue
        parts = [x.strip() for x in line.split("|")]
        if parts[0].startswith("-"):
            # третье поле — команда скилла для ассистента: панель её не запускает,
            # но человек должен видеть, что именно сказать модели
            cur["steps"].append({"manual": True, "title": parts[0].lstrip("- ").strip(),
                                 "why": parts[1] if len(parts) > 1 else "",
                                 "skill": parts[2] if len(parts) > 2 else ""})
        elif parts[0] in ("цикл:", "конец цикла"):
            # Полный цикл по партии вместо фаз по всей базе. Прогон, нарезанный фазами,
            # при остановке на середине оставляет карточки без типов, тезисов и связей —
            # то есть сотни ошибок и ноль пригодного знания. Цикл делает по партии всё:
            # разобрал, осмыслил, связал, посчитал доверие, закоммитил. Выключили в
            # любой момент — прибавленное осталось и годно.
            cur["steps"].append({"manual": False, "cycle": parts[0],
                                 "why": parts[1] if len(parts) > 1 else ""})
        else:
            step = {"manual": False, "cmd": parts[0],
                    "why": parts[1] if len(parts) > 1 else "",
                    "flags": (parts[2].split() if len(parts) > 2 else [])}
            if len(parts) > 3 and parts[3] == "хвост":
                # Шаг краткого хвоста (1.189.0): без модели; маршрут, остановленный на застое или сбое посреди цикла,
                # выполняет только такие шаги, чтобы база осталась согласованной и с доверием.
                step["lite"] = True
            cur["steps"].append(step)
    return out


# ------------------------------------------------------------------- о проекте

KIT_AUTHOR = "Vadim Gerasimov"     # автор кита: у установки из архива нет истории git, откуда его взять


def archive_info() -> dict:
    """Сведения о коммите кита без git: {commit, date, branch, tag}.

    Архив GitHub (zip «Source code») собирается `git archive`, и `.git_archival.txt` с атрибутом
    `export-subst` приезжает с подставленными хешем, датой и именами ссылок. В клоне там остаётся
    нераскрытый «$Format:…$» — тогда сведений нет, и кит спрашивает git."""
    info = {}
    for line in read_text(os.path.join(KIT, ".git_archival.txt"), limit=2000).splitlines():
        key, _, value = line.partition(":")
        info[key.strip()] = value.strip()
    node = info.get("node", "")
    if not re.fullmatch(r"[0-9a-f]{40}", node):
        return {"commit": "", "date": "", "branch": "", "tag": ""}
    refs = info.get("ref-names", "")
    branch = re.search(r"HEAD -> ([^,\s]+)", refs)
    tag = re.search(r"tag:\s*(v?\d[^,\s]*)", refs)
    return {"commit": node[:7], "date": info.get("node-date", "")[:10],
            "branch": branch.group(1) if branch else "", "tag": tag.group(1) if tag else ""}


def about() -> dict:
    """Факты о ките: откуда взялся, чья работа, что внутри. Из git, а у установки из архива — из самого
    кита: адрес репозитория и автор записаны в нём, коммит и дату приносит `.git_archival.txt`."""
    in_git = os.path.isdir(os.path.join(KIT, ".git"))

    def git(*args, default=""):
        # только git самого кита: архив, распакованный внутрь чужого репозитория, не должен
        # отдавать на странице его адрес, ветку и автора
        if not in_git:
            return default
        try:
            r = subprocess.run(["git", "-C", KIT, *args], capture_output=True,
                               text=True, encoding="utf-8", errors="replace", timeout=20)
            return r.stdout.strip() if r.returncode == 0 else default
        except Exception:
            return default
    remote = git("remote", "get-url", "origin")
    web = re.sub(r"^git@([^:]+):", r"https://\1/", remote).removesuffix(".git") if remote else kit_repo()[2]
    arch = archive_info()
    changelog = read_text(os.path.join(KIT, "CHANGELOG.md"), limit=8000)
    head = [l for l in changelog.splitlines() if l.startswith("## ")][:5]
    return {
        "kit": kit_version(), "ui": ui_version(), "path": KIT,
        "source": "git" if in_git else "archive",
        "repo": web,
        "branch": git("branch", "--show-current") or arch["branch"] or arch["tag"]
                  or ("" if in_git else KIT_BRANCH),
        "commit": git("rev-parse", "--short", "HEAD") or arch["commit"],
        "commit_date": git("log", "-1", "--format=%ad", "--date=short") or arch["date"],
        "author": git("log", "--reverse", "--format=%an", "-1") or KIT_AUTHOR,
        "license": "Apache-2.0" if os.path.isfile(os.path.join(KIT, "LICENSE")) else "—",
        "commands": registry_total(),
        "releases": [h[3:] for h in head],
    }


# Откуда кит берёт новую версию. Клон знает свой адрес сам (`origin`); кит, скачанный
# архивом, git не знает — тогда адрес отсюда. Свой форк — переменная AURORA_KIT_REPO.
KIT_REPO = "https://github.com/VVG-web/aurora-studio"
KIT_BRANCH = "master"
KIT_STATUS_TTL = 6 * 3600        # проверка — раз в шесть часов, а не на каждый вход
# Чего обновление не касается никогда: личное и рабочее, чего в поставке нет.
KIT_KEEP = ("local/", "Development/", ".git/", ".env", "cockpit/.")
INSTALL_MANIFEST = ".aurora-install.json"   # что поставил архив — чтобы убрать устаревшее


def _kit_git(*args, timeout: int = 120):
    # локаль git — нейтральная: текст его отказа («fatal: …») уходит в ответ панели как есть, и на русской машине он
    # попадал бы по-русски в английский режим (и менял бы разбор при локализованных сообщениях)
    return subprocess.run(["git", "-C", KIT, *args], capture_output=True, text=True, encoding="utf-8", errors="replace",
                          timeout=timeout, env={**os.environ, "LC_ALL": "C", "LANGUAGE": "C"})


def _vt(v: str) -> tuple:
    """«1.123.0» → (1, 123, 0): версии сравниваются числами, а не строками."""
    return tuple(int(x) for x in re.findall(r"\d+", v or "")[:3]) or (0,)


def _http_get(url: str, limit: int, timeout: int = 20) -> bytes:
    req = urllib.request.Request(url, headers={"User-Agent": "aurora-cockpit"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        data = r.read(limit + 1)
    if len(data) > limit:
        raise ValueError("ответ больше ожидаемого")
    return data


def issue_facts() -> dict:
    """Что подставить в форму обращения: адрес репозитория кита (форк — свой), ОС, Python.
    Имён проектов и путей здесь нет: обращение уходит в открытый репозиторий."""
    if "issue_facts" not in CACHE:
        try:
            web = kit_repo()[2]
        except Exception:  # noqa: BLE001 — без git и сети кнопка ведёт в кит по умолчанию
            web = KIT_REPO
        system = platform.system()
        CACHE["issue_facts"] = {
            "repo": web, "python": platform.python_version(),
            "os": {"Darwin": "macOS", "Windows": "Windows", "Linux": "Linux"}.get(system, "")}
    return CACHE["issue_facts"]


def kit_repo() -> tuple:
    """(владелец/репозиторий, ветка, веб-адрес) — откуда брать новую версию."""
    url = os.environ.get("AURORA_KIT_REPO", "")
    if not url and os.path.isdir(os.path.join(KIT, ".git")):
        r = _kit_git("remote", "get-url", "origin", timeout=15)
        url = r.stdout.strip() if r.returncode == 0 else ""
    m = re.search(r"github\.com[:/]+([^/\s]+/[^/\s]+?)(?:\.git)?/?$", url or "") \
        or re.search(r"github\.com/([^/]+/[^/]+)$", KIT_REPO)
    return m.group(1), KIT_BRANCH, f"https://github.com/{m.group(1)}"


def _notes_since(changelog: str, installed: str) -> list:
    """Заголовки выпусков новее установленного — «что нового» человеческими словами."""
    out = []
    for line in changelog.splitlines():
        if not line.startswith("## "):
            continue
        head = line[3:].strip()
        if _vt(head) > _vt(installed):
            out.append(head)
        elif _vt(head) != (0,):
            break                     # CHANGELOG идёт от новых к старым
    return out[:15]


_PY_HARD_RE = re.compile(r"^PYTHON_MIN_HARD\s*=\s*\(\s*(\d+)\s*,\s*(\d+)\s*\)", re.M)


def _python_refusal(common_src: str) -> str:
    """Отказ обновляться, если новой версии кита нужен Python новее того, на котором идёт панель.

    Порог читаем из `scripts/aurora_common.py` НОВОЙ версии (PYTHON_MIN_HARD) до записи
    файлов: иначе обновление молча ломало бы панель — новый процесс умирал бы на защите
    версии, а старый оставался жить и говорил «обновлено». Порог не разобран — не мешаем:
    проверка — страховка, а не замок. Пусто — обновляться можно.
    """
    m = _PY_HARD_RE.search(common_src or "")
    if not m:
        return ""
    need = (int(m.group(1)), int(m.group(2)))
    if tuple(sys.version_info[:2]) >= need:
        return ""
    import aurora_common as AC
    return ("Новая версия кита требует Python %d.%d+, а панель работает на Python %d.%d.%d. "
            "Кит не тронут: обновление ничего не изменило. %s"
            % (need + tuple(sys.version_info[:3]) + (AC.python_message() or AC.python_install_hint(),)))


def kit_update_status(fresh: bool = False) -> dict:
    """Есть ли новая версия кита: установленная, последняя, что нового.

    Спрашивает сам кит — человеку не нужно знать ни про git, ни про ветки. Клон узнаёт
    версию через `git fetch`, кит из архива — по файлу VERSION на GitHub. Ответ живёт
    шесть часов: панель проверяет при каждом старте, а сеть трогает редко.
    """
    installed = kit_version()
    cached = CACHE.get("kit_status")
    if (cached and not fresh and cached.get("installed") == installed
            and time.time() - cached.get("at", 0) < KIT_STATUS_TTL):
        return cached
    slug, branch, web = kit_repo()
    git_mode = os.path.isdir(os.path.join(KIT, ".git"))
    st = {"installed": installed, "mode": "git" if git_mode else "archive", "repo": web,
          "at": time.time()}
    try:
        if git_mode:
            branch = _kit_git("branch", "--show-current", timeout=15).stdout.strip() or branch
            f = _kit_git("fetch", "--quiet", "origin", branch)
            if f.returncode != 0:
                raise OSError((f.stderr or "").strip()[-200:] or "нет сети")
            latest = _kit_git("show", f"origin/{branch}:VERSION").stdout.strip()
            changelog = _kit_git("show", f"origin/{branch}:CHANGELOG.md").stdout
            common = _kit_git("show", f"origin/{branch}:scripts/aurora_common.py").stdout
        else:
            raw = f"https://raw.githubusercontent.com/{slug}/{branch}"
            latest = _http_get(raw + "/VERSION", 100).decode("utf-8", "replace").strip()
            changelog = _http_get(raw + "/CHANGELOG.md", 5_000_000).decode("utf-8", "replace")
            try:
                common = _http_get(raw + "/scripts/aurora_common.py", 5_000_000).decode("utf-8", "replace")
            except Exception:  # noqa: BLE001 — порог не узнали: проверит сам архив перед записью
                common = ""
    except Exception as e:
        st["error"] = f"не удалось узнать версию на GitHub: {str(e)[:200] or type(e).__name__}"
        return st
    if not latest:
        st["error"] = "на GitHub не нашлось файла VERSION — обновляться не из чего"
        return st
    newer = _vt(latest) > _vt(installed)
    # Установленная новее, чем в git, — выпуск не опубликован: он есть только на этой
    # машине, и пользователи его не получат. Автору это надо видеть, а не читать
    # «установлена последняя версия».
    st.update(latest=latest, newer=newer, unpublished=_vt(installed) > _vt(latest),
              notes=_notes_since(changelog, installed) if newer else [],
              busy=sorted({r.get("cmd", "") for r in running_now().values()}))
    if newer:
        st["python_error"] = _python_refusal(common)     # кнопка не должна вести в тупик
    CACHE["kit_status"] = st
    return st


def _came_from_upstream(branch: str) -> bool:
    """Все коммиты кита когда-то пришли с GitHub — своих правок в истории нет.

    Так бывает, когда историю на GitHub переписали (23.09.2026 из неё убирали внутреннее
    название): у клона она «разошлась», хотя человек ничего своего не делал. Узнаём это
    по журналу ссылки `origin/<ветка>`: текущая вершина — предок одной из прежних.
    """
    tips = _kit_git("reflog", "show", "--format=%H", f"refs/remotes/origin/{branch}").stdout.split()
    return any(_kit_git("merge-base", "--is-ancestor", "HEAD", sha).returncode == 0
               for sha in tips[:300])


def _update_git(st: dict) -> dict:
    branch = _kit_git("branch", "--show-current", timeout=15).stdout.strip()
    if not branch:
        return {"error": "кит не на ветке (detached HEAD) — обновите его через git вручную"}
    up = f"origin/{branch}"
    if _kit_git("merge-base", "--is-ancestor", "HEAD", up).returncode == 0:
        rewrite = False
    elif _came_from_upstream(branch):
        rewrite = True
    else:
        return {"error": "в ките есть свои коммиты, которых нет на GitHub, — обновление "
                         "кнопкой их бы потеряло. Обновите кит через git вручную"}
    notes = []
    dirty = [l for l in _kit_git("status", "--porcelain", "--untracked-files=no").stdout.splitlines()
             if l.strip()]
    if dirty:
        msg = f"aurora: правки перед обновлением до {st['latest']}"
        if _kit_git("stash", "push", "-m", msg).returncode != 0:
            return {"error": f"в ките изменены файлы ({len(dirty)}), и отложить их не вышло — "
                             "обновите через git вручную"}
        notes.append(f"ваши правки в файлах кита ({len(dirty)}) отложены: git stash «{msg}»")
    if rewrite:
        keep = f"aurora-backup/{st['installed']}-{utc_slug()}"
        _kit_git("branch", keep, "HEAD")
        r = _kit_git("reset", "--hard", up)
        notes.append(f"история на GitHub была переписана — прежнее состояние кита сохранено "
                     f"в ветке {keep}")
    else:
        r = _kit_git("merge", "--ff-only", up)
    if r.returncode != 0:
        return {"error": (r.stderr or r.stdout).strip()[-400:]}
    return {"ok": True, "how": "git", "notes": notes}


def _update_archive(st: dict) -> dict:
    """Кит из архива: скачать новую версию и заменить файлы поставки.

    Заменяется только то, что есть в архиве, — это и есть поставка. Личное (`local/`,
    `.env*`, `Development/`) в архив не попадает и не трогается. Каждый заменённый или
    убранный файл сначала копируется в `~/.aurora/kit-backup/<версия>-<время>/`: откатиться
    можно, скопировав его обратно. VERSION пишется последним — оборванное обновление
    повторяется с начала.
    """
    import io
    import zipfile
    slug, branch, _web = kit_repo()
    try:
        blob = _http_get(f"https://codeload.github.com/{slug}/zip/refs/heads/{branch}",
                         300_000_000, timeout=180)
        z = zipfile.ZipFile(io.BytesIO(blob))
    except zipfile.BadZipFile:
        return {"error": "GitHub отдал не архив — попробуйте позже"}
    except Exception as e:
        return {"error": f"не удалось скачать новую версию: {str(e)[:200]}"}
    files = {}
    for info in z.infolist():
        parts = info.filename.split("/", 1)
        if info.is_dir() or len(parts) != 2 or not parts[1]:
            continue
        rel = parts[1]
        if rel.startswith("/") or "\\" in rel or ":" in rel.split("/")[0] \
                or ".." in rel.split("/"):
            return {"error": f"в архиве подозрительный путь: {rel[:120]}"}
        dst_real = os.path.realpath(os.path.join(KIT, rel))
        if os.path.commonpath([os.path.realpath(KIT), dst_real]) != os.path.realpath(KIT):
            return {"error": f"в архиве путь вне кита: {rel[:120]}"}
        if not rel.startswith(KIT_KEEP):
            files[rel] = info
    if "VERSION" not in files:
        return {"error": "в скачанном архиве нет VERSION — это не кит Авроры"}
    new_ver = z.read(files["VERSION"]).decode("utf-8", "replace").strip()
    if _vt(new_ver) <= _vt(st["installed"]):
        return {"ok": True, "already": True}
    if "scripts/aurora_common.py" in files:       # до первой записи: порог Python новой версии
        refusal = _python_refusal(z.read(files["scripts/aurora_common.py"]).decode("utf-8", "replace"))
        if refusal:
            return {"error": refusal}
    backup = os.path.join(os.path.expanduser("~"), ".aurora", "kit-backup",
                          f"{st['installed']}-{utc_slug()}")
    saved = []

    def keep_copy(rel: str) -> None:
        dst = os.path.join(backup, rel)
        os.makedirs(os.path.dirname(dst), exist_ok=True)
        shutil.copy2(os.path.join(KIT, rel), dst)
        saved.append(rel)

    try:
        old = json.loads(read_text(os.path.join(KIT, INSTALL_MANIFEST)) or "{}").get("files", [])
    except ValueError:
        old = []
    changed = added = removed = 0
    for rel in sorted(files, key=lambda r: r == "VERSION"):     # VERSION — последним
        data = z.read(files[rel])
        dst = os.path.join(KIT, rel)
        if os.path.isfile(dst):
            with open(dst, "rb") as f:
                if f.read() == data:
                    continue
            keep_copy(rel)
            changed += 1
        else:
            added += 1
        os.makedirs(os.path.dirname(dst) or KIT, exist_ok=True)
        tmp = dst + ".aurora-new"
        with open(tmp, "wb") as f:
            f.write(data)
        if (files[rel].external_attr >> 16) & 0o111:
            os.chmod(tmp, 0o755)
        replace_file(tmp, dst)
    # Убираем только то, что прошлый архив поставил сам, а новый уже не везёт. Без списка
    # прошлой поставки не убираем ничего: чужой файл в папке кита — не наш.
    for rel in old:
        if rel not in files and not rel.startswith(KIT_KEEP) \
                and os.path.isfile(os.path.join(KIT, rel)):
            keep_copy(rel)
            os.remove(os.path.join(KIT, rel))
            removed += 1
    with open(os.path.join(KIT, INSTALL_MANIFEST), "w", encoding="utf-8") as f:
        json.dump({"version": new_ver, "files": sorted(files)}, f, ensure_ascii=False)
    return {"ok": True, "how": "archive", "changed": changed, "added": added,
            "removed": removed, "backup": backup if saved else "",
            "notes": ([f"заменённые файлы сохранены в {backup}"] if saved else [])}


def _refresh_kit_hooks() -> str:
    """Переставить устаревший pre-push кита после обновления. → строка для заметок (пусто — не трогали).

    Хук — копия текста в `.git/hooks/`, а не файл движка: обновление тянуло новый скрипт проверки
    и оставляло прежнюю защиту на машине. Сам скрипт знает, какой хук его, а какой чужой.
    """
    script = os.path.join(KIT, "scripts", "aurora_hooks.py")
    if not os.path.exists(os.path.join(KIT, ".git")) or not os.path.isfile(script):
        return ""
    try:
        cp = subprocess.run([python_executable(), script, "--refresh"], cwd=KIT, capture_output=True,
                            text=True, encoding="utf-8", errors="replace", timeout=60)
    except (OSError, subprocess.SubprocessError):
        return ""
    return cp.stdout.strip() if cp.returncode == 0 else ""


def kit_update() -> dict:
    """Обновить кит до последней версии с GitHub — одной кнопкой, без git и архивов вручную.

    Клон обновляется через git (история, переписанная на GitHub, не мешает — прежнее
    состояние уходит в запасную ветку), кит из архива — новым архивом. Во время прогона не
    обновляемся: прогон идёт кодом кита. После обновления панель перезапускает себя сама.
    """
    busy = running_now()
    if busy:
        names = ", ".join(sorted({r.get("cmd", "?") for r in busy.values()}))
        return {"error": f"сейчас идёт: {names} — обновление оборвало бы прогон. "
                         "Дождитесь конца или прервите его"}
    st = kit_update_status(fresh=True)
    if st.get("error"):
        return st
    if not st["newer"]:
        return {"ok": True, "already": True, "version": st["installed"]}
    if st.get("python_error"):
        return {"error": st["python_error"]}
    r = _update_git(st) if st["mode"] == "git" else _update_archive(st)
    if r.get("ok") and not r.get("already"):
        CACHE.pop("registry", None)
        CACHE.pop("kit_status", None)
        r.update({"from": st["installed"], "to": kit_version(), "restart": True})
        hooks = _refresh_kit_hooks()
        if hooks:
            r["notes"] = list(r.get("notes") or []) + [hooks]
    return r


# --------------------------------------------------------------- MCP машины

# MCP-серверы настраиваются один раз на кит (`<кит>/local/mcp.json`, форма стандартная) и
# общие для всех проектов. Проект про MCP не говорит ничего (BL-SEC-12): его `mcp.json` и
# раздел `mcp:` конфига движок не читает. В файле кита бывают токены: `env` у запускаемого сервера, `headers` и `auth` у сервера по
# адресу. Панель их принимает, но обратно не отдаёт никогда: вместо значения в браузер
# уходит маска, а маска, пришедшая обратно, значит «оставить как было». Файл лежит в
# `local/` — папка закрыта .gitignore и обновлением кита не трогается. Там же, ключом
# `permissions`, лежат права машины (запись в Jira). Маска, имена, роли и проверка серверов —
# общие с движком (`aurora_common`).
MCP_PERMISSIONS = ("jira_write",)


def kit_mcp_file() -> str:
    return os.path.join(KIT, "local", "mcp.json")


def mcp_servers_of() -> tuple:
    """(серверы, ошибка) из файла машины. Нет файла — пусто и без ошибки."""
    path = kit_mcp_file()
    if not os.path.isfile(path) or personal_kit_file(path):
        return {}, ""
    try:
        data = json.loads(read_text(path) or "{}")
    except ValueError as e:
        return {}, f"local/mcp.json не разобран: {e.msg}, строка {e.lineno}"
    servers = data.get("mcpServers") if isinstance(data, dict) else None
    if servers is None:
        return {}, ""
    if not isinstance(servers, dict):
        return {}, "в local/mcp.json поле mcpServers — не объект"
    return {k: v for k, v in servers.items() if isinstance(v, dict)}, ""


def mcp_permissions() -> dict:
    """Права машины из `local/mcp.json` (`permissions`): {имя: включено}."""
    return {name: kit_mcp_permission(name, KIT) for name in MCP_PERMISSIONS}


def mcp_mask(servers: dict) -> dict:
    """Копия серверов, где вместо каждого секрета (в том числе значения секретного флага в
    `args`) стоит маска. Её и видит браузер."""
    return {name: mcp_masked(spec) for name, spec in servers.items()}


def _mcp_arg_key(args: list, i: int):
    """Чьё значение скрыто маской в `args[i]`: сама строка (`--api-key=••••••`) или, у голой
    маски, имя флага перед ней."""
    if args[i] == MCP_MASK:
        return ("flag", args[i - 1] if i and isinstance(args[i - 1], str) else None)
    return args[i]


def mcp_unmask(servers: dict, old: dict, renamed: dict = None) -> str:
    """Маска → прежнее значение с диска, на месте. Вернёт ошибку, если восстанавливать нечего.

    Сервер переименовали — прежние значения ищутся под старым именем (`renamed`: новое →
    старое). Маска без сохранённого значения — это потерянный токен, и молча записать
    вместо него маску нельзя: сервер получил бы «••••••» вместо ключа и отказал бы уже в
    прогоне, где причину не найти.
    """
    renamed = renamed or {}
    for name, spec in servers.items():
        src = old.get(renamed.get(name, name)) or {}
        for key in MCP_SECRET_MAPS:
            vals = spec.get(key)
            if not isinstance(vals, dict):
                continue
            for k, v in list(vals.items()):
                if v == MCP_MASK:
                    was = (src.get(key) or {}).get(k) if isinstance(src.get(key), dict) else None
                    if was is None:
                        return (f"у сервера «{name}» значение {key}.{k} скрыто маской, а "
                                "сохранённого нет — впишите его")
                    vals[k] = was
        if spec.get("auth") == MCP_MASK:
            if not isinstance(src.get("auth"), str):
                return f"у сервера «{name}» значение auth скрыто маской, а сохранённого нет"
            spec["auth"] = src["auth"]
        args = spec.get("args")
        if isinstance(args, list) and any(isinstance(a, str) and MCP_MASK in a for a in args):
            # Значение под маской возвращается тому же флагу: ключ — строка маски с именем
            # (`--api-key=••••••`, `Authorization:••••••`) или, у голой маски, предыдущий
            # элемент (имя флага). Очередь на ключ хранит значения в порядке файла; поменяли
            # один из двух разных флагов — второй получит своё, а не чужое.
            old_args = src.get("args") if isinstance(src.get("args"), list) else []
            shown = mcp_mask_args(old_args)
            hidden = {}
            for i, (m, a) in enumerate(zip(shown, old_args)):
                if m != a:
                    hidden.setdefault(_mcp_arg_key(shown, i), []).append(a)
            for i, a in enumerate(args):
                if not (isinstance(a, str) and MCP_MASK in a):
                    continue
                queue = hidden.get(_mcp_arg_key(args, i))
                if not queue:
                    return (f"у сервера «{name}» значение в args скрыто маской, а сохранённого "
                            "нет — впишите его")
                args[i] = queue.pop(0)
    return ""


def mcp_write(servers: dict, permissions: dict | None = None) -> dict:
    """Запись файла серверов машины: прежняя версия — рядом как .bak, оба только владельцу.

    Прочие ключи файла (`permissions`) переживают запись; запись без изменений ничего не
    пишет (см. `agent_core.write_mcp_file`).
    """
    import agent_core as AG
    try:
        return AG.write_mcp_file(kit_mcp_file(), servers, permissions)
    except OSError as e:
        return {"error": f"не удалось записать local/mcp.json: {e}"}


def _jsonc(text: str) -> str:
    """JSON с комментариями и висячими запятыми → строгий JSON.

    Так пишут конфиги VS Code и Cursor, и именно оттуда человек копирует настройку.
    Разбор посимвольный: `//` внутри строки — это адрес (`https://`), а не комментарий.
    """
    out, i, n, in_str = [], 0, len(text), False
    while i < n:
        c = text[i]
        if in_str:
            out.append(c)
            if c == "\\" and i + 1 < n:
                out.append(text[i + 1])
                i += 2
                continue
            if c == '"':
                in_str = False
            i += 1
            continue
        if c == '"':
            in_str = True
        elif text.startswith("//", i):
            j = text.find("\n", i)
            i = n if j < 0 else j
            continue
        elif text.startswith("/*", i):
            j = text.find("*/", i + 2)
            i = n if j < 0 else j + 2
            continue
        elif c == ",":
            # Висячая запятая бывает и перед комментарием: `"x": 1, // пояснение`.
            j = i + 1
            while j < n:
                if text[j] in " \t\r\n":
                    j += 1
                elif text.startswith("//", j):
                    k = text.find("\n", j)
                    j = n if k < 0 else k
                elif text.startswith("/*", j):
                    k = text.find("*/", j + 2)
                    j = n if k < 0 else k + 2
                else:
                    break
            if j < n and text[j] in "}]":
                i += 1
                continue
        out.append(c)
        i += 1
    return "".join(out)


def _mcp_is_server(v) -> bool:
    return isinstance(v, dict) and (isinstance(v.get("command"), str)
                                    or isinstance(v.get("url"), str))


def _mcp_guess_name(spec: dict) -> str:
    """Имя для сервера, скопированного без имени: по пакету, адресу или программе."""
    name = ""
    for a in spec.get("args") or []:
        if isinstance(a, str) and not a.startswith("-") and ("mcp" in a.lower() or a.startswith("@")):
            name = a.rstrip("/").split("/")[-1]
            name = re.sub(r"@[\w.\-]*$", "", name) if not name.startswith("@") else name[1:]
            break
    if not name and isinstance(spec.get("url"), str):
        host = re.sub(r"^\w+://", "", spec["url"]).split("/")[0].split(":")[0]
        name = next((p for p in host.split(".") if p not in ("www", "api", "mcp")), host)
    if not name and isinstance(spec.get("command"), str):
        name = os.path.basename(spec["command"].strip().split(" ")[0])
    for prefix in ("mcp-server-", "server-"):
        if name.startswith(prefix) and len(name) > len(prefix):
            name = name[len(prefix):]
    name = re.sub(r"[^\w.\-]+", "-", name).strip("-.")[:64]
    return name or "server"


# Серверы из расширений Zed: в его настройке у них только `settings` с ключами, а команду
# запуска знает само расширение. Известные расширения — здесь: как запускать сервер и в какие
# переменные окружения класть ключи из `settings`. Неизвестное — понятная ошибка, а не молчание.
MCP_ZED_EXTENSIONS = {
    "mcp-server-tavily": {"command": "npx", "args": ["-y", "tavily-mcp@latest"],
                          "env": {"tavily_api_key": "TAVILY_API_KEY"}},
}
MCP_ZED_ONLY = ("settings", "enabled", "remote", "source")   # поля Zed, движку не нужные


def _mcp_from_zed(name: str, spec: dict) -> tuple:
    """(сервер в обычной форме или None, пояснение) для записи из настроек Zed.

    У Zed три вида записи: свой сервер в старой форме — `command` объектом `{path, args,
    env}`; свой сервер в новой — обычные `command`/`args`/`env` рядом с `source`; сервер из
    расширения — одни `settings`. Обычная запись Claude, Cursor или VS Code проходит как есть.
    """
    cmd = spec.get("command")
    if isinstance(cmd, dict) and isinstance(cmd.get("path"), str):
        out = {k: v for k, v in spec.items() if k not in MCP_ZED_ONLY and k != "command"}
        out["command"] = cmd["path"]
        if cmd.get("args"):
            out["args"] = [str(a) for a in cmd["args"]]
        if isinstance(cmd.get("env"), dict) and cmd["env"]:
            out["env"] = {str(k): str(v) for k, v in cmd["env"].items()}
        return out, ""
    if _mcp_is_server(spec):
        return {k: v for k, v in spec.items() if k not in MCP_ZED_ONLY}, ""
    settings = spec.get("settings")
    if not isinstance(settings, dict):
        return None, ""
    known = MCP_ZED_EXTENSIONS.get(name)
    if not known:
        keys = ", ".join(str(k).upper() for k in settings) or "—"
        return None, (f"«{name}» — сервер из расширения Zed: команду запуска знает расширение, "
                      f"а в настройке её нет. Допишите command и args — как запускать сервер; "
                      f"ключи из settings станут переменными окружения: {keys}")
    env = {var: str(settings[key]) for key, var in known["env"].items() if settings.get(key)}
    lost = [var for key, var in known["env"].items() if not settings.get(key)]
    out = {"command": known["command"], "args": list(known["args"])}
    if env:
        out["env"] = env
    note = (f"«{name}» — сервер из расширения Zed: запускается как «{known['command']} "
            f"{' '.join(known['args'])}»"
            + (f"; ключ перенесён в секреты машины: {', '.join(env)}" if env else "")
            + (f"; не хватает {', '.join(lost)} — впишите в карточке сервера" if lost else ""))
    return out, note


def mcp_read_paste(text: str) -> tuple:
    """(серверы, ошибка, пояснения) из вставленной настройки — в любой из ходовых форм.

    Понимаем: `{"mcpServers": {...}}` (Claude Desktop, Claude Code, Cursor), `{"servers":
    {...}}` (VS Code), `{"mcp": {"servers": ...}}` (настройки VS Code), `{"context_servers":
    {...}}` и записи Zed (см. `_mcp_from_zed`), словарь серверов без обёртки, фрагмент
    `"имя": {...}` без внешних скобок и один сервер без имени — имя тогда подбирается по
    пакету. Комментарии и висячие запятые допустимы. Выключенный в источнике сервер
    (`"enabled": false`, `"disabled": true`) не переносится — об этом пояснение.
    """
    t = (text or "").strip().lstrip("\ufeff")
    if not t:
        return {}, "вставка пуста", []
    if t.startswith('"'):
        t = "{" + t.rstrip(",") + "}"
    try:
        data = json.loads(_jsonc(t))
    except ValueError as e:
        return {}, f"это не JSON: {e.msg} — строка {e.lineno}, позиция {e.colno}", []
    if isinstance(data, dict) and isinstance(data.get("mcp"), dict):
        data = data["mcp"]
    for key in ("mcpServers", "servers", "context_servers"):
        if isinstance(data, dict) and isinstance(data.get(key), dict):
            data = data[key]
            break
    if _mcp_is_server(data):
        data = {_mcp_guess_name(data): data}
    if not isinstance(data, dict) or not data:
        return {}, "во вставке не нашлось ни одного сервера MCP", []
    servers, notes, bad = {}, [], []
    for name, spec in data.items():
        name = str(name)
        if not isinstance(spec, dict):
            bad.append(name)
            continue
        if spec.get("enabled") is False or spec.get("disabled") is True:
            notes.append(f"«{name}» выключен в источнике — не перенесён")
            continue
        got, note = _mcp_from_zed(name, spec)
        if got is None:
            if note:
                return {}, note, notes
            bad.append(name)
            continue
        servers[name] = json.loads(json.dumps(got))
        if note:
            notes.append(note)
    if bad:
        return {}, (f"не похоже на сервер MCP: {', '.join(bad[:3])} — у сервера "
                    "должен быть command или url"), notes
    if not servers:
        return {}, "во вставке не нашлось ни одного включённого сервера MCP", notes
    return servers, "", notes


def _mcp_brief(name: str, spec: dict, old: dict) -> dict:
    """Строка предпросмотра вставки: без значений секретов, только их имена."""
    return {"name": name, "replace": name in old,
            "how": "url" if isinstance(spec.get("url"), str) else "command",
            "env": sorted((spec.get("env") or {}) if isinstance(spec.get("env"), dict) else []),
            "headers": sorted((spec.get("headers") or {})
                              if isinstance(spec.get("headers"), dict) else [])}


def _mcp_file_data() -> tuple:
    """Весь `local/mcp.json` и причина, если он не прочитан. Секреты наружу не уходят."""
    path = kit_mcp_file()
    if not os.path.isfile(path) or personal_kit_file(path):
        return {}, ""
    try:
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
    except ValueError as e:
        return {}, f"local/mcp.json не разобран: {getattr(e, 'msg', str(e))}"
    except OSError as e:
        return {}, f"local/mcp.json не прочитан: {e}"
    if not isinstance(data, dict):
        return {}, "local/mcp.json — не объект"
    return data, ""


def _mcp_write_data(data: dict) -> dict:
    """Записать `local/mcp.json` целиком: прежний файл рядом `.bak`, оба только владельцу.

    Пишется весь объект, а не только `mcpServers`: серверы, `permissions`, `auroraRemote` и
    незнакомые ключи человека переживают правку. Запись без изменений ничего не пишет.
    """
    path = kit_mcp_file()
    root = os.path.dirname(os.path.dirname(path))
    if (os.path.isfile(os.path.join(root, "aurora.config.yaml"))
            and not os.path.isfile(os.path.join(root, "scripts", "model_config.py"))):
        return _mcp_error("bad_request",
                          f"{root} — папка проекта, а не кита: local/mcp.json пишется только в кит",
                          400)
    text = json.dumps(data, ensure_ascii=False, indent=2) + "\n"
    os.makedirs(os.path.dirname(path), exist_ok=True)
    if os.path.isfile(path):
        with open(path, encoding="utf-8") as f:
            was = f.read()
        if was == text:
            return {"ok": True, "path": path, "count": len(data.get("mcpServers") or {}),
                    "unchanged": True}
        bak = path + ".bak"
        with open(bak, "w", encoding="utf-8") as f:
            f.write(was)
        os.chmod(bak, 0o600)
    tmp = path + ".aurora-new"
    with open(tmp, "w", encoding="utf-8") as f:
        f.write(text)
    os.chmod(tmp, 0o600)
    replace_file(tmp, path)
    return {"ok": True, "path": path, "count": len(data.get("mcpServers") or {})}


def remote_mode_state(ctx=None) -> dict:
    """Режим `aurora-remote` для раздела: действующий, записанный, проекты и причина.

    Действующий режим читает движок (`kit_mcp_mode`): нет ключа или файл битый — `safe`.
    `stored` — только то, что записано в `auroraRemote.mode`, без переопределений проекта.
    `admin_network` — пришёл ли заголовок админ-сети от петлевого прокси.
    """
    data, why = _mcp_file_data()
    remote = data.get("auroraRemote") if isinstance(data, dict) else None
    stored = "safe"
    projects = {}
    reason = why
    if isinstance(remote, dict):
        value = str(remote.get("mode") or "").strip().lower()
        if value in ("safe", "full"):
            stored = value
        elif value:
            reason = reason or "в auroraRemote.mode неизвестное значение — действует safe"
        raw_projects = remote.get("projects")
        if isinstance(raw_projects, dict):
            for name, mode in raw_projects.items():
                key = str(name or "").strip()
                value = str(mode or "").strip().lower()
                if key and value in ("safe", "full"):
                    projects[key] = value
                elif key:
                    reason = reason or f"в auroraRemote.projects у «{key[:40]}» неизвестный режим"
        elif raw_projects is not None:
            reason = reason or "auroraRemote.projects — не объект, действует safe"
    mode, source = kit_mcp_mode("", kit=KIT)
    out = {"mode": mode, "stored": stored, "projects": projects, "source": source,
           "deny": list(MCP_SAFE_DENY_COMMANDS),
           "admin_network": bool(getattr(ctx, "vpn", False)) if ctx is not None else False}
    if reason:
        out["reason"] = reason
    return out


def _mcp_error(code: str, message: str, status: int) -> dict:
    return {"error": message, "code": code, "_status": int(status)}


def set_remote_mode(payload: dict, ctx=None) -> dict:
    """Переключить `auroraRemote`: только сессия панели, только `safe` или `full`.

    Без `project` меняется режим машины, с `project` — переопределение одного слага.
    `mcpServers`, `permissions` и незнакомые ключи сохраняются; прежний файл — в `.bak`.
    """
    if ctx is None or ctx.kind != "session":
        return _mcp_error("endpoint", "режим меняет только сессия панели", 403)
    mode = str(payload.get("mode") or "").strip().lower()
    if mode not in ("safe", "full"):
        return _mcp_error("bad_request", "режим — safe или full", 400)
    project = str(payload.get("project") or "").strip()
    if project and not re.fullmatch(r"[A-Za-z0-9._-]+", project):
        return _mcp_error("invalid_project", "проект задаётся слагом: латиница, цифры, точка, дефис", 400)
    data, why = _mcp_file_data()
    if why:
        return _mcp_error("bad_request", why + " — сначала поправьте файл", 400)
    remote = data.get("auroraRemote")
    remote = dict(remote) if isinstance(remote, dict) else {}
    if project:
        projects = remote.get("projects")
        projects = dict(projects) if isinstance(projects, dict) else {}
        projects[project] = mode
        remote["projects"] = projects
    else:
        remote["mode"] = mode
    remote["updated"] = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    data["auroraRemote"] = remote
    result = _mcp_write_data(data)
    if result.get("error"):
        return result
    _mcp_audit("mcp_kit", "set_remote_mode", ctx, project=project, mode=mode,
               result_ok=bool(result.get("ok")))
    result["remote"] = remote_mode_state(ctx)
    return result


# --------------------------------------------------------------- подтверждения
#
# Заявку создаёт удалённый токен, подтверждает только человек в сессии панели. Подтверждение
# одноразовое и привязано к токену, инструменту, проекту и digest аргументов. TTL 300 секунд.
MCP_CONFIRM_TTL = 300
MCP_CONFIRM_TOOLS = ("remote_run_command", "remote_run_route", "remote_cron", "remote_restart")
MCP_CONFIRM_SCOPES = {
    "remote_run_command": "remote:write",
    "remote_run_route": "remote:write",
    "remote_cron": "admin",
    "remote_restart": "admin",
}
MCP_CONFIRM_LOCK = threading.Lock()
MCP_CONFIRM_REQUESTS: dict = {}
MCP_CONFIRMATIONS: dict = {}
MCP_CONFIRM_LIMITER = G.RateLimiter({
    "confirm:request:token": (5, 60),
    "confirm:request:ip": (10, 60),
    "confirm:decision:session": (5, 60),
})


def _mcp_iso(epoch: float) -> str:
    return datetime.fromtimestamp(float(epoch), timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _mcp_audit(event: str, result: str, ctx=None, **fields) -> None:
    """Строка доступа панели: кто, что, проект и digest; без тела, секрета и строки запроса."""
    row = {"tool": event, "event": event, "result": result}
    if ctx is not None:
        row.update(actor=ctx.kind, client=ctx.client_ip, token_id=ctx.token_id,
                   scope=",".join(sorted(ctx.scopes or ())), vpn=ctx.vpn)
    row.update({k: v for k, v in fields.items() if v not in (None, "")})
    try:
        stamp = datetime.now(timezone.utc).strftime("%Y%m")
        G.audit_write(os.path.join(KIT, "local", "audit", f"access-{stamp}.jsonl"), row)
    except OSError:
        pass


def _mcp_confirm_cleanup(now: float | None = None) -> None:
    now = time.time() if now is None else now
    with MCP_CONFIRM_LOCK:
        for store in (MCP_CONFIRM_REQUESTS, MCP_CONFIRMATIONS):
            for key, row in list(store.items()):
                if float(row.get("expires_at") or 0) <= now:
                    store.pop(key, None)


def _mcp_confirm_rate_ok(ctx, action: str) -> int:
    if action == "request":
        pairs = (("confirm:request:token", ctx.token_id or ctx.user or "?"),
                 ("confirm:request:ip", ctx.client_ip or ""))
    else:
        pairs = (("confirm:decision:session", ctx.user or "session"),)
    for scope, subject in pairs:
        allowed, retry = MCP_CONFIRM_LIMITER.allow(
            (scope, getattr(ctx, "token_id", ""), subject, action))
        if not allowed:
            return int(retry)
    return 0


def _mcp_slug_candidates(project: str) -> list:
    raw = str(project or "").strip()
    out = []
    if raw:
        out.append(raw)
        base = os.path.basename(raw.rstrip("/\\"))
        if base:
            out.append(base)
        try:
            if os.path.isdir(raw):
                card = project_card(raw)
                for key in ("name", "slug"):
                    value = str(card.get(key) or "")
                    if value:
                        out.append(value)
        except Exception:                       # noqa: BLE001 — карточка не должна мешать отказу
            pass
    return list(dict.fromkeys(out))


def mcp_confirmations() -> dict:
    """Очередь заявок для сессии панели: только неистёкшие, старые сверху."""
    _mcp_confirm_cleanup()
    with MCP_CONFIRM_LOCK:
        rows = [dict(row) for row in MCP_CONFIRM_REQUESTS.values()]
    rows.sort(key=lambda row: (float(row.get("created_at") or 0), row.get("request_id", "")))
    pending = []
    for row in rows:
        pending.append({"request_id": row["request_id"], "tool": row["tool"],
                        "project": row["project"], "args_digest": row["args_digest"],
                        "summary": row["summary"], "token_id": row["token_id"],
                        "user": row["user"], "created_at": _mcp_iso(row["created_at"]),
                        "expires_at": _mcp_iso(row["expires_at"])})
    return {"pending": pending}


def mcp_confirm_request(payload: dict, ctx=None) -> dict:
    """Создать заявку на подтверждение. Удалённый токен, только для своих проектов."""
    if ctx is None:
        return _mcp_error("token", "нужен токен доступа", 401)
    if ctx.kind != "remote":
        return _mcp_error("endpoint", "заявку создаёт удалённый токен", 403)
    tool = str(payload.get("tool") or "")
    if tool not in MCP_CONFIRM_TOOLS:
        return _mcp_error("bad_request", "неизвестный инструмент подтверждения", 400)
    project = str(payload.get("project") or "").strip()
    if tool == "remote_restart":
        if project:
            return _mcp_error("bad_request", "перезапуск панели не привязан к проекту", 400)
    else:
        try:
            G.require_project(ctx, project)
        except G.AuthError as error:
            return _mcp_error(error.code, error.message, error.status)
    digest = str(payload.get("args_digest") or "").strip().lower()
    if not re.fullmatch(r"[0-9a-f]{64}", digest):
        return _mcp_error("bad_request", "digest аргументов — 64 шестнадцатеричных знака", 400)
    summary = str(payload.get("summary") or "")[:300]
    try:
        G.require_scope(ctx, MCP_CONFIRM_SCOPES[tool])
    except G.AuthError as error:
        return _mcp_error(error.code, error.message, error.status)
    if tool in ("remote_restart", "remote_cron"):
        mode = _remote_mode(ctx, "" if tool == "remote_restart" else project)
        if mode != "full":
            return _mcp_error("safe_mode", "в безопасном режиме это действие запрещено",
                              403)
    retry = _mcp_confirm_rate_ok(ctx, "request")
    if retry:
        row = _mcp_error("rate_limited", "слишком часто — повторите позже", 429)
        row["_retry"] = retry
        return row
    _mcp_confirm_cleanup()
    now = time.time()
    with MCP_CONFIRM_LOCK:
        for row in MCP_CONFIRM_REQUESTS.values():
            if (row.get("token_id") == ctx.token_id and row.get("tool") == tool
                    and row.get("project") == project and row.get("args_digest") == digest):
                # Повтор того же вызова агентом не плодит заявки: человек видит одну.
                return {"request_id": row["request_id"],
                        "expires_at": _mcp_iso(row["expires_at"]),
                        "args_digest": digest}
        if sum(1 for row in MCP_CONFIRM_REQUESTS.values()
               if row.get("token_id") == ctx.token_id) >= 20:
            return _mcp_error("conflict", "слишком много заявок этого токена", 409)
        request_id = secrets.token_urlsafe(18)
        MCP_CONFIRM_REQUESTS[request_id] = {
            "request_id": request_id, "tool": tool, "project": project,
            "args_digest": digest, "summary": summary, "token_id": ctx.token_id,
            "user": ctx.user, "created_at": now, "expires_at": now + MCP_CONFIRM_TTL,
        }
    _mcp_audit("mcp_confirm", "request", ctx, project=project, tool=tool,
               args_digest=digest, request_id=request_id)
    return {"request_id": request_id,
            "expires_at": _mcp_iso(now + MCP_CONFIRM_TTL),
            "args_digest": digest}


def mcp_confirm_action(payload: dict, ctx=None) -> dict:
    """Подтвердить или отклонить заявку. Только сессия панели, не удалённый токен."""
    if ctx is None:
        return _mcp_error("session", "нужна сессия панели", 401)
    if ctx.kind != "session":
        return _mcp_error("endpoint", "подтверждает только человек в сессии панели", 403)
    action = str(payload.get("action") or "approve").strip().lower()
    if action not in ("approve", "reject"):
        return _mcp_error("bad_request", "действие — approve или reject", 400)
    request_id = str(payload.get("request_id") or "").strip()
    if not request_id:
        return _mcp_error("bad_request", "не указана заявка", 400)
    retry = _mcp_confirm_rate_ok(ctx, "decision")
    if retry:
        row = _mcp_error("rate_limited", "слишком часто — повторите позже", 429)
        row["_retry"] = retry
        return row
    now = time.time()
    with MCP_CONFIRM_LOCK:
        row = MCP_CONFIRM_REQUESTS.get(request_id)
        if row is None:
            return _mcp_error("not_found", "заявка не найдена или уже обработана", 404)
        if float(row.get("expires_at") or 0) <= now:
            MCP_CONFIRM_REQUESTS.pop(request_id, None)
            return _mcp_error("confirmation_expired", "заявка истекла", 409)
        MCP_CONFIRM_REQUESTS.pop(request_id, None)
        if action == "reject":
            confirm_id = ""
        else:
            confirm_id = secrets.token_urlsafe(24)
            MCP_CONFIRMATIONS[confirm_id] = {
                "confirm_id": confirm_id, "request_id": request_id,
                "tool": row["tool"], "project": row["project"],
                "args_digest": row["args_digest"], "token_id": row["token_id"],
                "user": row["user"], "created_at": now,
                "expires_at": now + MCP_CONFIRM_TTL,
            }
    _mcp_audit("mcp_confirm", action, ctx, project=row["project"], tool=row["tool"],
               args_digest=row["args_digest"], request_id=request_id,
               confirm_id=confirm_id)
    if action == "reject":
        return {"ok": True}
    return {"confirm_id": confirm_id,
            "expires_at": _mcp_iso(now + MCP_CONFIRM_TTL),
            "args_digest": row["args_digest"]}


def _mcp_confirm_consume(confirm_id: str, ctx, tool: str, project: str,
                         args: dict) -> tuple:
    """Проверить и погасить `confirm_id`. → (запись, None) или (None, отказ).

    Проверка и удаление идут под одним замком: два одновременных запроса не могут
    предъявить одно подтверждение дважды. Несовпадение digest, проекта или токена не
    гасит подтверждение: человек мог ошибиться командой, правильная попытка остаётся.
    """
    _mcp_confirm_cleanup()
    now = time.time()
    with MCP_CONFIRM_LOCK:
        row = MCP_CONFIRMATIONS.get(str(confirm_id or ""))
        if row is None:
            return None, _mcp_error("confirmation_expired",
                                    "подтверждение истекло или уже использовано", 409)
        if float(row.get("expires_at") or 0) <= now:
            MCP_CONFIRMATIONS.pop(str(confirm_id), None)
            return None, _mcp_error("confirmation_expired", "подтверждение истекло", 409)
        if ctx is None or ctx.kind != "remote" or ctx.token_id != row.get("token_id"):
            return None, _mcp_error("confirmation_mismatch",
                                    "подтверждение выдано другому токену", 409)
        if row.get("tool") != tool:
            return None, _mcp_error("confirmation_mismatch",
                                    "подтверждение выдано другому инструменту", 409)
        if row.get("project") and row.get("project") not in _mcp_slug_candidates(project):
            return None, _mcp_error("confirmation_mismatch",
                                    "подтверждение выдано другому проекту", 409)
        digest = confirmation_digest(tool, row.get("project", ""), args)
        if not hmac.compare_digest(digest, str(row.get("args_digest") or "")):
            return None, _mcp_error("confirmation_mismatch",
                                    "аргументы не совпадают с подтверждёнными", 409)
        MCP_CONFIRMATIONS.pop(str(confirm_id), None)
    _mcp_audit("mcp_confirm", "consume", ctx, project=row.get("project", ""), tool=tool,
               args_digest=row.get("args_digest", ""), confirm_id=str(confirm_id))
    return dict(row), None


def _remote_mode(ctx, project: str = "") -> str:
    """Действующий режим HTTP-границы с учётом проекта, а не только общий.

    `full` в общем файле не отменяет `safe` для проекта: панель и `aurora-remote`
    обязаны читать переопределение одинаково. Неизвестность — `safe`.
    """
    if ctx is None or getattr(ctx, "kind", "") != "remote":
        return "safe"
    try:
        return G.effective_mode(project, kit=_tokens_kit())
    except Exception:                           # noqa: BLE001 — отказ безопаснее разрешения
        return "safe"


def _mcp_run_guard(ctx, payload: dict, project: str) -> dict | None:
    """Режим и подтверждение для `/api/run`. Сессия панели не ограничена."""
    if ctx is None or ctx.kind != "remote":
        return None
    cmd = str(payload.get("cmd") or "")
    verdict = mcp_command_verdict(cmd, payload.get("args") or [],
                                  _remote_mode(ctx, project), ctx.scopes)
    if not verdict.get("allowed"):
        return _mcp_error(verdict.get("reason") or "scope", "команда запрещена в этом режиме", 403)
    if not verdict.get("confirm"):
        return None
    confirm_id = str(payload.get("confirm_id") or "")
    if not confirm_id:
        return _mcp_error("confirmation_required", "нужно подтверждение человека", 409)
    args = {"cmd": cmd, "args": [str(x) for x in payload.get("args") or []],
            "resume": bool(payload.get("resume"))}
    _row, error = _mcp_confirm_consume(confirm_id, ctx, "remote_run_command", project, args)
    return error


def _mcp_route_guard(ctx, payload: dict, project: str) -> dict | None:
    """Режим и подтверждение для `/api/route/run`."""
    if ctx is None or ctx.kind != "remote":
        return None
    route_id = str(payload.get("scId") or "")
    route = next((r for r in all_scenarios()
                  if str(r.get("id") or "") == route_id), None)
    if route is None:
        return None                                 # пусть обработчик скажет «нет маршрута»
    verdict = mcp_route_verdict(route, _remote_mode(ctx, project))
    if not verdict.get("allowed"):
        return _mcp_error(verdict.get("reason") or "safe_mode",
                          "маршрут запрещён в этом режиме", 403)
    if not verdict.get("confirm"):
        return None
    try:
        G.require_scope(ctx, verdict.get("scope") or "admin")
    except G.AuthError as error:
        return _mcp_error(error.code, error.message, error.status)
    confirm_id = str(payload.get("confirm_id") or "")
    if not confirm_id:
        return _mcp_error("confirmation_required", "нужно подтверждение человека", 409)
    args = {"scId": route_id, "write": bool(payload.get("write", True)),
            "net": str(payload.get("net") or ""),
            "resume": bool(payload.get("resume"))}
    for key, value in payload.items():
        if key not in ("project", "confirm_id", "scId", "write", "net", "resume"):
            args[key] = value
    _row, error = _mcp_confirm_consume(confirm_id, ctx, "remote_run_route", project, args)
    return error


def _mcp_cron_guard(ctx, payload: dict, action: str = "") -> dict | None:
    """Режим и подтверждение для правки расписания и для запуска задания с `ship:release`.

    `action` берётся из маршрута запроса: тело не источник истины, его можно не прислать.
    `save|delete` идут как раньше; `start|toggle` ограничены, только если в задании есть
    `ship:release` прямо или шагом маршрута. Сессия панели не ограничена.
    """
    if ctx is None or ctx.kind != "remote":
        return None
    action = str(action or payload.get("action") or "")
    if action in ("start", "toggle"):
        task_id = str(payload.get("id") or "")
        task = next((t for t in CRON.load_tasks()
                     if str(t.get("id") or "") == task_id), None)
        if task is None or not CRON.task_has_release(task, sys.modules[__name__]):
            return None
    elif action not in ("save", "delete"):
        return None
    project = str(payload.get("project") or "")
    if _remote_mode(ctx, project) != "full":
        message = ("правка расписания запрещена в safe" if action in ("save", "delete")
                   else "запуск задания с ship:release запрещён в safe")
        return _mcp_error("safe_mode", message, 403)
    try:
        G.require_scope(ctx, "admin")
    except G.AuthError as error:
        return _mcp_error(error.code, error.message, error.status)
    confirm_id = str(payload.get("confirm_id") or "")
    if not confirm_id:
        return _mcp_error("confirmation_required", "нужно подтверждение человека", 409)
    if action == "save":
        args = {"action": "save", "task": payload.get("task") or {}}
    elif action == "delete":
        args = {"action": "delete", "id": str(payload.get("id") or "")}
    else:
        args = {"action": action, "id": str(payload.get("id") or "")}
        if action == "toggle":
            args["enabled"] = bool(payload.get("enabled"))
    _row, error = _mcp_confirm_consume(confirm_id, ctx, "remote_cron", project, args)
    return error


def _mcp_restart_guard(ctx, payload: dict) -> dict | None:
    """Режим и подтверждение для `/api/restart`: только `full`, `admin`, одноразово."""
    if ctx is None or ctx.kind != "remote":
        return None
    if _remote_mode(ctx) != "full":
        return _mcp_error("safe_mode", "перезапуск панели запрещён в safe", 403)
    try:
        G.require_scope(ctx, "admin")
    except G.AuthError as error:
        return _mcp_error(error.code, error.message, error.status)
    confirm_id = str(payload.get("confirm_id") or "")
    if not confirm_id:
        return _mcp_error("confirmation_required", "нужно подтверждение человека", 409)
    _row, error = _mcp_confirm_consume(confirm_id, ctx, "remote_restart", "", {})
    return error


def mcp_kit_state(ctx=None) -> dict:
    """Что показать в разделе: серверы и весь файл — с масками вместо секретов, права."""
    servers, err = mcp_servers_of()
    masked = mcp_mask(servers)
    out = {"path": kit_mcp_file(), "mask": MCP_MASK, "servers": masked,
           "text": json.dumps({"mcpServers": masked}, ensure_ascii=False, indent=2) + "\n",
           "roles": list(MCP_ROLES), "permissions": mcp_permissions(),
           "aurora": aurora_mcp_configs(), "remote": remote_mode_state(ctx)}
    if err:
        out["error"] = err
    return out


def aurora_mcp_configs() -> dict:
    """Поиск Авроры для других агентов (OpenCode, Claude Code, Cursor): настройка сервера
    «все проекты» — спрашиваем сам сервер: импорт уводит stdout панели в его протокол."""
    if "aurora_mcp" in CACHE:
        return CACHE["aurora_mcp"]
    try:
        p = subprocess.run([python_executable(), os.path.join(KIT, "scripts", "aurora_mcp.py"),
                            "--all", "--configs"], capture_output=True, text=True,
                           encoding="utf-8", errors="replace", timeout=30)
        out = json.loads(p.stdout.strip().splitlines()[-1]) if p.returncode == 0 else {}
    except (OSError, subprocess.SubprocessError, ValueError, IndexError):
        out = {}
    CACHE["aurora_mcp"] = out
    return out


def mcp_kit_action(payload: dict, ctx=None) -> dict:
    """Правка серверов машины (`<кит>/local/mcp.json`) и её прав. Определения серверов —
    один раз на кит (BL-SEC-12): проекта у этого раздела нет."""
    action = payload.get("action", "")
    if action == "set_remote_mode":
        return set_remote_mode(payload, ctx)
    old, err = mcp_servers_of()
    if err and action != "save_raw":
        return {"error": err + " — поправьте файл целиком («Весь конфиг»)"}
    if action == "set_permission":
        name = str(payload.get("name") or "")
        if name not in MCP_PERMISSIONS:
            return {"error": f"неизвестное право: {name[:40]}"}
        if not isinstance(payload.get("value"), bool):
            return {"error": "значение права — true или false"}
        perms = {k: True for k, v in mcp_permissions().items() if v}
        if payload["value"]:
            perms[name] = True
        else:
            perms.pop(name, None)
        return mcp_write(old, perms)
    if action == "save_server":
        name = str(payload.get("name") or "").strip()
        was = str(payload.get("rename_from") or "").strip()
        spec = payload.get("spec")
        if was and was not in old:
            return {"error": f"сервера «{was}» уже нет — перечитайте раздел"}
        if name != was and name in old:
            return {"error": f"сервер «{name}» уже есть — выберите другое имя"}
        servers = {k: v for k, v in old.items() if k != was}
        servers[name] = spec
        why = mcp_check({name: spec}) \
            or mcp_unmask({name: spec}, old, {name: was or name})
        if why:
            return {"error": why}
        # Порядок в файле — как был: переименованный сервер остаётся на своём месте.
        ordered = {}
        for k in old:
            if k == was:
                ordered[name] = spec
            elif k in servers:
                ordered[k] = servers[k]
        ordered.setdefault(name, spec)
        return mcp_write(ordered)
    if action == "delete_server":
        name = str(payload.get("name") or "")
        if name not in old:
            return {"error": f"сервера «{name}» нет"}
        return mcp_write({k: v for k, v in old.items() if k != name})
    if action == "import":
        new, why, notes = mcp_read_paste(payload.get("text", ""))
        why = why or mcp_check(new)
        if why:
            return {"error": why}
        if MCP_MASK in json.dumps(new, ensure_ascii=False):
            return {"error": "во вставке есть маска «" + MCP_MASK + "» вместо значения: "
                             "это настройка, скопированная из панели, без секретов"}
        brief = [_mcp_brief(k, v, old) for k, v in new.items()]
        if payload.get("dry"):
            return {"ok": True, "dry": True, "servers": brief, "notes": notes}
        r = mcp_write({**old, **new})
        if r.get("ok"):
            r["servers"] = brief
            r["notes"] = notes
        return r
    if action == "save_raw":
        try:
            data = json.loads(_jsonc(payload.get("text", "")))
        except ValueError as e:
            return {"error": f"это не JSON: {e.msg} — строка {e.lineno}, позиция {e.colno}"}
        servers = data.get("mcpServers") if isinstance(data, dict) else None
        if servers is None and isinstance(data, dict) and not data:
            servers = {}
        why = mcp_check(servers) or mcp_unmask(servers, old)
        if why:
            return {"error": why}
        return mcp_write(servers)
    return {"error": f"неизвестное действие: {action[:40]}"}


# --------------------------------------------------------------- реестр команд

# Сборка реестра — десятки секунд (`--help` у каждого скрипта), и два запроса подряд не
# должны собирать его дважды: первый старт после обновления кита шёл полторы минуты.
_REGISTRY_LOCK = threading.RLock()
# Команды движка: живут в скрытом разделе «Разработка», а не в «Командах». Правило одно на
# панель — по нему и список, и число команд на Мостике, в меню и в «О ките»: прежде каждый
# считал сам, и Мостик показывал 111, а «Команды» — 110.
ENGINE_CMDS = ("kit:skills",)


def registry() -> list:
    """Реестр команд; сборку разделяют все потоки — см. `_registry`."""
    with _REGISTRY_LOCK:
        return _registry()


def registry_total() -> int:
    """Сколько команд у человека — ровно столько строк в разделе «Команды»."""
    return sum(1 for r in registry() if not r.get("engine"))


def _file_mark(path: str) -> tuple:
    """(время правки, размер) файла: дешёвая метка, сменился ли он."""
    try:
        st = os.stat(path)
        return st.st_mtime, st.st_size
    except OSError:
        return 0, 0


def registry_ready() -> bool:
    """Реестр уже собран — панель отвечает быстро (для ожидания после перезапуска)."""
    return "registry" in CACHE


def _registry() -> list:
    """Команды из `commands.txt`; модификаторы — из `--help` самих скриптов.

    Kit могли обновить, пока панель работает: тогда в реестре появляются новые команды и
    флаги, а панель показывает вчерашний список. Сторожим по времени правки VERSION —
    дешевле, чем перечитывать `--help` полусотни скриптов на каждый запрос.
    """
    stamp = os.path.getmtime(os.path.join(KIT, "VERSION")) if os.path.isfile(
        os.path.join(KIT, "VERSION")) else 0
    # Кэш в памяти помнит, ДЛЯ КАКОГО кита и в каком виде собран реестр — как и ключ на
    # диске. Без этого реестр временного кита (без `dev:`) оставался в памяти процесса после
    # возврата `KIT`, и следующие проверки «из кита видно разработку» краснели через раз.
    # И сам `commands.txt`: при обновлении кита git пишет VERSION раньше реестра, и собранный
    # в этот миг список (старый или недописанный — так на Мостике бывало «70 команд») жил в
    # памяти до следующей смены версии.
    import kit_commands as K
    reg_file = K.REGISTRY          # тот файл, что читает реестр, — `commands.txt` кита
    mem = (KIT, stamp, kit_is_source(), _file_mark(reg_file))
    if "registry" in CACHE and CACHE.get("registry_stamp") == mem:
        return CACHE["registry"]
    CACHE["registry_stamp"] = mem
    # Кэш на диске: сборка реестра запускает `--help` у полусотни скриптов, и это секунды
    # на КАЖДОМ старте панели — а меняется он только вместе с версией ядра и реестром
    # команд. Ключ — обе метки; не сошлись, значит пересобираем.
    # Состав реестра зависит от того, откуда поднята панель: из проекта команды `dev:`
    # не показываются. Ключ без этого признака делал кэш общим — панель, запущенная в
    # проекте, записывала «реестр без dev» в файл кита, и разработка движка исчезала
    # из панели до следующей смены версии.
    # Флаги команд берутся из `--help` скриптов: правка скрипта без смены версии (кит в
    # разработке) должна сбрасывать кэш так же, как правка реестра, иначе панель
    # показывает вчерашние флаги. Самый свежий скрипт — дешёвый признак: полсотни stat.
    scripts = os.path.join(KIT, "scripts")
    newest = max((os.path.getmtime(os.path.join(scripts, f)) for f in os.listdir(scripts)
                  if f.endswith(".py")), default=0)
    key = (f"{kit_version()}|{stamp}|"
           f"{_file_mark(reg_file)[0]}|"
           f"src={int(kit_is_source())}|engine={ENGINE}|scripts={newest}")
    cached = read_text(REGISTRY_CACHE, limit=4_000_000)
    if cached:
        try:
            data = json.loads(cached)
            if data.get("key") == key:
                CACHE["registry"] = data["rows"]
                return data["rows"]
        except (ValueError, KeyError):
            pass
    # Реестр читает `kit_commands`, а модуль в `sys.modules` может оказаться чужим: в
    # одном процессе панель и тесты работают с несколькими деревьями, и первый импорт
    # выигрывает. Тогда в файл кита ложится реестр ЧУЖОГО дерева под ключом кита —
    # ровно так из панели пропадали шесть команд `dev:`. Сверяем, чей модуль в руках.
    ours = os.path.samefile(os.path.dirname(os.path.abspath(K.__file__)),
                            os.path.join(KIT, "scripts")) \
        if os.path.isfile(getattr(K, "__file__", "") or "") else False
    from concurrent.futures import ThreadPoolExecutor
    entries = K.read_registry(with_dev=True)       # dev — по папке кита, а не по папке, откуда подняли панель
    if not kit_is_source():
        entries = [r for r in entries if r["ns"] != "dev"]
    # `--help` каждого скрипта — отдельный процесс: полсотни команд по очереди дают
    # секунды ожидания на первом открытии панели, и она выглядит зависшей. Процессы ждут
    # ввода-вывода, поэтому греем кэш параллельно, а разбор идёт уже по готовому тексту.
    with ThreadPoolExecutor(max_workers=8) as pool:
        pool.map(K.help_text, [r["impl"] for r in entries
                               if r["impl"].split()[0].endswith(".py")])
    rows = []
    for r in entries:
        impl = r["impl"]
        script = impl.split()[0]
        rows.append({
            **r,
            "script": script if script.endswith(".py") else "",
            "fixed_flags": impl.split()[1:],
            "flags": K.flags_of(impl).split() if script.endswith(".py") else [],
            "flag_help": K.flag_help(impl) if script.endswith(".py") else {},
            # Каким флагам нужно значение: без этого шаг маршрута с голым «--months»
            # роняет весь маршрут сообщением argparse.
            "flags_value": K.flags_with_value(impl) if script.endswith(".py") else [],
            # какие флаги требуют значения: без этого панель шлёт `--jql` голым
            "flag_args": K.flag_args(impl) if script.endswith(".py") else {},
            # без них команда не запустится: панель включает их сразу, а не после ошибки
            "flag_required": K.required_flags(impl) if script.endswith(".py") else [],
            "args": K.args_of(impl) if script.endswith(".py") else "",
            "runnable": script.endswith(".py"),
            # флаги всегда читаются из kit'а, а запускается движок проекта — кроме этих
            "from_kit": script in KIT_SIDE,
            "engine": r["ns"] == "dev" or r["cmd"] in ENGINE_CMDS,
        })
    # Реестр переписали, пока его читали (обновление кита идёт), или его нет вовсе: список
    # отдаём, но не запоминаем — следующий запрос соберёт его по дописанному файлу.
    if not rows or _file_mark(reg_file) != mem[3]:
        CACHE.pop("registry", None)
        return rows
    CACHE["registry"] = rows
    if not ours:
        return rows        # чужое дерево: в память отдаём, на диск кита не пишем
    try:
        # Через временный файл: соседняя панель не прочтёт недописанный кэш.
        tmp = f"{REGISTRY_CACHE}.{os.getpid()}.tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump({"key": key, "rows": rows}, f, ensure_ascii=False)
        os.replace(tmp, REGISTRY_CACHE)
    except OSError:
        pass        # кэш — ускорение, а не результат работы: не записался, так не записался
    return rows


def command_by_name(name: str) -> dict | None:
    return next((r for r in registry() if r["cmd"] == name), None)


# ------------------------------------------------------------------- корни поиска

# Где панель ищет проекты. Список пользовательский, а не свойство kit'а: kit кладут куда
# угодно, проекты держат где угодно, и «папка рядом с kit'ом» верна только в первый день.
# Поэтому он живёт в домашней папке — переживает и переезд kit'а, и его переустановку.
ROOTS_FILE = os.path.join(os.path.expanduser("~"), ".aurora", "cockpit-roots.txt")

# Где панели вообще разрешено разворачивать проект. Список разрешённого, а не запретного:
# перечислить все системные деревья трёх ОС нельзя, а места, где живут рабочие папки,
# наперечёт — домашняя папка, чужие домашние, примонтированные диски, временный каталог.
def allowed_bases() -> tuple:
    home = os.path.expanduser("~")
    return tuple(os.path.realpath(b) for b in
                 (home, "/Users", "/home", "/Volumes", "/mnt", "/media", "/srv",
                  tempfile.gettempdir()))


def norm(path: str) -> str:
    return os.path.abspath(os.path.expanduser(path.strip()))


def load_roots(cli: list | None = None) -> list:
    """Корни поиска: из --roots, иначе из файла, иначе папка рядом с kit'ом.

    Значение из `--roots` не записывается: это разовый запуск «посмотреть вон те папки»,
    а не смена настройки.
    """
    if cli:
        return [norm(r) for r in cli]
    saved = []
    if os.path.isfile(ROOTS_FILE):
        with open(ROOTS_FILE, encoding="utf-8") as f:
            saved = [norm(l) for l in f.read().splitlines()
                     if l.strip() and not l.startswith("#")]
    return saved or [norm(os.path.dirname(KIT))]


def save_roots(roots: list) -> None:
    os.makedirs(os.path.dirname(ROOTS_FILE), exist_ok=True)
    uniq = list(dict.fromkeys(norm(r) for r in roots))
    with open(ROOTS_FILE, "w", encoding="utf-8") as f:
        f.write("# Где панель Авроры ищет проекты — по одному пути в строке.\n")
        f.write("\n".join(uniq) + "\n")


# ----------------------------------------------------- скрытые проекты (1.190.0)
#
# Панель не ведёт список проектов, а находит их по корням поиска, поэтому «убрать проект из панели» не стирает папку:
# путь проекта записывается в этот файл, и `find_projects` его пропускает. Файлы проекта, git и настройки остаются; вернуть
# проект — убрать путь из списка («Настройка кита» → «Скрытые проекты»). Список — на машине, как корни поиска.
HIDDEN_FILE = os.path.join(os.path.expanduser("~"), ".aurora", "cockpit-hidden.txt")


def load_hidden() -> list:
    """Пути скрытых проектов (нормализованные, без повторов); нет файла — пусто."""
    try:
        with open(HIDDEN_FILE, encoding="utf-8") as f:
            lines = f.read().splitlines()
    except OSError:
        return []
    return list(dict.fromkeys(norm(l) for l in lines if l.strip() and not l.lstrip().startswith("#")))


def hidden_stamp(paths: list) -> str:
    """Слепок списка для `expect`: страница, видевшая прежний список, не затрёт чужую правку."""
    import hashlib
    return hashlib.sha1("\n".join(sorted(paths)).encode("utf-8")).hexdigest()[:12]


def save_hidden(paths: list) -> None:
    os.makedirs(os.path.dirname(HIDDEN_FILE), exist_ok=True)
    uniq = list(dict.fromkeys(norm(p) for p in paths))
    write_text_atomic(HIDDEN_FILE, "# Проекты, убранные из списка панели Авроры — по одному пути в строке.\n"
                      + "".join(p + "\n" for p in uniq))


def hidden_state() -> dict:
    """Ответ `/api/hidden`: скрытые проекты (путь, имя, есть ли папка) и слепок списка."""
    rows = []
    for path in load_hidden():
        cfg = read_text(os.path.join(path, "aurora.config.yaml"))
        rows.append({"path": path, "name": config_value(cfg, "name") or os.path.basename(path.rstrip(os.sep)) or path,
                     "exists": os.path.isdir(path)})
    return {"hidden": rows, "stamp": hidden_stamp([r["path"] for r in rows]), "file": HIDDEN_FILE}


def hidden_edit(payload: dict, known: set) -> dict:
    """Убрать проект из списка панели (`hide`) или вернуть (`show`). `known` — пути проектов, которые панель видит сейчас:
    прятать можно только их (не произвольный путь). `expect` — слепок списка со страницы; не совпал — конфликт (409)."""
    hide, show = str(payload.get("hide") or "").strip(), str(payload.get("show") or "").strip()
    if bool(hide) == bool(show):
        return {"error": "нужен ровно один из ключей: hide или show"}
    cur = load_hidden()
    expect = payload.get("expect")
    if isinstance(expect, str) and expect != hidden_stamp(cur):
        return {"conflict": True, "error": "список скрытых проектов изменился с тех пор, как вы его открыли", **hidden_state()}
    if hide:
        target = norm(hide)
        if target not in known:
            return {"error": f"такого проекта в списке панели нет: {target}"}
        if target not in cur:
            cur.append(target)
    else:
        cur = [p for p in cur if p != norm(show)]
    save_hidden(cur)
    return {"ok": True, **hidden_state()}


# ------------------------------------------- папка для проекта из git (1.190.0)
#
# Проекты из разных репозиториев нередко называются в репозитории одинаково, а клонировать их надо в свои папки. Поэтому
# проект «из git» получает название папки от человека, а не берёт имя репозитория: путь собирается как «папка проектов +
# название папки». Название проверяется здесь, а не только на странице: через него нельзя выйти из папки проектов.
FOLDER_BAD_CHARS = set('<>:"/\\|?*')
FOLDER_RESERVED = {"con", "prn", "aux", "nul", *(f"com{i}" for i in range(1, 10)), *(f"lpt{i}" for i in range(1, 10))}
FOLDER_MAX = 100


def folder_name_problem(name: str) -> str:
    """Почему название папки не годится; пусто — годится. Правила трёх систем сразу (Windows строже всех)."""
    n = (name or "").strip()
    if not n:
        return "укажите название папки, в которую клонировать проект"
    if any(c in FOLDER_BAD_CHARS or ord(c) < 32 for c in n):
        return "в названии папки нельзя / \\ : * ? \" < > | и управляющие знаки: это одно название, а не путь"
    if n in (".", "..") or n.endswith((".", " ")) or n.startswith("."):
        return "название папки не может начинаться с точки или кончаться точкой и пробелом"
    if n.split(".")[0].lower() in FOLDER_RESERVED:
        return "это имя зарезервировано системой (Windows): выберите другое название папки"
    if len(n) > FOLDER_MAX:
        return f"название папки длиннее {FOLDER_MAX} знаков"
    return ""


def clone_target(payload: dict, roots: list) -> tuple:
    """Куда клонировать проект из git. → (путь, причина отказа). Есть `folder` — путь собирается из `parent` (по умолчанию
    первый корень поиска) и названия папки; нет — прежнее поле `path` (старые страницы и терминал)."""
    folder = str(payload.get("folder") or "").strip()
    if not folder:
        raw = str(payload.get("path") or "").strip()
        return (_lexical_target(raw), "") if raw else ("", "укажите название папки, в которую клонировать проект")
    bad = folder_name_problem(folder)
    if bad:
        return "", bad
    parent = str(payload.get("parent") or "").strip() or (roots[0] if roots else "")
    if not parent:
        return "", "нужна папка проектов: добавьте корень поиска в «Настройке кита»"
    return _lexical_target(parent, folder), ""


def _lexical_target(*parts) -> str:
    """Собрать путь так, как его назвал человек: без разрешения символьных префиксов."""
    path = os.path.join(*(os.path.expanduser(os.fspath(part)) for part in parts))
    if not os.path.isabs(path):
        path = os.path.join(os.getcwd(), path)
    return os.path.normpath(path)


def writable_target(target: str) -> str:
    """→ причина отказа, либо пустая строка."""
    home = os.path.expanduser("~")
    if target in (home, os.sep):
        return "нельзя разворачивать проект прямо в домашней или корневой папке"
    real = os.path.realpath(target)
    if any(real == b or real.startswith(b + os.sep) for b in allowed_bases()):
        return ""
    return (f"{target} — за пределами домашней папки и примонтированных дисков. "
            "Проекту место рядом с вашими рабочими файлами, а не в системных деревьях.")


# ------------------------------------------------------------------- проекты

def find_projects(roots: list, depth: int = 3) -> list:
    out = []
    seen = set(load_hidden())          # скрытые проекты (1.190.0) панель не показывает, как будто их нет
    for root in roots:
        root = os.path.abspath(os.path.expanduser(root))
        if not os.path.isdir(root):
            continue
        base_depth = root.rstrip(os.sep).count(os.sep)
        for dirpath, dirs, files in os.walk(root):
            dirs[:] = [d for d in dirs if not d.startswith(".") and
                       d not in ("node_modules", "__pycache__", "Sources", "Raw",
                                 "AuroraKnowledgeDB", "Artifacts", "Deliverables",
                                 "Workspaces", "Templates", "Prompts", CODE_DIR)]
            if dirpath.count(os.sep) - base_depth >= depth:
                dirs[:] = []
            if "aurora.config.yaml" in files and dirpath not in seen:
                seen.add(dirpath)
                out.append(project_card(dirpath))
    return sorted(out, key=lambda p: p["name"].lower())


def read_text(path: str, limit: int = 400_000) -> str:
    try:
        with open(path, encoding="utf-8", errors="ignore") as f:
            return f.read(limit)
    except Exception:
        return ""


# Поля формы настроек, которые панель показывает скалярами. Разбирает их движок
# (`aurora_common.yaml_scalar`), а не копия правила на JS: у формы и у синков должно
# быть одно прочтение конфига, иначе сохранённое значение видно по-разному.
FORM_SCALARS = ("name", "slug", "base_url", "space", "project_key", "default_jql",
                "scrub", "verified_threshold_pct")

# Отказы формы настройки, которые RFC 0019 §4.11 называет машинными кодами.
# Панель отвечает 400 и отдаёт `code`; запись конфига при этом не происходит.
SETUP_INVALID_CODES = ("url-invalid", "depth-invalid", "width-invalid", "domain-invalid",
                       "limit-invalid", "seed-secret-missing")


def config_value(text: str, key: str, default: str = "") -> str:
    """Скаляр конфига — общим правилом движка."""
    return yaml_scalar(text, key, default)


def config_values(text: str) -> dict:
    """Скаляры формы настроек. `base_url` в конфиге два — у вики и у Jira, поэтому адрес
    Jira достаётся из её блока отдельным ключом."""
    out = {k: config_value(text, k) for k in FORM_SCALARS}
    # Политика вложений лежит в блоке confluence и читается тем же правилом, что в движке и в
    # скрипте настройки (`confluence_block`): слово справа от ключа, комментарий в конце строки
    # терпится, отступ блока не важен. Пусто — ключа в конфиге нет.
    conf = confluence_block(text)
    for key in ("attachments", "attachment_max_mb"):
        out["confluence_" + key] = yaml_word(conf, key, "") if conf else ""
    jira = text.split("\n  jira:", 1)[1].split("\n  auth:", 1)[0] if "\n  jira:" in text else ""
    out["jira_base_url"] = config_value(jira, "base_url") if jira else ""
    # Веб-настройки: форма получает значения схемы 2 в том же виде, что пишет
    # `aurora_setup`; полный seed с query не отдаётся — только редактированный URL
    # и `seed_query_sha256`. `web_source_max_disk_mb` — умолчание новой записи,
    # а не ключ конфига: у каждой страницы свой `max_disk_mb`.
    web = AS.read_config_text(text)
    for name in ("web_schema", "web_assets", "web_allow_private"):
        out[name] = str(web.get(name, ""))
    for name in AS.WEB_RUN_LIMITS:
        out["web_" + name] = str(web.get("web_" + name, ""))
    out["web_source_max_disk_mb"] = str(AS.WEB_SOURCE_LIMITS["max_disk_mb"])
    out["web_allow_proxy"] = "true" if web.get("web_allow_proxy") else "false"
    out["web_pages"] = [{"url": row.get("url", ""), "trusted": bool(row.get("trusted")),
                         "seed_query_sha256": row.get("seed_query_sha256") or None}
                        for row in web.get("web_page_rows", [])]
    out["web_page_options"] = {}
    for row in web.get("web_page_rows", []):
        qhash = str(row.get("seed_query_sha256") or "")
        key = f'{row.get("url", "")}#{qhash[:16]}' if qhash else str(row.get("url", ""))
        out["web_page_options"][key] = {
            **{name: row.get(name) for name in AS.WEB_PAGE_KEYS},
            "seed_query_sha256": qhash or None,
        }
    return out


def path_findings(project: str) -> dict:
    """Строки конфига, которым на какой-то системе не хватит места под путь, — для формы «Настройки проекта».

    Не блокирует: ответ записи и страница показывают находки красной строкой у поля, а запись
    прошла. Сбой проверки не должен ронять сохранение — тогда находок просто нет."""
    try:
        return PB.assess(project).api()
    except Exception:  # noqa: BLE001 — справка не имеет права ронять запись настроек
        return {"findings": [], "lines": 0, "models": {}, "resources": 0, "files": 0, "partial": False,
                "failed": True}


def attachment_answers_error(answers: dict, cfg_text: str) -> str:
    """Отказ формы настроек по вложениям Confluence или пустая строка, если всё допустимо.

    Проверка до записи: опечатка в режиме молча давала бы самый разрешающий (`all`), а дробное
    или отрицательное число — умолчание. Предел, уже лежащий в конфиге в прежнем виде, форма
    пропускает как есть: человек не трогал поле, и отказывать ему не в чем."""
    why = attachment_answers_problem(answers.get("conf_attachments"), answers.get("conf_attachment_max_mb"),
                                     config_values(cfg_text)["confluence_attachment_max_mb"])
    if why == "mode":
        return "Вложения Confluence: допустимо «все», «только картинки» или «не скачивать»"
    if why == "limit":
        return "Предел размера вложения Confluence: нужно целое число МБ от 0 (0 — без предела)"
    return ""


def engine_status_of(project: str) -> dict:
    """Статус версии движка проекта относительно этого кита (`aurora_common.engine_status`): карточка проекта, гейт
    маршрутов и Cron, «Обновить все» и `kit:doctor` отвечают из одного определения «отстал»."""
    from aurora_common import engine_status, kit_engine_api
    return engine_status(project, kit_version(), kit_engine_api(KIT))


def project_card(path: str) -> dict:
    cfg = read_text(os.path.join(path, "aurora.config.yaml"))
    ver = read_text(storage_path(path, "aurora_version.txt")).strip()
    est = engine_status_of(path)
    env = os.path.join(path, ".env.aurora.local")
    env_text = read_text(env)
    def filled(name):
        # \s после «=» съедает переводы строк и цепляет следующую непустую строку файла:
        # пустой токен показывался как «заполнен». Разделители ищем только внутри строки.
        m = re.search(rf"^{name}[ \t]*=[ \t]*(\S.*)$", env_text, re.M)
        return bool(m and m.group(1).strip())
    return {
        "path": path,
        "id": path,
        "name": config_value(cfg, "name") or os.path.basename(path),
        "slug": config_value(cfg, "slug"),
        "engine": ver or "—",
        "kit": kit_version(),
        # Отстал — только если движок СТАРШЕ кита (или обновление оборвалось); «новее кита» — не отставание (BL-LCY-01)
        "behind": est["status"] in ("behind_minor", "behind_patch", "partial"),
        "ahead": est["status"] == "ahead" or est["stamp_ahead"],
        # Только коды и числа: причины (русский текст движка) панель в ответ не кладёт — английский режим их не переведёт
        "engine_status": {"status": est["status"], "engine_api": est["engine_api"], "kit_api": est["kit_api"],
                          "blocks": est["blocks"], "stamp_ahead": est["stamp_ahead"]},
        # Копия движка в .aurora/ на этой машине: у клона проекта её нет, пока панель не подготовит.
        "engine_state": engine_info(path),
        "space": config_value(cfg, "space"),
        "jira_key": config_value(cfg, "project_key"),
        "privacy": config_value(cfg, "scrub", "report"),
        "has_env": os.path.isfile(env),
        # Каким модулям есть чем авторизоваться. Имена переменных модуль объявляет
        # префиксом (CONFLUENCE_PAT, NOTION_PAT…), поэтому список читаем из самого
        # файла доступов, а не держим в панели перечень известных продуктов.
        "tokens": sorted({m.group(1) for m in re.finditer(
            r"^([A-Z][A-Z0-9_]*?)_(?:PAT|PERSONAL_TOKEN|PASSWORD)[ \t]*=[ \t]*\S", env_text, re.M)}),
        "confluence_token": filled("CONFLUENCE_PERSONAL_TOKEN") or filled("CONFLUENCE_PAT"),
        "jira_token": filled("JIRA_PERSONAL_TOKEN") or filled("JIRA_PAT"),
        "git_branch": git_branch(path),
        "dirty": git_dirty_count(path),
        # Упавшая автоматика Git — отметка на пункте меню, пока следующая не пройдёт.
        "git_alert": bool(GS.alert(path)),
        "git_provider": GS.provider_quick(path),
        # Дата обновления базы — из git проекта, общая для команды (1.168.0).
        "kb_updated": KBU.read(path),
    }


UI_INCLUDE = re.compile(r"^<!--@include ([\w.-]+)-->\n", re.M)


def ui_source(limit: int = 4_000_000) -> str:
    """Страница панели целиком: оболочка `index.html` плюс стили и скрипт из соседних файлов.

    В браузер уходит один самодостаточный документ, как и раньше: куски (`panel.css`,
    `panel.js`) подставляются сюда на каждый запрос. Подставляется только файл из папки
    страницы по простому имени — не путь, который можно подсунуть.
    """
    html = read_text(UI, limit=limit)
    folder = os.path.dirname(UI)
    return UI_INCLUDE.sub(lambda m: read_text(os.path.join(folder, m.group(1)), limit=limit),
                          html)


def ui_version() -> str:
    """Версия панели объявлена в самом HTML — там же, где она используется."""
    m = re.search(r'const UI_VERSION = "([^"]+)"', ui_source(limit=400_000))
    return m.group(1) if m else "—"


def update_all_projects(roots: list, apply: bool) -> dict:
    """Обновить движок во ВСЕХ отставших проектах разом. → отчёт по каждому.

    Проектов на машине десятки, и обновлять их по одному — работа, которую человек
    откладывает: отставший движок ломает маршрут на середине, объявив предыдущие шаги
    успешными. Пока обновление стоит десяти кликов на проект, оно не делается вовсе.

    Обновляем только те, чей движок разошёлся с китом. Каждый проект — своим запуском
    `aurora_update.py`: он сам решает, что перезаписать, что положить рядом как `.new`,
    и сам переставляет git-хук. Сбой на одном проекте не отменяет остальные — отчёт
    называет каждый поимённо.
    """
    if not kit_is_source():
        return {"error": "панель поднята не из кита — обновлять нечем"}
    rows, skipped, done, failed = [], [], 0, 0
    for p in find_projects(roots):
        est = p.get("engine_status") or {}
        if est.get("stamp_ahead") or not p.get("behind"):
            if est.get("status") in ("ahead", "pinned") or est.get("stamp_ahead"):
                # Движок или штамп НОВЕЕ кита (или проект ведёт движок сам) обновление не понижает: отдельная строка отчёта.
                name = p.get("name") or p["path"]
                if est.get("status") == "pinned" and not est.get("stamp_ahead"):
                    skipped.append({"name": name, "path": p["path"], "status": "pinned",
                                    "note": "проект ведёт движок сам (aurora.update_ignore.txt) — обновление его не трогает"})
                else:
                    skipped.append({"name": name, "path": p["path"], "status": "ahead",
                                    "note": "движок или штамп проекта новее кита — обновление его не понизит"})
            continue
        with JOBS_LOCK:
            busy = [j["cmd"] for j in JOBS.values() if not j["done"] and j["project"] == p["path"]]
        if busy:
            skipped.append({"name": p.get("name") or p["path"], "path": p["path"], "status": "busy",
                            "note": f"в проекте идёт запуск ({busy[0]}) — обновление после него"})
            continue
        args = [python_executable(), os.path.join(KIT, "scripts", "aurora_update.py"), p["path"]]
        if apply:
            args.append("--apply")
        cp = subprocess.run(args, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=600)
        ok = cp.returncode == 0
        done += ok
        failed += not ok
        tail = ((cp.stderr if not ok else cp.stdout) or cp.stdout or "").strip().splitlines()
        migration = local_storage.status(p["path"]) if apply else {}
        rows.append({"name": p.get("name") or p["path"], "path": p["path"],
                     "was": p.get("engine"), "ok": ok,
                     "why": migration.get("reason") or (tail[-1][:200] if tail else ""),
                     "migration": {k: migration[k] for k in ("phase", "path", "action") if k in migration},
                     "tracked": migration.get("tracked", [])})
    return {"apply": apply, "kit": kit_version(), "updated": done, "failed": failed, "skipped": skipped,
            "projects": rows}


def version_gap(project: str) -> str:
    """Останавливает ли расхождение версий движка проекта и кита маршрут и шаг Cron — и чем это грозит прямо сейчас.

    Панель берёт скрипт из проекта, а которого в проекте нет — из кита. Задумано как
    удобство: новая команда работает в старом проекте сразу. На маршруте это обернулось
    ловушкой. `kb:kind` пришла из кита 1.92 и отработала, `agent:distill` попала в
    `agent_runner.py` проекта 1.85, где такой задачи нет, — и маршрут развалился на
    пятом шаге из четырнадцати, успев объявить четыре предыдущих успешными.

    Один прогон двумя версиями движка — это не «частично сработало». Это база, часть
    которой собрана по одним правилам, часть по другим, и разобрать потом, где чьё,
    нельзя. Решает единый статус (`engine_status`): останавливает оборванное обновление, несовместимый контракт
    (`ENGINE_API` кита новее движка проекта, либо движок проекта новее контракта кита) и — пока у проекта нет замка
    движка — прежнее правило минора. Отставание в патче и движок новее кита маршрут не останавливают.
    → пустая строка, если можно идти; иначе текст для человека.
    """
    st = engine_status_of(project)
    if not st["blocks"]:
        return ""
    ver = st["engine"] or st["stamp"]
    if st["status"] == "updating":
        return "идёт обновление движка проекта — начните маршрут после него."
    if st["status"] == "partial":
        return ("обновление движка проекта оборвалось на середине: повторите «Версия» → «Применить» "
                "или откатите его командой kit:update --rollback.")
    if st["status"] == "ahead" and st["engine_api"] and st["engine_api"] > st["kit_api"]:
        return (f"контракт движка проекта (ENGINE_API {st['engine_api']}) новее, чем у кита ({st['kit_api']}): "
                f"обновите кит {st['kit']}, а движок проекта понижать не нужно.")
    if st["status"] == "ahead":
        return (f"движок проекта {ver} новее кита {st['kit']}: обновите кит (git pull в его папке), "
                "а движок проекта понижать не нужно.")
    if st["engine_api"] and st["kit_api"] > st["engine_api"]:
        return (f"движок проекта {ver} несовместим с китом {st['kit']}: контракт движка изменился "
                f"(ENGINE_API {st['engine_api']} → {st['kit_api']}). Обновите движок проекта: раздел «Версия».")
    return (f"движок проекта {ver}, а панель работает китом {kit_version()}. "
            f"Часть команд пойдёт из проекта, часть из кита — один прогон двумя "
            f"версиями. Обновите движок проекта: раздел «Версия».")


def kit_version() -> str:
    return read_text(os.path.join(KIT, "VERSION")).strip() or "—"


def engine_info(project: str) -> dict:
    """Движок проекта на этой машине коротко — для карточки проекта, баннера и «Версии».

    Сверку делает `aurora_update.engine_state` (тот же код, что у `kit:doctor`): `ok`, `missing`
    (клон без `.aurora/`), `incomplete` (не хватает файлов манифеста), `stale` (копия старше кита)
    или `unknown`. `files` — первые недостающие, `missing` — сколько их всего."""
    try:
        import aurora_update as AU
        st = AU.engine_state(Path(project))
    except Exception:  # noqa: BLE001 — сверка не роняет список проектов
        return {"state": "unknown", "missing": 0, "total": 0, "copy": "", "legacy": False, "files": []}
    return {"state": st["state"], "missing": len(st["missing"]), "total": st["total"],
            "copy": st["copy"], "legacy": st["legacy"], "files": st["missing"][:8], "status": st.get("status", "unknown")}


def engine_fallback_note(project: str, script: str, path: str) -> str:
    """Строка для «Консоли» и журнала прогона, когда скрипт взят из кита вместо движка проекта.

    `script_path` берёт скрипт из `.aurora/scripts/` проекта, а которого там нет — из кита: клон
    проекта без `.aurora/` «работал» на скриптах кита, и никто об этом не знал. Это по-прежнему
    так (что исполняется — не меняется), но теперь вслух: состояние движка и чем его лечить.
    Скрипты, которые по замыслу идут из кита (`KIT_SIDE`), и состояние `ok`/`stale` — молча."""
    if not project or script in KIT_SIDE or os.path.realpath(project) == os.path.realpath(KIT):
        return ""
    if os.path.realpath(os.path.dirname(path)) != os.path.realpath(os.path.join(KIT, "scripts")):
        return ""                                   # скрипт взят из проекта
    info = engine_info(project)
    if info["state"] not in ("missing", "incomplete"):
        return ""
    what = ("движка проекта на этом компьютере нет" if info["state"] == "missing" else
            f"движок проекта неполный: нет {info['missing']} из {info['total']} файлов")
    return (f"⚠️ движок проекта: {info['state']} — {what}; скрипт {script} взят из кита, а не из проекта. "
            "«Версия» → «Подготовить проект»")


ENGINE_LOCKS: dict = {}          # по замку на проект: подготовка одного не ждёт другого
ENGINE_LOCKS_GUARD = threading.Lock()


def engine_prepare_action(project: str) -> dict:
    """«Подготовить проект»: достроить движок в `.aurora/` этой машины (`aurora_update.engine_prepare`).

    Файлов проекта и git это не касается — только копия движка, которая в git не едет. Панель зовёт
    действие сама при выборе проекта без движка и по кнопке «Версия». Пока в проекте идёт запуск,
    движок не подменяется: один прогон двумя версиями — худшее из состояний. Результат остаётся в
    истории «Консоли» строкой `kit:update --engine-only`."""
    with ENGINE_LOCKS_GUARD:
        lock = ENGINE_LOCKS.setdefault(os.path.realpath(project), threading.Lock())
    if not lock.acquire(blocking=False):
        return {"error": "подготовка движка уже идёт — подождите несколько секунд"}
    try:
        with JOBS_LOCK:
            busy = [j["cmd"] for j in JOBS.values() if not j["done"] and j["project"] == project]
        if busy:
            return {"error": f"в проекте идёт запуск ({busy[0]}) — движок подготовится после него"}
        import aurora_update as AU
        held = AU.agent_running(Path(project))         # замок агента: пишущий прогон не из панели тоже в счёт
        if held:
            return {"error": f"в проекте идёт прогон агента ({held}) — движок подготовится после него"}
        t0, started = time.time(), utc_stamp()
        try:
            res = AU.engine_prepare(Path(project))
        except Exception as e:  # noqa: BLE001 — сломанный кит или диск: человеку причина, а не трассировка
            return {"error": f"подготовка движка не вышла: {type(e).__name__}: {e}"}
        if res["reason"] == "legacy":
            return {"error": "движок проекта ещё в прежней папке .opencode/ — его переезд делает "
                             "«Версия» → «Предпросмотр обновления» → «Применить»", "state": engine_info(project)}
        if res["reason"] == "no_kit":
            return {"error": "кит с манифестом не найден — подготовить движок нечем"}
        if res["reason"] == "update_running":
            return {"error": "обновление этого проекта уже идёт — движок подготовится после него"}
        if res["reason"] == "agent_running":
            return {"error": f"в проекте идёт прогон агента ({res['held']}) — движок подготовится после него"}
        if res["reason"]:
            return {"error": "это не проект Aurora (нет AuroraKnowledgeDB/)"}
        record_engine_run(project, AU.engine_report(res, True), res, started, time.time() - t0)
        return {"ok": res["ok"], "before": res["before"], "after": res["after"],
                "created": len(res["created"]), "refreshed": len(res["refreshed"]),
                "removed": len(res["removed"]), "shared": len(res["shared"]), "failed": res["failed"][:5],
                "files": res["created"][:6], "ahead": res["ahead"], "ignored": res["ignored"],
                "state": engine_info(project)}
    finally:
        lock.release()


def record_engine_run(project: str, lines: list, res: dict, started: str, seconds: float) -> None:
    """Подготовка движка в истории «Консоли»: тот же архив прогона, что у команды, со строками отчёта."""
    run_id = utc_slug() + "-" + secrets.token_hex(3)
    base = os.path.join(runs_dir(project), run_id)
    try:
        os.makedirs(base, exist_ok=True)
        with open(os.path.join(base, "console.log"), "w", encoding="utf-8") as f:
            f.write("\n".join(lines) + "\n")
    except OSError:
        return                  # история — удобство: не записалась, подготовка от этого не хуже
    args = ["--engine-only", "--apply"]
    RR.write_meta(base, {"kind": "command", "id": run_id, "parent": "",
                         "title": ("kit:update " + " ".join(args)).strip(), "cmd": "kit:update",
                         "args": args, "started": started, "who": who(project), "kit": kit_version(),
                         "status": "done", "rc": 0 if res["ok"] else 1, "finished": utc_stamp(),
                         "seconds": int(seconds),
                         "timing": T.legacy_timing(int(seconds), None)})
    trim_runs(project)


def git_branch(path: str) -> str:
    try:
        out = subprocess.run(["git", "-C", path, "branch", "--show-current"],
                             capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=15)
        return out.stdout.strip()
    except Exception:
        return ""


def git_dirty_count(path: str) -> int:
    try:
        out = subprocess.run(["git", "-C", path, "status", "--porcelain"],
                             capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=30)
        return len([l for l in out.stdout.splitlines() if l.strip()
                    and "__pycache__" not in l])
    except Exception:
        return 0


# -------------------------------------------------------------------- здоровье

# Скрипты, которые работают ОТ kit'а: они читают манифест, схему папок и версию kit'а.
# Копия такого скрипта внутри проекта не знает, где kit, и падает на отсутствующем
# манифесте — именно так ломался «Предпросмотр обновления» в панели.
# `aurora_setup.py` тоже отсюда: у проекта лежит копия времён его установки, и режим
# формы (--json) в ней может отсутствовать — панель всегда работает с текущей версией.
KIT_SIDE = ("aurora_update.py", "install_aurora.py", "kit_commands.py", "aurora_setup.py")


def kit_is_source() -> bool:
    """Панель поднята из самого кита, а не из копии движка внутри проекта.

    Команды `dev:` разрабатывают движок и выполняются в его дереве: тест-кейсы, автотесты
    и `Development/` живут там. В проекте их нет — и показывать их аналитику незачем.
    """
    return (os.path.isfile(os.path.join(KIT, "engine_manifest.txt"))
            and not os.path.isfile(os.path.join(KIT, "aurora.config.yaml")))


def script_path(project: str, script: str) -> str:
    """Где взять скрипт: kit-сторонние — всегда из kit'а, остальные — из движка проекта."""
    if script in KIT_SIDE:
        return os.path.join(KIT, "scripts", script)
    path = os.path.join(project, engine_dir(project), "scripts", script)
    return path if os.path.isfile(path) else os.path.join(KIT, "scripts", script)


def run_capture(project: str, script: str, args: list, timeout: int = 300) -> tuple:
    """→ (rc, stdout+stderr)."""
    path = script_path(project, script)
    if not os.path.isfile(path):
        return 127, f"нет скрипта {script}"
    try:
        p = subprocess.run([python_executable(), path, *args], cwd=project,
                           capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=timeout)
        return p.returncode, (p.stdout or "") + (p.stderr or "")
    except subprocess.TimeoutExpired:
        return 124, f"{script}: превышено время ожидания {timeout} с"
    except Exception as e:
        return 1, f"{script}: {e}"


def _project_paths(projects) -> list:
    """Пути проектов из того, что отдаёт панель: строки или карточки `find_projects`.

    `/api/metrics` зовёт `find_projects`, а тот возвращает карточки (`{"path": ...}`), не
    строки. Передать карточку в `Path()` — TypeError, и раздел «Замеры» показывал
    «отчёты сети не прочитаны» вместо чисел. Принимаем оба вида и убираем повторы.
    """
    out = []
    for project in projects or []:
        path = project.get("path") if isinstance(project, dict) else project
        if path:
            out.append(str(path))
    return list(dict.fromkeys(out))


def _empty_timing(days: int = 7) -> dict:
    """Пустая форма окна: `timing.d` ещё нет — это не ошибка, а честный ноль записей."""
    return {
        "window": {"days": max(0, int(days or 0)), "since": "", "records": 0},
        "runs": [], "services": {},
        "quality": {"approx": False, "records": 0, "truncated": False,
                    "services": ["timing.d"]},
    }


def _empty_usage(reason: str, error: str = "") -> dict:
    """Пустой `/api/usage`, когда модуль учёта не установлен: форма есть, причина названа."""
    return {
        "schema": 2,
        "window": {"from": "", "to": "", "days": 0, "tz": "UTC",
                   "grain": "day", "compare": False},
        "totals": {"source": "usage.d", "approximate": False, "runs": 0, "calls": 0,
                   "calls_failed": 0, "requests": 0, "tokens_in": 0, "tokens_out": 0,
                   "tokens_total": 0, "tokens_failed_in": 0, "tokens_failed_out": 0,
                   "tokens_failed": 0, "tokens_all": 0, "cached_in": None,
                   "reasoning_out": None, "cache_hits": 0, "gen_seconds": 0,
                   "tokens_per_call": None, "tokens_per_run": None},
        "approx": {"source": "timing.d", "approximate": True, "runs": 0, "calls": 0,
                   "tokens_in": 0, "tokens_out": 0, "tokens_total": 0},
        "previous": None, "series": [], "approx_series": [], "by_project": [],
        "by_model": [], "by_provider": [], "by_role": [], "by_task": [],
        "approx_by_project": [],
        "quality": {"records": 0, "records_bad": 0, "records_no_calls": 0,
                    "records_no_breakdown": 0, "records_unknown_provider": 0,
                    "records_unknown_usage": 0, "records_old_schema": 0,
                    "approx_records": 0, "approx_tokens": 0,
                    "approx_suppressed_by_exact": 0, "sources": [],
                    "cached_known": False, "reasoning_known": False,
                    "empty": True, "empty_reason": reason,
                    "truncated": False, "error": error},
        "filters": {}, "options": {},
    }


def usage_state(projects, query: dict) -> dict:
    """`/api/usage`: точные и приблизительные токены, окно и фильтры.

    `key_present` считается здесь, по `local/models.json`, и наружу уходит только
    да/нет/неизвестно. Сам ключ не попадает ни в форму, ни в ответ.
    """
    try:
        import usage_metrics as UM
    except ImportError:  # noqa: BLE001 — старый движок: причина в quality
        return _empty_usage("module_missing", "usage_metrics_unavailable")
    presence = {}
    try:
        for provider in models_data().get("providers") or []:
            presence[str(provider.get("id") or "")] = bool(str(provider.get("key") or ""))
    except Exception:  # noqa: BLE001 — настройка моделей не должна ронять чтение токенов
        presence = {}
    return UM.query(projects, query, key_present=presence)


def metrics_state(projects, days: int = 7) -> dict:
    """«Замеры»: сеть/VPN, сервисные метрики прогонов и токены по проектам и моделям.

    Это не «Отчёты» (те — дашборды Jira/Confluence проекта): здесь эксплуатационные
    замеры всего кита, без выбранного проекта."""
    try:
        import net_report as NR
        import usage_log as UL
    except ImportError as e:  # noqa: BLE001 — старый движок: раздел скажет, чего не хватает
        return {"error": f"модули замеров не установлены: {e}",
                "net_error": f"модули замеров не установлены: {e}",
                "timing_error": f"модули замеров не установлены: {e}",
                "net": [], "tokens": {}, "timing": _empty_timing(days),
                "days": max(0, int(days or 0)), "since": 0.0}
    projects = _project_paths(projects)
    days = max(0, int(days or 0))
    since = (time.time() - days * 86400) if days else 0.0
    timing_error = ""
    try:
        timing = T.window_metrics(projects, days=days, limit=200)
    except Exception as e:  # noqa: BLE001 — замеры прогонов не прячут сеть и токены
        timing = _empty_timing(days)
        timing_error = f"замеры прогонов не прочитаны: {type(e).__name__}"
    try:
        net = NR.list_reports(projects, since=since, limit=200)
    except Exception as e:  # noqa: BLE001 — один битый снимок не прячет остальные
        net = []
        net_error = f"отчёты сети не прочитаны: {type(e).__name__}: {e}"
    else:
        net_error = ""
    try:
        tokens = UL.summary(projects, days=days)
    except Exception as e:  # noqa: BLE001
        tokens = {"error": f"учёт токенов не прочитан: {type(e).__name__}: {e}"}
    return {"days": days, "since": since, "net": net, "tokens": tokens,
            "timing": timing, "error": net_error, "net_error": net_error,
            "timing_error": timing_error}


def report_state(project: str) -> dict:
    """Что панель знает про отчёты проекта: собран ли, чем настроен, чего не хватает.

    Читаем через тот же `paths.py`, что и сам отчёт: иначе панель и генератор
    расходятся в том, где лежит ростер, и человек правит не тот файл.
    """
    pkg = os.path.join(project, engine_dir(project), "reports", "analyst")
    if not os.path.isdir(pkg):
        pkg = os.path.join(KIT, "reports", "analyst")
    if not os.path.isdir(pkg):
        return {"reports": [], "error": "пакет отчётов не установлен — обновите движок"}

    # paths.py считает пути от текущего каталога, а панель работает сразу с несколькими
    # проектами: спрашиваем отдельным процессом с нужным cwd, а не меняем свой.
    probe = ("import json,sys; sys.path.insert(0, sys.argv[1]); import paths; "
             "print(json.dumps({'project': paths.PROJECT_NAME, 'year': paths.YEAR, "
             "'output': paths.OUTPUT_PATH, 'roster': paths.ROSTER_PATH, "
             "'events': paths.EVENTS_PATH, 'data_dir': paths.DATA_DIR}))")
    p = None
    try:
        p = subprocess.run([python_executable(), "-c", probe, pkg], cwd=project,
                           capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=30)
        cfg = json.loads(p.stdout[p.stdout.index("{"):p.stdout.rindex("}") + 1])
    except Exception as e:
        # Разбор чужого вывода без самого вывода — это «substring not found» и тупик:
        # настоящая причина (нет модуля, битый конфиг) лежит в stderr.
        tail = (p.stderr or "").strip().splitlines() if p else []
        return {"reports": [],
                "error": f"не удалось прочитать настройки отчёта: {tail[-1] if tail else e}"}

    def entry(path: str) -> dict:
        ok = os.path.isfile(path)
        return {"path": os.path.relpath(path, project), "exists": ok,
                "size": os.path.getsize(path) if ok else 0,
                "mtime": os.path.getmtime(path) if ok else 0}

    # Без этих выгрузок считать нечего, и «Собрать» без похода в Jira не сработает.
    # (история версий добавляется ниже, после сборки записи отчёта)
    cache = {n: os.path.isfile(os.path.join(cfg["data_dir"], n))
             for n in ("issues.json", "full_status.json", "confluence_raw_metadata.json")}
    return {"reports": [{
        "id": "analyst",
        "title": "Эффективность аналитиков",
        "cmd": "ops:report",
        "project": cfg["project"],
        "year": cfg["year"],
        "output": entry(cfg["output"]),
        "roster": entry(cfg["roster"]),
        "events": entry(cfg["events"]),
        "cached": all(cache.values()),
        "missing_cache": [n for n, ok in cache.items() if not ok],
        "history": keep_version(project, "analyst", cfg["output"]),
    }]}


REPORT_HISTORY = os.path.join("Artifacts", "reports", "_history")


def history_dir(project: str, report_id: str) -> str:
    return os.path.join(project, REPORT_HISTORY, os.path.basename(report_id))


def versions(project: str, report_id: str) -> list:
    """Сохранённые версии отчёта, свежие сверху."""
    folder = history_dir(project, report_id)
    if not os.path.isdir(folder):
        return []
    out = []
    for name in os.listdir(folder):
        full = os.path.join(folder, name)
        if not os.path.isfile(full) or not name.endswith(".html"):
            continue
        out.append({"stamp": os.path.splitext(name)[0],
                    "size": os.path.getsize(full),
                    "when": mtime_stamp(full)})
    return sorted(out, key=lambda x: x["stamp"], reverse=True)


def keep_version(project: str, report_id: str, output: str) -> list:
    """Сохранить текущий отчёт в историю, если он новее последней сохранённой версии.

    Отчёт собирается в один и тот же файл, и каждая сборка затирает прежний. Ошибка в
    выгрузке или в ростере — и вместо рабочего отчёта остаётся испорченный, а сравнить
    показатели с прошлой неделей уже не с чем.

    Копию делаем при взгляде на вкладку, а не при нажатии кнопки: отчёт собирают и из
    терминала, и маршрутом, и копия должна появиться в любом случае.
    """
    src = output if os.path.isabs(output) else os.path.join(project, output)
    if not os.path.isfile(src):
        return versions(project, report_id)
    folder = history_dir(project, report_id)
    stamp = utc_slug("%Y-%m-%d_%H%M", os.path.getmtime(src))
    dst = os.path.join(folder, stamp + ".html")
    if not os.path.isfile(dst):
        try:
            os.makedirs(folder, exist_ok=True)
            shutil.copy2(src, dst)
        except OSError:
            pass            # не смогли сохранить копию — это не повод не показать отчёт
    return versions(project, report_id)


def report_version_path(project: str, report_id: str, stamp: str) -> str:
    """Путь к сохранённой версии — только из списка, а не из запроса.

    Имя приходит из браузера, и подставить в него путь стоит недорого. Поэтому сверяем
    со списком того, что действительно лежит в истории: чего в нём нет, того не выдаём.
    """
    if not any(v["stamp"] == stamp for v in versions(project, report_id)):
        return ""
    return os.path.join(history_dir(project, report_id), stamp + ".html")


def forget_version(project: str, report_id: str, stamp: str) -> dict:
    path = report_version_path(project, report_id, stamp)
    if not path:
        return {"error": "такой версии отчёта нет"}
    try:
        os.remove(path)
    except OSError as e:
        return {"error": f"не удалось удалить: {e.strerror or e}"}
    return {"ok": True, "left": len(versions(project, report_id))}


# Здоровье считается частями: линтер всей базы и список дел человеку — десятки секунд на
# крупном проекте, остальное — секунды. Целиком подряд выходила минута, и всё это время
# «Здоровье» и Мостик стояли пустыми. Теперь панель спрашивает части отдельно и рисует
# каждую, как придёт; целиком (без `part`) части считаются одновременно.
HEALTH_PARTS = ("files", "stats", "doctor", "mirrors", "build", "templates", "rebuild", "lint", "todo")


def _health_stats(project: str, lang: str) -> dict:
    rc, out = run_capture(project, "aurora_stats.py", ["--json"])
    try:
        stats = json.loads(out[out.index("{"):out.rindex("}") + 1])
    except Exception:
        stats = {"error": out.strip()[:400]}
    return {"stats": stats}


def _health_templates(project: str, lang: str) -> dict:
    """Доля карточек, заведённых по шаблону (`template:` в шапке): по ней видно, переведён ли проект на новую схему.
    Считает кит, а не движок проекта, — поэтому число есть и у проекта на старом движке. Читает только шапки."""
    try:
        return {"templates": CARDS.template_coverage(project, CARDS.safe_registry(project, KIT))}
    except Exception as e:  # noqa: BLE001 — показатель не повод ронять здоровье: нет числа — нет плитки
        return {"templates": {"error": f"{type(e).__name__}: {str(e)[:200]}"}}


def _health_rebuild(project: str, lang: str) -> dict:
    """Начатая и не законченная пересборка с нуля (1.189.0): отметка `kb:reset`, если она есть. Читает один маленький
    файл. Пусто — пересборки нет или она закончена; тогда плитки на Мостике и в «Здоровье» не рисуются."""
    try:
        import kb_reset as KR
        live = KR.in_progress(project)
    except Exception:  # noqa: BLE001 — отметка не читается: плитки нет, здоровье не страдает
        return {"rebuild": {}}
    if not live:
        return {"rebuild": {}}
    return {"rebuild": {"active": True, "started": live.get("started", ""), "tag": live.get("tag", ""),
                        "commit": live.get("commit", ""), "cards_before": live.get("cards_before")}}


def _health_lint(project: str, lang: str) -> dict:
    # Полный линт вместо --summary: он стоит те же полсекунды, но заодно отдаёт разбивку
    # по видам ошибок — из неё дашборд показывает то, что человек чинит отдельными
    # командами (конфликты синонимов, двойники), а не только общее число.
    rc_l, lint = run_capture(project, "kb_lint.py", [])
    m = re.search(r"карточек (\d+), ошибок (\d+)", lint)
    lint_info = {"cards": int(m.group(1)), "errors": int(m.group(2))} if m else {"raw": lint[:300]}
    lint_info["kinds"] = {k.strip(): int(n)
                          for k, n in re.findall(r"^## (.+?):\s*(\d+)\s*$", lint, re.M)}
    # Сколько ошибок появилось после последней «Починить базу». Нет остатка — починку не
    # запускали, и новым считается всё.
    mf = re.search(r"нового после починки: (\d+)", lint)
    if "errors" in lint_info:
        lint_info["fresh"] = int(mf.group(1)) if mf else lint_info["errors"]
    baseline = read_text(os.path.join(project, "AuroraKnowledgeDB", "meta", "lint_baseline.txt")).strip()
    lint_info["baseline"] = int(baseline) if baseline.isdigit() else None
    return {"lint": lint_info}


def doctor_start_failure(rc: int, tail: str) -> str:
    """Причина, по которой doctor не запустился: код выхода и хвост его вывода (если он есть)."""
    if tail:
        return f"doctor не запустился (код {rc}): {tail}"
    return f"doctor не запустился (код {rc})"


def failure_tail(text: str, limit: int = 1500) -> str:
    """Хвост вывода упавшего процесса для сообщения человеку: одной строкой, без префикса
    «aurora: » (его ставит защита версии Python) и без обрезки посреди предложения — иначе
    английская панель не узнаёт текст защиты и показывает его по-русски."""
    text = " ".join((text or "").split())
    if text.startswith("aurora: "):
        text = text[len("aurora: "):]
    if len(text) > limit:
        text = text[-limit:]
        cut = text.find(". ")
        if 0 <= cut < limit // 2:
            text = text[cut + 2:]
    return text


def restart_probe_failure(tail: str, rc: int = 2) -> str:
    """Отказ перезапуска: новая версия не стартует; хвост stderr пробы (если он есть).

    Код 2 — защита версии Python (новой версии нужен интерпретатор новее этого), любой другой
    (1 — синтаксис, 3 — падение при импорте) — дефект самой новой версии, и на Python он не
    сваливается: человеку нужен другой совет, поэтому и текст другой.
    """
    # Совет внутри причины: карточка «О программе» держит только её, а повторный перезапуск при
    # дефекте кода откажет снова, пока кит не исправлен или не откачен. Старая панель жива и держит
    # порт: простой запуск лишь откроет её, заменяет её только `--restart`.
    if rc == 2:
        if tail:
            return ("новая версия не запустится на этом Python — панель не перезапущена; "
                    f"запустите её заново из терминала под более новым Python командой aurora.py cockpit --restart: {tail}")
        return ("новая версия не запустится на этом Python — панель не перезапущена; "
                f"запустите её заново из терминала под более новым Python командой aurora.py cockpit --restart (код {rc})")
    if tail:
        return ("новая версия не загружается из-за ошибки в её коде — панель не перезапущена; "
                f"повторный перезапуск откажет, пока кит не исправлен или не откачен: {tail}")
    return ("новая версия не загружается из-за ошибки в её коде — панель не перезапущена; "
            f"повторный перезапуск откажет, пока кит не исправлен или не откачен (код {rc})")


def _health_doctor(project: str, lang: str) -> dict:
    rc_d, doc = run_capture(project, "aurora_doctor.py", [])
    # Блокер — строка `ERROR:` («что → как исправить»), за ней — `WHY:` («почему мешает»).
    # Список причин идёт параллельно находкам: отчёт «Блокеры» на «Здоровье» собирает
    # все три части; у движка старше 1.161.0 причин нет — пустые строки.
    d_errors, d_why = [], []
    for line in doc.splitlines():
        if line.startswith("ERROR:"):
            d_errors.append(line[7:].strip())
            d_why.append("")
        elif line.startswith("WHY:") and d_errors:
            d_why[-1] = line[5:].strip()
    launch_error = ""
    if rc_d not in (0, 1) and not d_errors:
        # doctor не запустился (старый Python, нет скрипта, таймаут): пустой список «блокеров»
        # выглядел бы как «всё хорошо» — показываем причину явно
        launch_error = doctor_start_failure(rc_d, failure_tail(doc))
        d_errors.append(launch_error)
        d_why.append("")
    return {"doctor": {
        "launch_error": launch_error,
        "rc": rc_d,
        "errors": d_errors,
        "blocker_why": d_why,
        "warns": [l[6:].strip() for l in doc.splitlines() if l.startswith("WARN:")],
        "engine": (re.search(r"^движок:\s*(\S+)", doc, re.M) or [None, "—"])[1],
        "privacy": (re.search(r"privacy\.scrub = (\w+)", doc) or [None, "report"])[1],
    }}


def _health_mirrors(project: str, lang: str) -> dict:
    # Аудит отдаёт итог по каждому зеркалу сам: разбирать его текст позиционно
    # («первое MISSING — Confluence, второе — Jira») нельзя, зеркал бывает сколько угодно.
    rc_a, aud = run_capture(project, "sync_audit.py", ["--json"])
    try:
        mirrors = json.loads(aud[aud.index("{"):aud.rindex("}") + 1]).get("mirrors", {})
    except Exception:
        # движок проекта старее 1.28 и про --json не знает: читаем обычный отчёт,
        # но по заголовкам разделов, а не по порядку чисел
        rc_a, aud = run_capture(project, "sync_audit.py", [])
        mirrors = {}
        for chunk in re.split(r"^## ", aud, flags=re.M)[1:]:
            name = chunk.split("(", 1)[0].strip()
            nums = re.search(r"MISSING: \*\*(\d+)\*\*.*?ORPHAN: \*\*(\d+)\*\*", chunk, re.S)
            if name and nums:
                mirrors[name] = {"missing": int(nums.group(1)), "orphan": int(nums.group(2))}
    return {"mirrors": mirrors}


def _health_files(project: str, lang: str) -> dict:
    # Трассировку и остаток человеку читаем с диска, а не запуском команд: обе уже
    # посчитаны, а дашборд открывают чаще, чем пересчитывают базу.
    trace = {}
    tp = os.path.join(project, "AuroraKnowledgeDB", "meta", "trace", "trace-summary.json")
    if os.path.isfile(tp):
        try:
            trace = json.loads(read_text(tp, limit=20_000))
        except ValueError:
            trace = {}
    return {"agent": last_agent_run(project), "kb_updated": KBU.read(project),
            "sources": localized_sources(sources(project), lang), "runs": read_runlog(project),
            "trace": trace, "source_health": source_health(project),
            "index": index_health(project), "ping": ping_state(project),
            "unfinished": unfinished(project),
            "corrections": corrections_state(project),
            "retrieval": retrieval_state(project)}


HEALTH_FN = {"files": _health_files, "stats": _health_stats, "doctor": _health_doctor,
             "mirrors": _health_mirrors, "lint": _health_lint,
             "build": lambda project, lang: {"build": build_progress(project)},
             "templates": _health_templates,
             "rebuild": _health_rebuild,
             "todo": lambda project, lang: {"todo": todo_count(project)}}


HEALTH_QUICK = ("files", "stats", "doctor", "mirrors", "build", "templates", "rebuild")
HEALTH_SLOW = ("lint", "todo")
# Части здоровья живут в памяти панели (1.166.0). Считались они на каждую загрузку
# страницы — минуты на шесть проектов, — и Мостик при каждом заходе «обновлялся»
# спиннерами. Теперь они считаются при запуске панели, по кнопке «Обновить» и после
# команды, запущенной в проекте (`fresh`); остальное время страница берёт готовое.
HEALTH_CACHE: dict = {}           # (проект, часть, язык) → {"data": {...}, "at": время}
HEALTH_RUNNING: dict = {}         # тот же ключ → threading.Event идущего счёта
HEALTH_LOCK = threading.Lock()


def _health_key(project: str, part: str, lang: str) -> tuple:
    # Язык — только у «файлов»: там описания источников; остальное — числа и вывод движка.
    return os.path.realpath(project), part, (lang if part == "files" else "")


def health_part(project: str, part: str, lang: str = DEFAULT_LANG, fresh: bool = False) -> dict:
    """Часть здоровья: из памяти панели или посчитанная сейчас. → {"data", "at"}.

    Ту же часть, которую уже считают, второй раз не запускаем — ждём готовую: страница
    могла открыться, пока панель прогревает здоровье на старте."""
    key = _health_key(project, part, lang)
    while True:
        with HEALTH_LOCK:
            hit = HEALTH_CACHE.get(key)
            if hit and not fresh:
                return hit
            ev = HEALTH_RUNNING.get(key)
            mine = ev is None
            if mine:
                ev = HEALTH_RUNNING[key] = threading.Event()
        if not mine:
            ev.wait(timeout=1800)
            fresh = False            # досчитанное другим только что — и есть свежее
            continue
        try:
            row = {"data": HEALTH_FN[part](project, lang), "at": time.time()}
            with HEALTH_LOCK:
                HEALTH_CACHE[key] = row
            return row
        finally:
            with HEALTH_LOCK:
                HEALTH_RUNNING.pop(key, None)
            ev.set()


def health(project: str, lang: str = DEFAULT_LANG, part: str = "", fresh: bool = False) -> dict:
    """Здоровье проекта. `part` — части через запятую (`HEALTH_PARTS`); без него — всё.

    Части берутся из памяти панели (`health_part`), `fresh` — пересчитать. Без `part` —
    всё и заново: так здоровье зовут скрипты и проверки, им нужно сейчас, а не утреннее.

    Чей это результат — называет сам ответ. Счёт идёт секундами, проект за это время
    меняют, и страница без этой метки показывала замечания одного проекта под именем другого.
    """
    parts = [x for x in str(part or "").split(",") if x in HEALTH_FN] if part else list(HEALTH_PARTS)
    out = {"project": project}
    if part:
        out["parts"] = parts
        out["at"] = {}
    if not parts:
        return out
    if part:
        def one(x):
            return x, health_part(project, x, lang, fresh)
    else:
        def one(x):
            return x, {"data": HEALTH_FN[x](project, lang)}
    # Части — отдельные процессы движка: вместе они идут столько, сколько самая долгая.
    from concurrent.futures import ThreadPoolExecutor
    with ThreadPoolExecutor(max_workers=len(parts)) as pool:
        for x, row in pool.map(one, parts):
            out.update(row["data"])
            if part:
                out["at"][x] = row["at"]
    return out


def warm_health(projects_fn) -> None:
    """Прогрев на старте панели: быстрые части всех проектов, потом долгие — по проекту за
    раз, чтобы линтеры всех баз не толкались разом. Страница, открытая раньше, ждёт
    уже идущий счёт, а не запускает свой."""
    try:
        paths = [p["path"] for p in projects_fn()]
    except Exception:  # noqa: BLE001 — прогрев не роняет панель
        return
    for parts in (HEALTH_QUICK, HEALTH_SLOW):
        for path in paths:
            try:
                health(path, DEFAULT_LANG, ",".join(parts))
            except Exception as e:  # noqa: BLE001
                print(f"здоровье {path}: не посчиталось при старте — {type(e).__name__}: {e}",
                      flush=True)


def retrieval_state(project: str) -> dict:
    """Когда последний раз смотрели выдачу и менялся ли порядок.

    Читаем с диска: сама проверка — это выборка по всей базе, и делать её на каждое
    открытие дашборда нельзя. «Проверено месяц назад» — тоже ответ, и он говорит больше
    любой цифры.
    """
    path = storage_path(project, "retrieval-last.json")
    if not os.path.isfile(path):
        return {}
    try:
        data = json.loads(read_text(path, limit=2_000_000))
    except ValueError:
        return {}
    return {"when": mtime_stamp(path),
            "queries": len(data)}


sys.path.insert(0, os.path.join(KIT, "scripts"))
from aurora_common import clean_sha, frontmatter   # noqa: E402 — разбор шапки и отпечаток чистовика, один на движок

PING_FILE = "ping-state.json"


def ping_state(project: str, out: str = "", rc: int = 0) -> dict:
    """Состояние связи: что ответило в последнюю проверку и когда она была.

    Результат кладём на диск: без него плитка после перезагрузки панели показывала бы
    «не проверялось», хотя человек проверял пять минут назад, — и он проверял бы снова.
    """
    path = os.path.join(project, engine_dir(project), PING_FILE) if os.path.isdir(
        os.path.join(project, engine_dir(project))) else os.path.join(KIT, PING_FILE)
    if out:
        # Считаем ровно по тем строкам, которые печатает `agent_core --ping`: «✅ №N» и
        # «✗ №N». Первая версия искала «❌», которого скрипт не пишет вовсе, — и плитка
        # сказала бы «3 из 3 отвечают» при мёртвом третьем бэкенде. Найдено на живом
        # прогоне: ровно то, ради чего плитка и заведена.
        alive = len(re.findall(r"^✅ №\d", out, re.M))
        dead = len(re.findall(r"^✗ №\d", out, re.M))
        embed = bool(re.search(r"^✅ Эмбеддинги", out, re.M))
        state = {"when": utc_stamp(), "rc": rc,
                 "alive": alive, "dead": dead, "embed": bool(embed),
                 "tail": "\n".join(out.strip().splitlines()[-12:])}
        try:
            os.makedirs(os.path.dirname(path), exist_ok=True)
            with open(path, "w", encoding="utf-8") as f:
                json.dump(state, f, ensure_ascii=False)
        except OSError:
            pass
        return state
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return {}


def unfinished(project: str) -> dict:
    """Документы, не прошедшие цепочку производства: сколько и как давно начаты.

    Файл артефакта рождается сразу после обогащения, значит брошенная работа остаётся
    видимой. Удалять её движок не должен — это работа человека, пусть и неоконченная, а
    срок автоудаления никто не подберёт правильно, тогда как потеря необратима.
    """
    sys.path.insert(0, os.path.join(KIT, "scripts"))
    import make_kinds as MK
    out, oldest = [], None
    for kind, rec in (MK.read_kinds(project) or {}).items():
        folder = os.path.join(project, rec.get("out") or "")
        if not rec.get("out") or not os.path.isdir(folder):
            continue
        for name in sorted(os.listdir(folder)):
            if not name.endswith(".md"):
                continue
            path = os.path.join(folder, name)
            head = read_text(path, limit=3000)
            if "pipeline:" not in head or "session:" not in head:
                continue          # не наш артефакт: писали руками
            # Старый артефакт без `finalizing:` — готовая работа прежнего движка, если у
            # него прошли `reviewed` и `checked`. Новый обязан пройти и финальную сборку:
            # незаполненный `finalizing` или `form_ok: false` значат, что чистовик не собран.
            chain_ok = ("checked: \u2014" not in head and "finalizing: \u2014" not in head
                        and "drafted: \u2014" not in head and "reviewed: \u2014" not in head
                        and "form_ok: false" not in head)
            has_final = "finalizing:" in head
            if chain_ok:
                if has_final:
                    continue      # новый артефакт прошёл всю цепочку
                # Старый артефакт без `finalizing` готов, только если сам файл это
                # подтверждает: `status: ready` и без замечаний критика. Иначе это
                # брошенный черновик, и панель должна его показать.
                status = re.search(r"^status:\s*[\"']?([A-Za-z_-]+)", head, re.M)
                review = re.search(r"^review_issues:\s*(\d+)", head, re.M)
                if (status and status.group(1).lower() == "ready"
                        and not (review and int(review.group(1)) > 0)):
                    continue
            days = int((time.time() - os.path.getmtime(path)) // 86400)
            stage = next((s for s in ("enriched", "planned", "drafted", "reviewed",
                                      "finalizing", "checked")
                          if f"{s}: —" in head), "?")
            if stage == "?" and "form_ok: false" in head:
                stage = "form"
            elif stage == "?" and not has_final:
                stage = "status"
            out.append({"path": os.path.relpath(path, project), "days": days,
                        "stopped": stage, "kind": kind})
            oldest = max(oldest or 0, days)
    out.sort(key=lambda x: -x["days"])
    return {"count": len(out), "oldest": oldest, "items": out[:20]}


def index_health(project: str) -> dict:
    """Семантический индекс: собран ли, чем, и что в нём разошлось с базой.

    Две болезни, и они разные. «Не в индексе» — карточку не индексировали, лечится
    обычным `kb:embed --apply`. «Устарели» — тело правили после индексации, и поиск по
    смыслу отвечает по старому тексту. Свести их в одно число значит спрятать вторую, а
    она тише и хуже.

    Считаем по отпечаткам с диска: индекс их и хранит. Сети не трогаем — дашборд
    открывают чаще, чем пересобирают индекс.
    """
    path = storage_path(project, "embeddings.json")
    if not os.path.isfile(path):
        return {"built": False}
    try:
        idx = json.loads(read_text(path, limit=20_000_000))
    except ValueError:
        return {"built": False, "broken": True}
    known = idx.get("cards") or {}
    # Меряем ТОЙ ЖЕ линейкой, которой строился индекс: у него своё представление
    # карточки (заголовок, синонимы, хвост тела) и свой отпечаток. Считать по телу
    # карточки значит получить число, похожее на диагноз, но им не являющееся —
    # на живой базе оно показало 1859 «устаревших» из 1867 при целом индексе.
    sys.path.insert(0, os.path.join(KIT, "scripts"))
    import kb_embed as E
    texts = E.card_texts(os.path.join(project, "AuroraKnowledgeDB"))
    total = len(texts)
    missing = sum(1 for n in texts if n not in known)
    stale = sum(1 for n, txt in texts.items()
                if n in known and known[n].get("hash") != E.digest(txt))
    return {"built": True, "model": idx.get("model", "—"), "when": idx.get("built", "—"),
            "cards": len(known), "total": total, "missing": missing, "stale": stale}


def source_health(project: str) -> dict:
    """Сколько документов каждого зеркала и `Raw/` уже стали карточками.

    Панель показывала целостность зеркал (missing/orphan) и молчала о главном: сколько
    из привезённого превратилось в знание. Учёт разбора движок ведёт сам —
    `meta/manifest.json`; считаем по нему, а не запуском команд.
    """
    done = set()
    mp = os.path.join(project, "AuroraKnowledgeDB", "meta", "manifest.json")
    try:
        done = set((json.loads(read_text(mp, limit=8_000_000)).get("sources") or {}))
    except (ValueError, TypeError):
        pass
    out = {}
    for root in ("Sources", "Raw"):
        base = os.path.join(project, root)
        if not os.path.isdir(base):
            continue
        for name in sorted(os.listdir(base)):
            folder = os.path.join(base, name)
            if not os.path.isdir(folder) or name.startswith("."):
                continue
            total = parsed = archived = 0
            for dirpath, dirs, files in os.walk(folder):
                dirs[:] = [d for d in dirs if not d.startswith(".")]
                stale = "_outdated" in dirpath or "_archive" in dirpath
                for f in files:
                    if not f.endswith(".md") or is_folder_guide(f):
                        continue
                    if stale:
                        archived += 1
                        continue
                    total += 1
                    rel = os.path.relpath(os.path.join(dirpath, f), project).replace("\\", "/")
                    if rel in done:
                        parsed += 1
            if total or archived:
                out[f"{root}/{name}"] = {"total": total, "parsed": parsed,
                                         "left": total - parsed, "archived": archived}
    return out


def todo_count(project: str) -> int | None:
    """Сколько дел осталось человеку. Считает `ops:todo`, панель только показывает."""
    rc, out = run_capture(project, "aurora_todo.py", [], timeout=120)
    m = re.search(r"[Дд]ел[оа]?[^\d]{0,20}(\d+)", out)
    n = len(re.findall(r"^\s*\d+\.\s", out, re.M))
    return n or (int(m.group(1)) if m else None)


def build_progress(project: str) -> dict:
    """Где мы в сборке базы из источников — главное число всей работы.

    Дашборд показывал здоровье уже собранного и молчал о том, сколько осталось собрать:
    человек, который ведёт базу, узнавал это только запустив `kb:build`.
    """
    rc, out = run_capture(project, "build_plan.py", ["--status"])
    m = re.search(r"Источников:\s*(\d+)\s*·\s*обработано:\s*(\d+)\s*\((\d+) карточ\w*\)"
                  r"\s*·\s*осталось:\s*(\d+)", out)
    if not m:
        return {}
    total, done, cards, left = (int(m.group(i)) for i in range(1, 5))
    return {"total": total, "done": done, "cards": cards, "left": left,
            "pct": round(done * 100 / total, 1) if total else 0.0}


def last_agent_run(project: str) -> dict:
    """Последний прогон встроенного агента: когда, что сделал, чем кончился оракул."""
    d = os.path.join(project, "AuroraKnowledgeDB", "meta", "agent-runs")
    try:
        files = sorted(f for f in os.listdir(d) if f.endswith(".md"))
    except OSError:
        return {}
    if not files:
        return {}
    text = read_text(os.path.join(d, files[-1]), limit=200_000)
    ok = "**Оракул:** ✅" in text
    why = (re.search(r"\*\*Оракул:\*\*\s*[✅✗]\s*(.+)", text) or [None, ""])[1]
    left = (re.search(r"## Осталось на следующий прогон:\s*(\d+)", text) or [None, "0"])[1]
    return {"file": files[-1], "ok": ok, "why": why.strip(),
            "left": int(left), "task": files[-1].rsplit("_", 1)[-1][:-3]}


# ------------------------------------------------------- журнал запусков проекта

def runlog_path(project: str) -> str:
    """До активации читаем и пишем прежний журнал, после неё только локальный."""
    return storage_path(project, "run_log.md")


RUNLOG_HEAD = """# Журнал запусков

Кто и когда последний раз запускал команду Авроры в этом проекте — на этой машине. Файл
вне git: меняется каждым запуском. Когда база обновлялась в последний раз, для всей команды
говорит `AuroraKnowledgeDB/meta/kb_updated.d/` — части участников в git.

Пишет панель (Cockpit) после каждого запуска — по строке на команду, последний прогон.
Запуски из терминала сюда не попадают: у них нет общей точки, через которую проходят все
команды. Код возврата: 0 — сделано, 1 — команда отработала и нашла, что чинить,
2 и выше — не отработала.

| Команда | Когда (UTC) | Код | Ядро | Кто | Строка запуска | Секунд | Работа (мс) | Простой (мс) |
|---|---|---|---|---|---|---|---|---|
"""


def _runlog_ms(value, approx: bool = False) -> str:
    """Миллисекунды для журнала. Пусто: «нет данных», `~`: приблизительная оценка."""
    if value is None or value == "":
        return ""
    try:
        return ("~" if approx else "") + str(max(0, int(round(float(value)))))
    except (TypeError, ValueError):
        return ""


def _runlog_value(text: str):
    """Число из колонки журнала. Пустая ячейка означает «нет данных», а не ноль."""
    value = str(text or "").strip().lstrip("~").strip()
    if not value:
        return None
    try:
        return max(0, int(round(float(value))))
    except ValueError:
        return None


def read_runlog(project: str) -> dict:
    """Журнал → {команда: запись}. Пустой файл, чужие правки и мусор — просто нет записи."""
    return _read_runlog_file(runlog_path(project))


def _read_runlog_file(path: str) -> dict:
    runs = {}
    for line in read_text(path, limit=200_000).splitlines():
        c = [x.strip() for x in line.strip().strip("|").split("|")] if line.startswith("|") else []
        # Колонка «Секунд» появилась в 1.71.0, работа и простой позже: строки прежних
        # журналов читаются как были, без выдуманных чисел.
        if len(c) not in (6, 7, 9) or not c[0] or c[0] in ("Команда", "---") or set(c[0]) == {"-"}:
            continue
        row = {"at": c[1], "rc": int(c[2]) if c[2].lstrip("-").isdigit() else None,
               "kit": c[3], "who": c[4], "line": c[5],
               "secs": int(c[6]) if len(c) in (7, 9) and c[6].isdigit() else 0}
        if len(c) == 9:
            approx = c[8].startswith("~")
            work, wait = _runlog_value(c[7]), _runlog_value(c[8])
            row["timing"] = {
                "v": 1, "work_ms": work, "service_wait_ms": wait,
                "queue_ms": None, "active_ms": None, "total_ms": None,
                "source": "runlog",
                "confidence": ("unknown" if work is None and wait is None
                               else "approx" if approx else "exact"),
                "quality": {"wait_known": wait is not None, "approx": approx,
                            "legacy": False, "queue_separated": False},
            }
        runs[c[0]] = row
    return runs


def who(project: str) -> str:
    """Имя из git этого проекта — тем же, кем подписаны коммиты рядом."""
    try:
        p = subprocess.run(["git", "config", "user.name"], cwd=project,
                           capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=5)
        if p.returncode == 0 and p.stdout.strip():
            return p.stdout.strip()
    except Exception:
        pass
    try:
        return getpass.getuser()
    except (OSError, ImportError):
        # Windows без переменных LOGNAME/USER/USERNAME: getpass не находит
        # пользователя и падает. Журнал запусков не должен из-за этого терять
        # запись целиком.
        return os.environ.get("USERNAME") or os.environ.get("USER") or "user"


def write_runlog(project: str, cmd: str, rc: int, line: str, secs: int = 0,
                 timing: dict | None = None) -> None:
    """Обновить строку команды. Порядок по имени команды: так дифф остаётся коротким.

    Пишем последний запуск, а не всю хронологию: файл должен оставаться коротким, чтобы
    панель читала его мгновенно. С 1.168.0 он вне git. Когда у прогона есть `timing`,
    рядом с секундами пишутся работа и простой. Старые строки остаются семиколоночными.
    """
    path = runlog_path(project)
    runs = _read_runlog_file(path)
    row = {"at": utc_stamp(), "rc": rc,
           "kit": kit_version(), "who": who(project), "line": line,
           # Сколько заняло в прошлый раз: единственный честный ответ на вопрос
           # «это повисло или так и надо», у команд разброс от секунды до часа.
           "secs": int(secs) or (runs.get(cmd, {}).get("secs") or 0)}
    if isinstance(timing, dict):
        row["timing"] = timing
    runs[cmd] = row

    def cells(c, r):
        out = [c, r["at"], r["rc"], r["kit"], r["who"], r["line"], r.get("secs") or ""]
        t = r.get("timing")
        if isinstance(t, dict):
            q = t.get("quality") or {}
            approx = bool(q.get("approx") or t.get("confidence") == "approx")
            out += [_runlog_ms(t.get("work_ms")), _runlog_ms(t.get("service_wait_ms"), approx)]
        return out

    body = "".join("| " + " | ".join(str(x) for x in cells(c, r)) + " |\n"
                   for c, r in sorted(runs.items()))
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w", encoding="utf-8") as f:
            f.write(RUNLOG_HEAD + body)
    except OSError:
        pass    # журнал — удобство, а не результат работы: не записался, так не записался


RUNS_KEEP = 50      # столько последних прогонов храним в `.aurora/runs` — хронология для сравнения
RUNS_SHOW = 30      # столько показываем в «Консоли»; остальные лежат файлами и открываются по id


def runs_dir(project: str) -> str:
    """Папка архива прогонов: полный вывод каждой команды, чтобы старый и новый можно было
    сравнить после перезапуска, а не только в живом буфере процесса."""
    return os.path.join(project, engine_dir(project), "runs")


def run_archive(project: str, limit: int = 0) -> list:
    """Список сохранённых прогонов: [{id, path}], **свежие сверху**.

    Порядок обратный не для красоты: сравнивают обычно последний прогон с предыдущим, и
    оба должны быть под рукой, а не в конце списка из полусотни. Имя папки начинается с
    даты и времени (`YYYYMMDD-HHMMSS`), поэтому обычная сортировка строк по убыванию —
    это и есть хронология от свежего к старому.

    `limit` ограничивает **показ**, а не хранение: панель берёт последние `RUNS_SHOW`,
    а проверка доступа к логу спрашивает список целиком — иначе прогон, уехавший за
    границу показа, стало бы нельзя открыть, хотя файл на диске есть.
    """
    base = runs_dir(project)
    try:
        names = sorted(os.listdir(base), reverse=True)
    except OSError:
        return []
    if limit > 0:
        names = names[:limit]
    return [{"id": d, "path": os.path.join(base, d, "console.log")} for d in names]


ERROR_TEXT_LIMIT = 500
ERROR_SECRET_FIELDS = frozenset({"prompt", "messages", "request", "response",
                                 "headers", "body"})


def _without_secret_fields(value):
    """Убрать из вложенного detail поля, которых нет в ответе (промпты, тела)."""
    if isinstance(value, dict):
        return {key: _without_secret_fields(item) for key, item in value.items()
                if str(key).strip().lower() not in ERROR_SECRET_FIELDS}
    if isinstance(value, list):
        return [_without_secret_fields(item) for item in value]
    return value


def _scrub_error_text(value) -> str:
    """Текст ошибки без адресов, путей и секретов: наружу уходит только суть."""
    value = _without_secret_fields(value)
    if not isinstance(value, str):
        try:
            value = json.dumps(value, ensure_ascii=False)
        except (TypeError, ValueError):
            value = str(value)
    text = re.sub(r"https?://\S+", "[url]", value)
    # Токен движка узнаётся по префиксу, даже без имени поля: `aur_rm_…` в тексте
    # ошибки — это предъявленный ключ, а не часть сообщения.
    text = G._TOKEN_TEXT.sub("[redacted]", text)
    text = re.sub(r"(?<![\w.-])/(?:Users|home|root|var|tmp|private/(?:var|tmp))/[^\s\"']*",
                  "[path]", text)
    text = re.sub(r"(?i)\b[A-Za-z]:\\+(?:Users|Documents and Settings|Windows\\Temp|Temp)\\"
                  r"[^\s\"']*", "[path]", text)
    text = re.sub(r"(?i)%(?:USERPROFILE|TEMP|TMP)%\\[^\s\"']*", "[path]", text)
    text = re.sub(r"(?i)\b(authorization|cookie|(?:access_|refresh_|id_)?token)\b"
                  r"\s*[:=]\s*(?:bearer\s+)?[^\n]+", r"\1 [redacted]", text)
    text = re.sub(r"(?i)\bbearer\s+[^\s\"']+", "Bearer [redacted]", text)
    return text[:ERROR_TEXT_LIMIT]


def read_run_errors(project: str, run_id: str, limit: int = 50) -> dict:
    """Последние ошибки прогона из `failures.jsonl`; без промптов и полных логов.

    Панель читает файл на сервере, поэтому удалённый клиент не получает доступ к
    локальному архиву. Наружу уходят только `at`, `kind` и очищенный `message`.
    """
    try:
        limit = int(limit)
    except (TypeError, ValueError):
        limit = 50
    limit = max(1, min(100, limit))
    archived = {row["id"]: row for row in run_archive(project)}
    if not run_id or run_id not in archived:
        return {"error": "прогон не найден", "code": "not_found"}
    path = os.path.join(os.path.dirname(archived[run_id]["path"]), "failures.jsonl")
    try:
        with open(path, encoding="utf-8", errors="replace") as f:
            lines = [line.strip() for line in f if line.strip()]
    except OSError:
        return {"errors": [], "count": 0}
    errors = []
    for line in lines[-limit:]:
        try:
            record = json.loads(line)
        except ValueError:
            continue
        if not isinstance(record, dict):
            continue
        raw = ""
        for key in ("error", "message", "text", "detail"):
            if record.get(key) not in (None, ""):
                raw = record[key]
                break
        errors.append({
            "at": _scrub_error_text(record.get("at") or record.get("ts") or ""),
            "kind": _scrub_error_text(record.get("kind") or record.get("stage") or "failure"),
            "message": _scrub_error_text(raw),
        })
    return {"errors": errors, "count": len(errors)}


def trim_runs(project: str) -> None:
    """Оставить последние RUNS_KEEP запусков, старые — удалить: хронология без роста диска.

    Считаются запуски, а не папки: шаги маршрута лежат своими папками с пометкой
    родителя, и счёт по папкам на долгом «Обновить базу» (сотня шагов) удалял бы саму папку
    маршрута посреди прогона. Шаг живёт, пока жив его родитель; идущий прогон не трогаем.
    """
    base = runs_dir(project)
    try:
        dirs = sorted(os.listdir(base))
    except OSError:
        return
    metas = {d: RR.read_meta(os.path.join(base, d)) for d in dirs}
    # Запуск — папка без родителя в этом архиве. Шаг цепочки расписания (родитель — запись
    # расписания, а не папка) считается запуском сам по себе.
    owner = {d: ((metas[d] or {}).get("parent") or d) for d in dirs}
    owner = {d: (o if o in metas else d) for d, o in owner.items()}
    tops = [d for d in dirs if owner[d] == d]
    keep = set(tops[-RUNS_KEEP:])
    for d in dirs:
        if (metas[d] or {}).get("status") == "running":
            continue
        if owner[d] in keep or (metas[owner[d]] or {}).get("status") == "running":
            continue
        shutil.rmtree(os.path.join(base, d), ignore_errors=True)


HISTORY_ENTRIES = 60000      # записей журнала в ответ: дальше — обрезка с головы и пометка


def history(project: str, limit: int = RUNS_SHOW) -> list:
    """История запусков проекта: одна строка — один запуск, свежие сверху.

    Раньше консоль показывала две половинчатые картины: журнал (по строке на команду,
    последний прогон) и архив (по строке на папку). Один маршрут «Обновить базу» давал в
    архиве полсотни строк — по одной на шаг, а журнал помнил только последний запуск каждой
    команды. Теперь строка — то, что человек запустил: команда, маршрут или цепочка
    расписания; раскрытие показывает весь её вывод.
    """
    rows = []
    archive = run_archive(project)
    windows = _legacy_route_windows(project, archive)
    for item in archive:
        base = os.path.dirname(item["path"])
        meta = RR.read_meta(base)
        if meta.get("parent"):
            continue                 # шаг маршрута или цепочки — внутри родителя
        rid = item["id"]
        if not meta and _inside_legacy_route(rid, windows):
            continue                 # шаг маршрута прежнего вида — по времени его событий
        if meta:
            timing = _timing_of(meta)
            rows.append({"id": rid, "kind": meta.get("kind") or "command",
                         "title": meta.get("title") or rid, "scId": meta.get("scId", ""),
                         "started": meta.get("started", ""), "finished": meta.get("finished", ""),
                         "seconds": meta.get("seconds"), "status": meta.get("status", ""),
                         "rc": meta.get("rc"), "who": meta.get("who", ""),
                         "kit": meta.get("kit", ""), "trigger": meta.get("trigger", ""),
                         "write": meta.get("write"), "timing": timing})
            continue
        # Папка прежнего вида, без `meta.json`: шаги маршрута тогда не помечались родителем,
        # и отличить их нельзя — показываем как были, со временем из имени.
        legacy_route = rid.endswith("-route") or not os.path.isfile(item["path"])
        rows.append({"id": rid, "kind": "route" if legacy_route else "command",
                     "title": rid, "started": "", "legacy": True, "status": "", "rc": None})
    for run in CRON.list_runs(CRON.KEEP_RUNS):
        mine = [it for it in run.get("items", []) if it.get("project") == project]
        if not mine:
            continue
        rows.append({"id": "cron-" + run["id"], "kind": "cron", "title": run.get("name", ""),
                     "started": _local_iso_utc(run.get("started", "")),
                     "finished": _local_iso_utc(run.get("finished", "")),
                     "status": run.get("status", ""), "trigger": run.get("trigger", ""),
                     "timing": run.get("timing"), "queue_ms": run.get("queue_ms", 0),
                     "wait_ms": run.get("wait_ms", 0),
                     "items": len(mine),
                     "passed": sum(1 for it in mine if it.get("status") == "passed")})
    rows.sort(key=lambda r: r.get("started") or _started_from_id(r["id"]), reverse=True)
    return rows[:limit] if limit else rows


def _legacy_route_windows(project: str, archive: list) -> list:
    """[(начало, конец)] маршрутов прежнего вида — по их `events.jsonl` (время в UTC).

    До 1.152.0 маршрут вела страница: шаги писали свои папки без пометки родителя, а от
    маршрута оставался журнал событий. По времени событий шаги и находятся.
    """
    out = []
    for item in archive:
        if not item["id"].endswith("-route"):
            continue
        base = os.path.dirname(item["path"])
        if RR.read_meta(base):
            continue
        try:
            with open(os.path.join(base, "events.jsonl"), encoding="utf-8") as f:
                evs = [json.loads(line) for line in f if line.strip()]
        except (OSError, ValueError):
            continue
        times = [e.get(k, "")[:19] for e in evs if isinstance(e, dict) for k in ("start", "end")]
        times = [x for x in times if x]
        if times:
            out.append((min(times), max(times)))
    return out


def _inside_legacy_route(rid: str, windows: list) -> bool:
    m = re.match(r"^(\d{4})(\d{2})(\d{2})-(\d{2})(\d{2})(\d{2})Z-", rid)
    if not m or not windows:
        return False
    at = f"{m[1]}-{m[2]}-{m[3]}T{m[4]}:{m[5]}:{m[6]}"
    return any(a <= at <= b for a, b in windows)


def _meta_net_summary(meta: dict) -> dict:
    """Снимки сети старой записи: `meta.net` или вложенный `meta.net.summary`."""
    net = meta.get("net")
    if not isinstance(net, dict):
        return {}
    inner = net.get("summary")
    return inner if isinstance(inner, dict) else net


def _legacy_summary(meta: dict) -> dict:
    """Сводка старой записи: derived только при снимках сети, иначе unknown."""
    return T.legacy_timing(meta.get("seconds"), _meta_net_summary(meta) or None,
                           queue_ms=meta.get("queue_ms"))


def _timing_of(meta: dict) -> dict | None:
    """Сводка из meta или производная из старых seconds/net: файл на диске не меняется."""
    if not isinstance(meta, dict) or not meta:
        return None
    timing = meta.get("timing")
    if isinstance(timing, dict):
        return timing
    return _legacy_summary(meta)


def _local_iso_utc(value: str) -> str:
    """Время расписания (местное, без зоны) → UTC с «Z», как у остальной истории."""
    try:
        return datetime.fromisoformat(value).astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    except (TypeError, ValueError):
        return ""


def _started_from_id(rid: str) -> str:
    m = re.match(r"^(\d{4})(\d{2})(\d{2})-(\d{2})(\d{2})(\d{2})(Z?)", rid or "")
    return f"{m[1]}-{m[2]}-{m[3]}T{m[4]}:{m[5]}:{m[6]}Z" if m else ""


def _entries_of(project: str, rid: str) -> list:
    """Журнал одного прогона записями {k, s}: маршрут — как шёл, команда — её вывод."""
    base = os.path.join(runs_dir(project), rid)
    out = []
    try:
        with open(os.path.join(base, "transcript.jsonl"), encoding="utf-8", errors="replace") as f:
            for line in f:
                try:
                    e = json.loads(line)
                except ValueError:
                    continue
                if isinstance(e, dict) and "s" in e:
                    out.append({"k": str(e.get("k") or "out"), "s": str(e["s"])})
        return out
    except OSError:
        pass
    text = read_run_console(project, rid)
    return [{"k": "out", "s": l} for l in (text.get("text") or text.get("error") or "").splitlines()
            if not l.startswith((RS.MARK, RS.MARK_GATE, RS.MARK_PUBLISH, RS.MARK_TASK))]


def history_run(project: str, rid: str) -> dict:
    """Всё, что было видно в консоли, пока запуск шёл. → {entries, meta} или {error}."""
    rid = str(rid or "")
    if rid.startswith("cron-"):
        run = CRON._read_json(CRON.run_path(rid[len("cron-"):]), {}) \
            if re.match(r"^cron-[\w-]{1,64}$", rid) else {}
        if not run:
            return {"error": "прогон не найден"}
        entries = []
        for it in run.get("items", []):
            if it.get("project") != project:
                continue
            what = it.get("title") or it.get("route") or (
                (it.get("cmd", "") + " " + " ".join(it.get("args") or [])).strip())
            entries.append({"k": "head", "s": f"▸ {what} · {it.get('status', '')}"
                            + (f" · {it['note']}" if it.get("note") else "")})
            rid_it = it.get("run_id") or ""
            if rid_it and any(r["id"] == rid_it for r in run_archive(project)):
                entries += _entries_of(project, rid_it)
            else:
                entries += [{"k": "out", "s": l} for l in it.get("log") or []]
        meta = {k: run.get(k) for k in ("name", "status", "started", "finished", "trigger")}
    else:
        if not any(r["id"] == rid for r in run_archive(project)):
            return {"error": "архив прогона не найден"}
        entries = _entries_of(project, rid)
        meta = RR.read_meta(os.path.join(runs_dir(project), rid))
        if meta and not isinstance(meta.get("timing"), dict):
            derived = _timing_of(meta)
            if derived is not None:
                meta["timing"] = derived
    cut = max(0, len(entries) - HISTORY_ENTRIES)
    if cut:
        entries = [{"k": "note", "s": f"… первые {cut} строк не показаны — полный журнал в "
                                        f".aurora/runs/{rid}/console.log"}] + entries[cut:]
    return {"entries": entries, "meta": meta}


def read_run_console(project: str, run_id: str) -> dict:
    """Полный текст архивированного прогона. Раньше жил только в памяти процесса
    и пропадал на перезапуске — теперь лежит в `.aurora/runs/<id>/console.log`."""
    # Имя приходит из браузера — сверяем со списком того, что действительно лежит в
    # архиве, а не чистим строку. `basename` пропускал «..»: путь уходил на уровень выше.
    # Тот же приём, что у истории отчётов: чего нет в списке, того не выдаём.
    rid = str(run_id or "")
    if not any(r["id"] == rid for r in run_archive(project)):
        return {"error": "архив прогона не найден"}
    path = os.path.join(runs_dir(project), rid, "console.log")
    try:
        with open(path, encoding="utf-8", errors="replace") as f:
            return {"text": f.read()}
    except OSError:
        # У прогона маршрута console.log не бывает: маршрут — не единый процесс,
        # и в архиве от него остаётся только журнал шагов events.jsonl. Раньше такое
        # раскрытие давало «архив не найден», хотя прогон не был потерян.
        return render_route_events(project, rid)


def render_route_events(project: str, rid: str) -> dict:
    """Текст консоли прогона маршрута, собранный из его журнала шагов.

    Каждый шаг маршрута запускается отдельной командой и свой console.log архивирует
    отдельно; от самого маршрута остаётся только events.jsonl — строка на шаг. По этому
    журналу показываем читаемую сводку: какие шаги прошёл маршрут, сколько занял каждый
    и где rc вышел не нулём.
    """
    path = os.path.join(runs_dir(project), rid, "events.jsonl")
    try:
        with open(path, encoding="utf-8", errors="replace") as f:
            raw = f.read().splitlines()
    except OSError:
        return {"error": "архив прогона не найден"}
    rows: list = []
    failed: list = []
    secs = 0
    for line in raw:
        line = line.strip()
        if not line:
            continue
        try:
            ev = json.loads(line)
        except ValueError:
            continue        # битая строка — не повод терять остальной журнал
        if not isinstance(ev, dict):
            continue
        cmd = str(ev.get("cmd", "?"))
        args = " ".join(str(a) for a in (ev.get("args") or []))
        rc = ev.get("rc")
        try:
            dur = int(ev.get("duration_s") or 0)
        except (TypeError, ValueError):
            dur = 0
        secs += dur
        if rc not in (0, None):
            failed.append(f"{cmd}={rc}")
        span = _hms(ev.get("start")) if ev.get("start") else ""
        if ev.get("end"):
            span += (" → " if span else "") + _hms(ev.get("end"))
        rows.append(f"{len(rows) + 1:>3}. {cmd}{' ' + args if args else ''}"
                    + (f"  [{span}]" if span else "")
                    + f"  {dur} s  rc {rc}")
    if not rows:
        # Папка есть, но ни один шаг не записан: маршрут умер в самом начале — сказать
        # «архив не найден» было бы неправдой: архив был, работы в нём не было.
        return {"text": f"Прогон маршрута {rid}: события шагов не записаны."}
    mins, sec = divmod(secs, 60)
    head = (f"Прогон маршрута {rid}: журнал шагов; шагов {len(rows)}, "
            f"суммарно шагов {mins} мин {sec} с (время в UTC).\n"
            "Маршрут — не единый процесс, текст консоли не сохранялся; "
            "каждый шаг архивирует свой вывод отдельно.")
    tail = ("\nrc ≠ 0: " + ", ".join(failed)) if failed else ""
    return {"text": head + "\n\n" + "\n".join(rows) + tail}


def _hms(iso) -> str:
    """ЧЧ:ММ:СС из ISO-метки времени; что не разобралось — отдаётся как есть."""
    try:
        return datetime.fromisoformat(str(iso).replace("Z", "+00:00")).strftime("%H:%M:%S")
    except ValueError:
        return str(iso)



def route_state_path(project: str) -> str:
    """Файл последнего остановленного маршрута: панель читает его при загрузке «Консоли»,
    чтобы предложить «Продолжить маршрут» после перезапуска вкладки или процесса."""
    # Не в AuroraKnowledgeDB/meta: чекпойнт агента коммитит `AuroraKnowledgeDB` целиком
    # как «работу агента», и состояние панели попадало бы в коммит, про который сказано
    # «ровно то, что менял агент». Это след работающей панели — ему место рядом с
    # архивом прогонов, за `.gitignore`.
    return os.path.join(project, engine_dir(project), "state", "last_route.json")


def read_route_state(project: str):
    """Последний остановленный маршрут (stall/отказ/ручная остановка): {scId, runId, title,
    write, reason, at}. Файла нет или он битый — None: продолжать нечего, и панель не должна
    падать на порванном файле."""
    path = route_state_path(project)
    try:
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else None
    except (OSError, ValueError):
        return None


def write_route_state(project: str, state) -> dict:
    """Запомнить остановленный маршрут. Папку meta создаём — в свежем проекте её может не быть
    заранее, а файл рядом с решениями появляется вместе с первым остановленным маршрутом."""
    try:
        os.makedirs(os.path.dirname(route_state_path(project)), exist_ok=True)
        with open(route_state_path(project), "w", encoding="utf-8") as f:
            f.write(json.dumps(state, ensure_ascii=False, indent=2) + "\n")
        return {"ok": True}
    except OSError as ex:
        return {"ok": False, "error": str(ex)}


def project_activity(project: str) -> dict:
    """Что с проектом прямо сейчас — отметка на карточке Мостика.

    Работа видна только в «Консоли» выбранного проекта, и по Мостику не понять, где
    обновление идёт, а где встало. Следа три, и все дешёвые: Мостик спрашивает их
    каждые несколько секунд.
      running — задания этой панели, которые ещё не кончились;
      agent   — замок пишущего прогона агента в проекте. Живой pid — прогон идёт, даже
                запущенный мимо панели (терминал, второе окно); мёртвый — прогон
                оборвался, не сняв замок;
      route   — последний остановленный маршрут: его шаги не пойдут, пока человек не
                нажмёт «Продолжить».
    Команду, которая замка не берёт (синк, линтер) и запущена из терминала, отсюда не
    видно: следа в проекте она не оставляет.
    """
    from agent_runner import LOCK as AGENT_LOCK, pid_alive
    from aurora_common import lock_read
    with JOBS_LOCK:
        running = sorted(({"id": j["id"], "cmd": j["cmd"], "args": j["args"],
                           "started": j["started"], "state": j.get("state", "running"),
                           "queue_reason": j.get("queue_reason", ""),
                           "resources": j.get("resources") or []}
                          for j in JOBS.values()
                          if not j["done"] and j["project"] == project),
                         key=lambda j: j["started"])
    agent = None
    lock = os.path.join(project, AGENT_LOCK)
    try:
        # Формат замка знает только `lock_read`: и JSON, и голое число прежнего замка.
        held = lock_read(lock)
        if held:
            pid = int(held.get("pid") or 0)
            agent = {"task": str(held.get("task") or ""), "pid": pid,
                     "since": str(held.get("since") or ""), "at": os.path.getmtime(lock),
                     "alive": pid > 0 and pid_alive(pid)}
    except (OSError, ValueError, TypeError, AttributeError):
        pass
    # Идущий маршрут пишет «сделанное» после каждого шага — на случай перезапуска панели.
    # Пока он жив, эта запись — не «остановлен», а ход работы: Мостик показывает задание.
    live = routes_live(project)
    known = {r["id"] for r in live}
    for row in RR.route_live(project):
        if row.get("run") in known:
            continue
        live.append({"id": row.get("run", ""), "scId": row.get("route", ""),
                     "title": row.get("title", ""), "foreign": True,
                     "pid": row.get("pid"), "since": row.get("since", ""),
                     "resources": row.get("resources") or []})
    if not live:
        # Старый маршрут из терминала держит только route.lock, реестра ещё нет.
        held = RR.route_holder(project)
        if held:
            live = [{"id": held.get("run", ""), "scId": held.get("route", ""), "title": held.get("title", ""),
                     "foreign": True, "pid": held.get("pid"), "since": held.get("since", "")}]
    st = None if live else read_route_state(project)
    route = ({k: st.get(k) for k in ("title", "step", "reason", "at", "attempts", "nextRetryAt")}
             if st else None)
    return {"running": running, "agent": agent, "route": route, "live_routes": live}


def clear_route_state(project: str) -> dict:
    """Маршрут прошёл целиком — «продолжить» больше нечего. Отсутствия файла не ошибка:
    свежий проект ещё ни разу не останавливал маршрут."""
    try:
        os.remove(route_state_path(project))
    except OSError:
        pass
    return {"ok": True}



def sources(project: str) -> dict:
    """Что за модули источников установлены и что подключено — спрашиваем реестр проекта."""
    rc, out = run_capture(project, "sources_registry.py", ["--json"])
    try:
        # stdout идёт первым, заметки реестра (stderr) — после него: берём первый JSON-объект и
        # не режем по последней «}», которая может оказаться в тексте заметки
        return json.JSONDecoder().raw_decode(out[out.index("{"):])[0]
    except Exception:
        return {"installed": [], "instances": [], "error": out.strip()[:300]}


# Пакеты Python, без которых не работают команды: имя для pip, модуль для проверки.
ENV_PY = (("beautifulsoup4", ("bs4",), "sync:confluence — разбор storage-разметки"),
          ("markdownify", ("markdownify",), "sync:confluence — HTML → markdown"),
          ("lxml", ("lxml",), "sync:confluence — быстрый парсер"),
          ("markitdown", ("markitdown",), "kb:ingest-office — docx/pptx → markdown"),
          ("openpyxl", ("openpyxl",), "kb:ingest-office — xlsx"),
          ("pypdf", ("pypdf", "fitz"), "kb:ingest-office — pdf"),
          ("numpy", ("numpy",), "kb:map --insights — поиск похожих карточек; без него в разы медленнее"))
# Пакеты, чья закреплённая версия ставится вместе с этим: иначе pip возьмёт зависимость самой свежей.
ENV_COMPANIONS = {"markdownify": ("beautifulsoup4",), "markitdown": ("beautifulsoup4", "markdownify")}
# Программы: как поставить на каждой системе. На Windows — winget: он есть в Windows 11.
ENV_BIN = {"git": {"darwin": "brew install git", "nt": "winget install --id Git.Git -e",
                   "linux": "sudo apt install git"},
           "pandoc": {"darwin": "brew install pandoc",
                      "nt": "winget install --id JohnMacFarlane.Pandoc -e",
                      "linux": "sudo apt install pandoc"}}
# Windows без прав администратора: у обоих пакетов в манифесте winget-pkgs есть установщик `Scope: user`
# (git — Inno Setup в %LOCALAPPDATA%\Programs\Git, pandoc — MSI с ALLUSERS=2). Установщик git помечен
# `elevatesSelf`: если он всё же спросит пароль администратора, ставить от чужой учётной записи не надо.
ENV_BIN_USER = {"git": "winget install --id Git.Git -e --scope user",
                "pandoc": "winget install --id JohnMacFarlane.Pandoc -e --scope user"}


def platform_key() -> str:
    return "nt" if os.name == "nt" else "darwin" if sys.platform == "darwin" else "linux"


def needs_user_site(target: str = "") -> bool:
    """site-packages выбранного Python закрыт на запись (Python поставлен для всех, а вы без прав
    администратора) — пакеты ставятся в папку пользователя (`--user`). В venv `--user` не бывает,
    поэтому проверяется runtime Python, а не процесс панели."""
    target = target or python_executable()
    if target == sys.executable:
        # Тот же интерпретатор: смотрим его собственные пути, не поднимая runtime.
        import sysconfig
        if sys.prefix != sys.base_prefix:
            return False
        path = sysconfig.get_paths().get("purelib") or ""
        return bool(path) and not os.access(path, os.W_OK)
    import aurora_runtime as RT
    got = RT.current()
    if got.get("configured") and got.get("ok"):
        runtime = got.get("runtime") or {}
        base = got.get("base") or {}
        if runtime.get("isolated") or base.get("venv"):
            return False
        if "writable" in base:
            return not base.get("writable")
    # `bin/python` в venv — симлинк на базовый Python, поэтому `realpath` не отличает venv
    # от глобальной установки. Спрашиваем сам интерпретатор: он знает свой `sys.prefix`.
    checked = RT.validate_python(target)
    if checked.get("valid"):
        return not checked.get("venv") and not checked.get("writable")
    import sysconfig
    if sys.prefix != sys.base_prefix:
        return False
    target = sysconfig.get_paths().get("purelib") or ""
    return bool(target) and not os.access(target, os.W_OK)


def pip_command(pkg: str, user=None) -> str:
    """Установка в ТОТ Python, которым работает движок: `pip3` в терминале на Windows часто
    принадлежит другому Python, и пакет «ставится», а панель его не видит. Папка пакетов этого
    Python закрыта на запись — с `--user`: права администратора не нужны."""
    exe_path = python_executable()
    exe = f'"{exe_path}"' if " " in exe_path else exe_path
    user = needs_user_site(exe_path) if user is None else user
    # закреплённая китом версия (requirements.txt) — в самой команде: так её увидит и тот, кто ставит руками
    return f"{exe} -m pip install {'--user ' if user else ''}{_extras().pinned_spec(pkg) or pkg}"


def refresh_import_paths() -> None:
    """Пакет, поставленный после запуска панели, должен находиться без перезапуска: pip
    без прав кладёт его в папку пользователя, а её нет в путях, если при старте её не было."""
    import site
    try:
        user = site.getusersitepackages()
        if user and os.path.isdir(user) and user not in sys.path:
            site.addsitedir(user)
    except Exception:  # noqa: BLE001
        pass
    importlib.invalidate_caches()

def project_home_override(project: str) -> str:
    """Какой `AURORA_HOME` получит дочерний прогон этого проекта.

    Панель читает свой home, а агент — окружение после `child_env(project)`: файл
    `.env.aurora.local` проекта может увести его в другой home. Тогда «Установка»
    показывает зелёный Pydantic AI, а прогон ищет venv в другом месте.
    """
    if not project:
        return ""
    try:
        return str(child_env(project).get("AURORA_HOME") or "")
    except Exception:  # noqa: BLE001 — диагностика не должна ронять страницу установки
        return ""


def drop_project_home(project: str) -> dict:
    """Убрать `AURORA_HOME` из `.env.aurora.local` проекта, сохранив остальные строки.

    Это действие для предупреждения в «Установке»: человек видит расхождение home и
    может вернуть проект к home панели одной кнопкой, не открывая скрытый файл вручную.
    """
    path = os.path.join(project, ".env.aurora.local")
    if os.path.islink(path) or not os.path.isfile(path):
        return {"ok": False, "error": "файла .env.aurora.local проекта нет"}
    text = read_text(path)
    lines = text.splitlines(keepends=True)
    kept = [line for line in lines if not line.lstrip().startswith("AURORA_HOME=")]
    if len(kept) == len(lines):
        return {"ok": True, "changed": False, "project_home": project_home_override(project)}
    backup = f"{path}.bak-{utc_slug()}"
    shutil.copy2(path, backup)
    write_text_atomic(path, "".join(kept))
    return {"ok": True, "changed": True, "backup": os.path.basename(backup),
            "project_home": project_home_override(project)}


def runtime_state(include_candidates: bool = False, force: bool = False,
                  project: str = "") -> dict:
    """Единый Python подсистемы: что выбрано, годится ли оно и чем именно.

    Читается из `~/.aurora/config.json` и перепроверяется запуском. Ошибку модуля не
    превращаем в исключение: панель обязана показать состояние, даже если runtime
    разложен старой версией кита.
    """
    home = ""
    try:
        import aurora_runtime as RT
        home = str(RT.HOME)
        got = RT.status(include_candidates=include_candidates, force=force)
    except Exception as e:  # noqa: BLE001 — панель не должна падать из-за диагностики
        got = {"configured": False, "ok": False,
               "reason": f"runtime недоступен: {type(e).__name__}: {e}",
               "effective_python": "", "runtime": {}, "base": {}, "pydantic": {}}
    project_home = project_home_override(project)
    got["home"] = home
    got["project_home"] = project_home
    got["home_mismatch"] = bool(
        project_home and home
        and os.path.abspath(project_home) != os.path.abspath(home))
    return got


def runtime_action(payload: dict) -> dict:
    """Действие с единой конфигурацией Python из панели.

    `bootstrap` — первый запуск целиком (найти, проверить, создать venv, поставить и
    проверить Pydantic AI); `configure` — явный выбор человека; `install_pydantic` —
    поставить заново в effective_python; `check` — перепроверить без записи.
    """
    try:
        import aurora_runtime as RT
    except Exception as e:  # noqa: BLE001 — панель объяснит, а не упадёт
        return {"ok": False, "error": f"runtime недоступен: {type(e).__name__}: {e}"}
    action = str(payload.get("action") or "status")
    try:
        if action == "bootstrap":
            return RT.bootstrap(check_pydantic=True, install=True)
        if action == "configure":
            return RT.configure(str(payload.get("source") or ""), str(payload.get("base") or ""),
                                isolated=payload.get("isolated"),
                                path=str(payload.get("venv") or "") or None,
                                check_pydantic=True)
        if action == "install_pydantic":
            return RT.install_pydantic(python=str(payload.get("python") or ""))
        if action == "check":
            rt = RT.status(include_candidates=True, force=True)
            info = RT.pydantic_info(str(payload.get("python") or rt.get("effective_python") or ""))
            return {"ok": bool(info.get("ok")), "pydantic": info, "runtime": rt}
    except Exception as e:  # noqa: BLE001 — отказ установки показывается человеку
        return {"ok": False, "error": f"{type(e).__name__}: {e}"}
    return RT.status(include_candidates=True)


def environment(fresh: bool = False) -> dict:
    """Что установлено на машине и какие команды от этого зависят.

    Наличие модуля проверяем поиском, а не импортом: `import markitdown` тянет за собой
    половину экосистемы и занимал секунды на каждом открытии панели — а панели нужно
    знать только «есть или нет». Результат держим, пока не попросят проверить заново
    (`fresh`): кнопка «Проверить снова» и установка пакета из панели.

    Пакеты проверяются в Python подсистемы — его путь страница показывает, и команда
    установки ставит именно в него: путь берётся из runtime (`effective_python`), а не
    из PATH. Программы ищутся и вне PATH (`find_bin`): на Windows winget дописывает PATH
    только новым окнам.
    """
    if "env" in CACHE and not fresh:
        return CACHE["env"]
    from aurora_common import find_bin, python_executable, python_status, python_install_hint
    refresh_import_paths()
    python_path = python_executable()
    rt = runtime_state(force=fresh)

    def has_module(names):
        for name in names:
            try:
                if importlib.util.find_spec(name) is not None:
                    return True
            except Exception:  # noqa: BLE001
                continue
        return False

    plat = platform_key()
    # Python — первый элемент среды: на 3.10 (поддержка заканчивается) строка предупреждает, на
    # слишком старом панель сама не запустилась бы (защита версии в aurora_common).
    py_level, _py_text = python_status()
    items = [
        {"name": "Python", "ok": py_level == "ok", "kind": "python", "level": py_level,
         "enables": "всё: движок работает на Python 3.11 и новее",
         "install": "" if py_level == "ok" else python_install_hint()},
        {"name": "git", "ok": bool(find_bin("git")), "kind": "bin",
         "enables": "всё: движок работает поверх git", "install": ENV_BIN["git"][plat],
         "install_user": ENV_BIN_USER["git"] if plat == "nt" else ""},
        {"name": "pandoc", "ok": bool(find_bin("pandoc")), "kind": "bin",
         "enables": "ship:export — markdown → docx/pdf", "install": ENV_BIN["pandoc"][plat],
         "install_user": ENV_BIN_USER["pandoc"] if plat == "nt" else ""},
    ]
    user = needs_user_site()
    for pkg, mods, what in ENV_PY:
        items.append({"name": pkg, "ok": has_module(mods), "kind": "py", "pip": pkg, "user": user,
                      "enables": what, "install": pip_command(pkg, user)})
    # Строки «Atlassian MCP в Cursor» больше нет (1.162.0): это настройка одного редактора,
    # а не движка. Вместо неё — «Aurora MCP в харнессах»: какие ассистенты есть на машине и
    # подключён ли к ним сервер Авроры (`harness_mcp.py`).
    out = {"python": sys.version.split()[0], "python_path": python_path,
           "python_process": sys.executable, "platform": plat, "items": items,
           "runtime": rt}
    CACHE["env"] = out
    return out


def env_install(name: str) -> dict:
    """Поставить пакет Python из списка страницы — в Python подсистемы. → {ok, code, output}.
    Ставится только известное: имя приходит со страницы и в командную строку не уходит."""
    pkg, modules = next(((p, m) for p, m, _w in ENV_PY if p == name), ("", ()))
    if not pkg or not modules:
        return {"ok": False, "code": "unknown", "output": ""}
    # Версия — закреплённая китом либо самый новый выпуск старше паузы (BL-SEC-21).
    spec, note = _extras().safe_spec(pkg)
    # markdownify тянет beautifulsoup4: без своей закреплённой версии pip взял бы самую свежую
    specs = [spec] + [s for s in (_extras().pinned_spec(d) for d in ENV_COMPANIONS.get(pkg, ())) if s]
    import aurora_runtime as RT
    res = RT.install_package(pkg, specs=specs, timeout=900)
    ok = bool(res.get("ok") and res.get("seen"))
    tail = ((note + "\n") if note else "") + str(res.get("output") or res.get("error") or "")[-1500:]
    environment(fresh=True)      # сбросить кэш: следующая отрисовка покажет новое состояние
    CACHE.pop("access", None)
    code = "" if ok else ("not_seen" if res.get("ok") else "pip_failed")
    if ok:                       # кто что поставил — в общую папку машины (`access_check`)
        ver = str(res.get("version") or "")
        said = _extras().record_install(pkg, ver, str(res.get("purelib") or res.get("python") or ""))
        tail += ("\n" + said) if said else ""
    return {"ok": ok, "code": code, "output": tail,
            "python": res.get("python", ""), "method": res.get("method", ""),
            "version": res.get("version", ""), "needs_reload": bool(res.get("needs_reload"))}


def _python_module(python: str, modules, distribution: str = "") -> dict:
    """Есть ли модуль и какая версия — в конкретном интерпретаторе, запуском, а не в процессе панели."""
    probe = ("import importlib.util, json, sys\n"
             "mods = json.loads(sys.argv[1])\n"
             "found = [m for m in mods if importlib.util.find_spec(m)]\n"
             "ver = ''\n"
             "if found:\n"
             " try:\n"
             "  from importlib import metadata\n"
             "  ver = metadata.version(sys.argv[2] or found[0])\n"
             " except Exception:\n"
             "  pass\n"
             "print(json.dumps({'ok': bool(found), 'version': ver,\n"
             "                  'module': found[0] if found else ''}))\n")
    try:
        p = subprocess.run([python, "-I", "-c", probe, json.dumps(list(modules)), distribution],
                           capture_output=True, text=True,
                           encoding="utf-8", errors="replace", timeout=60)
    except (OSError, subprocess.SubprocessError):
        return {"ok": False, "version": ""}
    try:
        return json.loads((p.stdout or "").strip().splitlines()[-1])
    except (IndexError, ValueError):
        return {"ok": False, "version": ""}


# ----------------------------------------------------------------- встроенный агент

def agent_state(project: str = "") -> dict:
    """Конфигурация агента глазами панели — одна на кит; `project` больше ничего не меняет.

    Читают её «Спросить» (выбор провайдера) и «Здоровье». Ключи — только «заполнен ли».
    """
    import agent_core as AG
    cfg = agent_cfg()
    pool = AG.pool(cfg) if cfg["backends"] else []
    return {
        "source": "models",
        "adapter": cfg["adapter"], "thinking": cfg["thinking"],
        "thinking_roles": cfg.get("thinking_roles") or {},
        "max_steps": cfg["max_steps"], "budget_min": cfg["budget_min"],
        "request_timeout": cfg["request_timeout"], "parallel": cfg.get("parallel", 1),
        "slots": len(pool),
        "slot_split": [[n, pool.count(n)] for n in sorted(set(pool))],
        "mcp": sorted((AG.mcp_config(project, kit=KIT, with_aurora=bool(project)).get("mcpServers") or {})),
        "backends": [{"n": b["n"], "name": b.get("name", ""), "url": b["url"],
                      "key_set": bool(b["key"]), "model": b["model"], "models": b["models"],
                      "context": b.get("context", 0), "width": b.get("width", 0),
                      "parallel": b.get("parallel", True), "chat": b.get("chat", True),
                      "embed_model": b.get("embed_model", ""),
                      "ocr_model": b.get("ocr_model", "")}
                     for b in cfg["backends"]],
        "embed": {"model": cfg["embed"]["model"],
                  "ring": [{"n": r["n"], "why": r["why"]} for r in AG.embed_ring(cfg)]},
        "ocr": {"model": (cfg.get("ocr") or {}).get("model", ""),
                "ring": [{"n": r["n"], "why": r["why"]} for r in AG.ocr_ring(cfg)]},
        "venv": dict(zip(("ok", "version"), AG.venv_status()),
                      path=AG.venv_display_path()),
        # Выбор «роль или модель» в «Спросить» и у бота: роли — цепочкой с запасными,
        # модель — ровно она. Имя роли движка, которое не меняли, — пустое: панель пишет
        # его на языке интерфейса.
        "roles": llm_roles_for_ui(),
        "choices": AG.model_choices(cfg),
    }


def llm_roles_for_ui() -> list:
    """Роли LLM для выбора в панели: [{id, name, models}] — то же, что у ботов."""
    try:
        return BOTS.llm_roles()
    except Exception:  # noqa: BLE001 — без настройки моделей ролей просто нет
        return []


def pydantic_state(project: str = "") -> dict:
    """Настройки Pydantic AI — то же, что печатает `agent:pydantic`: по провайдерам и ролям,
    что уйдёт в запрос. Настройка одна на кит; ключей в ответе нет."""
    import agent_core as AG
    return AG.pydantic_settings(agent_cfg())


# Категории линтера, по которым человек принимает решения о карточках. Всё остальное
# чинится командой и в очередь на глаза не просится.



def card_text(project: str, rel: str) -> dict:
    """Текст карточки для просмотра. Путь принимается только внутрь базы знаний."""
    rel = rel.replace("\\", "/").lstrip("/")
    if not rel.startswith("AuroraKnowledgeDB/") or ".." in rel:
        return {"error": "путь вне базы знаний"}
    path = os.path.join(project, rel)
    if not os.path.isfile(path):
        return {"error": "карточки нет на диске"}
    text = read_text(path, limit=200_000)
    # Что изменилось с момента приёмки: по хэшу этого не показать, а git помнит.
    diff = subprocess.run(["git", "-C", project, "diff", "-U2", "--", rel],
                          capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=60).stdout
    if not diff.strip():
        diff = subprocess.run(["git", "-C", project, "diff", "-U2", "HEAD~1", "--", rel],
                              capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=60).stdout
    return {"path": rel, "text": text[:120_000], "diff": diff[:20_000]}


def ask_threads(project: str) -> dict:
    """Разговоры с базой: список и, по запросу, один разговор целиком.

    История вопросов лежит в базе проекта (`meta/ask/`) и уходит в git вместе с ней.
    Это не удобство панели: вопрос, который аналитик задал базе, — такой же результат
    работы, как карточка. Второй человек видит, что уже спрашивали, а разговор,
    показавший пробел, становится основанием завести знание.
    """
    sys.path.insert(0, os.path.join(KIT, "scripts"))
    import agent_runner as AR
    import importlib
    importlib.reload(AR)
    return {"threads": AR.threads(project)}


def ask_thread(project: str, tid: str) -> dict:
    """Один разговор: пары вопрос-ответ по порядку."""
    sys.path.insert(0, os.path.join(KIT, "scripts"))
    import agent_runner as AR
    import importlib
    importlib.reload(AR)
    path = AR.thread_path(project, tid)
    turns = AR.read_thread(path)
    if not turns:
        return {"error": "разговора нет"}
    return {"id": path.stem, "turns": turns,
            "path": os.path.relpath(str(path), project).replace("\\", "/")}


def ask_pipeline_state(project: str, question_id: str) -> dict:
    """План, манифест, шаги и события одного вопроса пайплайна."""
    sys.path.insert(0, os.path.join(KIT, "scripts"))
    import ask_state as AS
    import importlib
    importlib.reload(AS)
    if not question_id or "/" in question_id or question_id.startswith("."):
        return {"error": "недопустимый id вопроса"}
    return AS.read_state(project, question_id)


def ask_pipeline_control(project: str, payload: dict) -> dict:
    """Пауза/продолжить/отмена — файл рядом с вопросом, без убийства процесса."""
    sys.path.insert(0, os.path.join(KIT, "scripts"))
    import ask_state as AS
    import importlib
    importlib.reload(AS)
    question_id = str(payload.get("id") or "").strip()
    action = str(payload.get("action") or "").strip().lower()
    if not question_id or "/" in question_id or question_id.startswith("."):
        return {"error": "недопустимый id вопроса"}
    if action not in ("pause", "resume", "cancel"):
        return {"error": "действие: pause, resume или cancel"}
    state = AS.AskState(project, question_id)
    if not state.dir.is_dir():
        return {"error": "вопроса нет"}
    if action == "pause":
        return {"ok": True, "control": state.set_control(pause=True)}
    if action == "resume":
        return {"ok": True, "control": state.set_control(pause=False)}
    return {"ok": True, "control": state.set_control(cancel=True)}


def raptor_state(project: str) -> dict:
    """Сводка обзора базы для раздела «Спросить»: метрики, дерево, файл вопросов.

    Панель не пересчитывает замер при каждом открытии: это чтение готового
    `meta/raptor_metrics.json`. Пересчёт запускается кнопкой и идёт обычным
    заданием `kb:raptor --metrics`.
    """
    meta = os.path.join(project, "AuroraKnowledgeDB", "meta")

    def read_json(name: str):
        try:
            return json.loads(read_text(os.path.join(meta, name), limit=2_000_000))
        except (OSError, ValueError):
            return None

    metrics = read_json("raptor_metrics.json")
    if isinstance(metrics, dict):
        metrics = {k: metrics.get(k) for k in
                   ("generated_at", "questions", "vectors", "top1", "classifier",
                    "gate", "source") if k in metrics}
    tree = read_json("raptor.json")
    questions = ""
    for rel in (os.path.join("AuroraKnowledgeDB", "meta", "raptor_questions.json"),
                os.path.join("Development", "quality-checks", "raptor_global_50.json"),
                os.path.join("Development", "quality-checks", "raptor_questions.json")):
        if os.path.isfile(os.path.join(project, rel)):
            questions = rel.replace("\\", "/")
            break
    return {
        "metrics": metrics,
        "tree": ({"nodes": len(tree.get("nodes") or []),
                  "cards": len(tree.get("cards") or {})}
                 if isinstance(tree, dict) else None),
        "questions": questions,
    }


def make_runs_state(project: str) -> dict:
    """Список запусков артефактов для консоли «Продуктивности»."""
    sys.path.insert(0, os.path.join(KIT, "scripts"))
    import make_state as MS
    import importlib
    importlib.reload(MS)
    return {"runs": MS.list_runs(project)}


def make_pipeline_state(project: str, sid: str) -> dict:
    """План, манифест, попытки и отчёт одного артефакта."""
    sys.path.insert(0, os.path.join(KIT, "scripts"))
    import make_state as MS
    import importlib
    importlib.reload(MS)
    return MS.read_run(project, sid)


def make_pipeline_control(project: str, payload: dict) -> dict:
    """Пауза, отмена или продолжение артефакта без убийства процесса."""
    sys.path.insert(0, os.path.join(KIT, "scripts"))
    import make_state as MS
    import importlib
    importlib.reload(MS)
    sid = str(payload.get("sid") or payload.get("id") or "").strip()
    action = str(payload.get("action") or "").strip().lower()
    if not sid or "/" in sid or sid.startswith("."):
        return {"error": "недопустимый id сессии"}
    if action not in ("pause", "resume", "cancel", "continue"):
        return {"error": "действие: pause, resume, cancel или continue"}
    run = MS.MakeRun(project, sid)
    if not run.state_path.is_file():
        return {"error": "запуска нет"}
    if action == "pause":
        return {"ok": True, "control": run.set_control(pause=True)}
    if action == "resume":
        return {"ok": True, "control": run.set_control(pause=False)}
    if action == "cancel":
        return {"ok": True, "control": run.set_control(cancel=True)}
    return {"ok": True, "control": run.set_control(pause=False, cancel=False,
                                                   continue_run=True)}


WORD_DIR = "Scripts/Generated"
WORD_PLAN_SUFFIX = ".docx.json"
WORD_PLAN_META_SUFFIX = ".docx.script.json"
WORD_PLAN_META_VERSION = 1
WORD_KIND_RE = re.compile(r"^[a-z][a-z0-9._-]{0,63}$")


class WordRefused(Exception):
    """Отказ Word-действия: странице нужен код причины, а не traceback."""

    def __init__(self, code: str, message: str, detail: str = ""):
        super().__init__(message)
        self.code = code
        self.message = message
        self.detail = str(detail or "")[:500]


def _word_modules():
    """Модули W1/W5 подключаются по требованию: без Word-полей форма их не грузит."""
    if os.path.join(KIT, "scripts") not in sys.path:
        sys.path.insert(0, os.path.join(KIT, "scripts"))
    import docx_plan as DP
    import docx_reference as DR
    return DR, DP


def _word_kind(kind: str) -> str:
    kind = str(kind or "").strip()
    if not WORD_KIND_RE.fullmatch(kind):
        raise WordRefused("kind", "вид не найден")
    return kind


def _word_path(project: str, rel, what: str, suffixes=(), must_exist: bool = False) -> str:
    """Путь поля Word внутри проекта. Возвращает пусто для пустого поля; иначе полный путь.

    `real_rel` — граница, а не косметика: `..`, абсолютный путь и симлинк наружу отсекаются
    до чтения. Расширение проверяется по реальному пути, чтобы `X.DOCX` и ссылка не обходили правило.
    """
    text = str(rel or "").strip().strip('"')
    if not text:
        return ""
    if os.path.isabs(text):
        raise WordRefused("absolute-path", f"{what}: абсолютный путь запрещён")
    full = os.path.realpath(os.path.join(project, text))
    inside = real_rel(project, full)
    if not inside:
        raise WordRefused("outside", f"{what}: путь вне проекта")
    if suffixes and not inside.casefold().endswith(tuple(suffixes)):
        raise WordRefused("extension", f"{what}: ожидается {' или '.join(suffixes)}")
    if must_exist and not os.path.isfile(full):
        raise WordRefused("missing", f"{what}: файла нет на диске")
    return full


def _word_meta(path: str) -> dict:
    try:
        with open(path, encoding="utf-8") as fh:
            data = json.load(fh)
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def _word_reference_state(project: str, kind: str, rec: dict) -> dict:
    """Состояние эталона W1: missing|ready|stale и код причины, без русского текста в ответе."""
    kind = _word_kind(kind)
    DR, _DP = _word_modules()
    out_dir = os.path.join(project, WORD_DIR)
    docx_path = os.path.join(out_dir, kind + ".docx")
    meta_path = os.path.join(out_dir, kind + ".meta.json")
    example = template = ""
    code = ""
    try:
        example = _word_path(project, rec.get("docx_example"), "docx_example", (".docx",))
        template = _word_path(project, rec.get("docx_template"), "docx_template", (".docx", ".dotx"))
        for field, value in (("docx_example", example), ("docx_template", template)):
            if value and not os.path.isfile(value):
                code = "example-missing" if field == "docx_example" else "template-missing"
        if code:
            got = {"status": "stale", "reason": ""}
        else:
            got = DR.status(out_dir, kind, example or None, template or None)
    except (WordRefused, OSError, ValueError) as exc:
        got = {"status": "stale", "reason": str(exc)}
        code = getattr(exc, "code", "invalid")
    reason = str(got.get("reason") or "")
    if not code:
        if got.get("status") == "missing":
            code = "missing"
        elif "пример изменился" in reason:
            code = "example-changed"
        elif "шаблон изменился" in reason:
            code = "template-changed"
        elif "файл эталона изменён" in reason:
            code = "reference-changed"
        elif "метаданные не читаются" in reason:
            code = "meta-invalid"
        elif "проверки:" in reason:
            code = "invalid"
        elif reason:
            code = "stale"
    meta = _word_meta(meta_path)
    return {
        "state": got.get("status") if got.get("status") in ("missing", "ready", "stale") else "stale",
        "why_codes": [] if got.get("status") == "ready" else ([code] if code else []),
        "path": real_rel(project, docx_path),
        "meta_path": real_rel(project, meta_path),
        "example": real_rel(project, example) if example else "",
        "template": real_rel(project, template) if template else "",
        "generated_at": str(meta.get("generated_at") or ""),
    }


def _word_checks(project: str, kind: str, rec: dict):
    """Проверенный `docx_checks` и его путь; пусто — проверок нет (не ошибка формы)."""
    _DR, DP = _word_modules()
    rel = str(rec.get("docx_checks") or "").strip().strip('"')
    if not rel:
        return {}, "", ""
    try:
        path = _word_path(project, rel, "docx_checks", (".json",), must_exist=True)
        return DP.load_checks(path, kind=kind), real_rel(project, path), ""
    except (WordRefused, OSError, ValueError) as exc:
        return {}, real_rel(project, os.path.join(project, rel)) if not os.path.isabs(rel) else "", \
            getattr(exc, "code", "invalid")


def _word_script_paths(project: str, kind: str) -> tuple:
    return (os.path.join(project, WORD_DIR, kind + WORD_PLAN_SUFFIX),
            os.path.join(project, WORD_DIR, kind + WORD_PLAN_META_SUFFIX))


def _word_script_state(project: str, kind: str, rec: dict) -> dict:
    """Состояние скрипта-плана W5: missing|ready|stale.

    «Скрипт» здесь — декларативный план `Scripts/Generated/<вид>.docx.json` из W5, не
    исполняемый Python. Поэтому статус не ищет `.py` и ничего не запускает.
    """
    kind = _word_kind(kind)
    _DR, DP = _word_modules()
    plan_path, meta_path = _word_script_paths(project, kind)
    out = {"state": "missing", "why_codes": ["missing"], "path": real_rel(project, plan_path),
           "meta_path": real_rel(project, meta_path), "source": "", "generated_at": ""}
    if not os.path.isfile(plan_path):
        return out
    meta = _word_meta(meta_path)
    if not meta:
        return {**out, "state": "stale", "why_codes": ["meta-missing"]}
    out = {**out, "source": str(meta.get("source") or ""),
           "generated_at": str(meta.get("generated_at") or "")}
    checks, checks_rel, checks_code = _word_checks(project, kind, rec)
    if checks_code:
        return {**out, "state": "stale", "why_codes": ["checks-missing" if checks_code == "missing" else "checks-invalid"]}
    toc = (checks.get("toc") or {})
    try:
        DP.load_plan(plan_path, kind=kind,
                     toc_enabled=bool(toc.get("enabled", True)),
                     toc_depth=(toc.get("depth") if toc.get("enabled", True) else None))
    except Exception as exc:  # noqa: BLE001 — PlanError и чтение файла одинаково значат «план негоден»
        return {**out, "state": "stale", "why_codes": ["plan-invalid"], "detail": str(exc)[:300]}
    try:
        with open(plan_path, "rb") as fh:
            plan_sha = hashlib.sha256(fh.read()).hexdigest()
    except OSError:
        return {**out, "state": "stale", "why_codes": ["plan-missing"]}
    if str(meta.get("plan_sha256") or "") != plan_sha:
        return {**out, "state": "stale", "why_codes": ["plan-changed"],
                "source": str(meta.get("source") or "")}
    source_rel = str(meta.get("source") or "")
    source_path = ""
    if source_rel:
        try:
            source_path = _word_path(project, source_rel, "source", (".md",), must_exist=True)
        except WordRefused:
            return {**out, "state": "stale", "why_codes": ["source-missing"], "source": source_rel}
        with open(source_path, "rb") as fh:
            source_sha = hashlib.sha256(fh.read()).hexdigest()
        if source_sha != str(meta.get("source_sha256") or ""):
            return {**out, "state": "stale", "why_codes": ["source-changed"], "source": source_rel}
    if checks_rel:
        try:
            checks_path = _word_path(project, checks_rel, "docx_checks", (".json",), must_exist=True)
        except WordRefused:
            return {**out, "state": "stale", "why_codes": ["checks-missing"], "source": source_rel}
        with open(checks_path, "rb") as fh:
            checks_sha = hashlib.sha256(fh.read()).hexdigest()
        if checks_sha != str(meta.get("checks_sha256") or ""):
            return {**out, "state": "stale", "why_codes": ["checks-changed"], "source": source_rel}
    return {**out, "state": "ready", "why_codes": [], "source": source_rel,
            "generated_at": str(meta.get("generated_at") or "")}


def _word_source(project: str, kind: str, rec: dict) -> str:
    """Последний markdown вида — вход для сборки декларативного плана."""
    kind = _word_kind(kind)
    out = str(rec.get("out") or "").strip().strip("/")
    if not out:
        raise WordRefused("no-source", "у вида нет папки результата")
    folder = _word_path(project, out, "out")
    if not os.path.isdir(folder):
        raise WordRefused("no-source", "папка результата вида не найдена")
    kinds = AG_KINDS.read_kinds(project) or {}
    other = {os.path.normcase(os.path.realpath(os.path.join(project, str((r or {}).get("out") or ""))))
             for k, r in kinds.items()
             if k != kind and str((r or {}).get("out") or "").strip()}
    found = []
    for root, dirs, names in os.walk(folder):
        dirs[:] = sorted(d for d in dirs
                         if not d.startswith(".")
                         and not os.path.islink(os.path.join(root, d))
                         and os.path.normcase(os.path.realpath(os.path.join(root, d))) not in other)
        for name in sorted(names):
            if name.casefold().endswith(".md") and not is_folder_guide(name):
                path = os.path.join(root, name)
                # Ссылка наружу — не источник: real_rel считает границу по реальному пути.
                if real_rel(project, path) and os.path.isfile(path):
                    found.append((os.path.getmtime(path), path))
    if not found:
        raise WordRefused("no-source", "в папке вида нет markdown-документа")
    return max(found, key=lambda row: row[0])[1]


def _word_sections(text: str) -> list:
    """Заголовки markdown → разделы плана W5; блоки кода не считаются структурой."""
    body = strip_frontmatter(str(text or ""))
    out = []
    fenced = False
    for line in body.splitlines():
        if re.match(r"^\s*(```|~~~)", line):
            fenced = not fenced
            continue
        if fenced:
            continue
        m = re.match(r"^(#{1,6})\s+(.+?)\s*#*\s*$", line)
        if m:
            heading = m.group(2).strip()
            if heading:
                out.append({"heading": heading, "level": len(m.group(1)),
                            "page_break_before": False})
    return out[:500]


def _word_required_missing(checks: dict, sections: list) -> list:
    have = {(s["level"], s["heading"].strip().casefold()) for s in sections}
    return [row["text"] for row in (checks.get("required_sections") or [])
            if (int(row.get("level") or 0), str(row.get("text") or "").strip().casefold()) not in have]


def word_reference_create(project: str, kind: str) -> dict:
    """Собрать эталон W1 из `docx_example`; страница получает только относительные пути."""
    kind = _word_kind(kind)
    rec = (AG_KINDS.read_kinds(project) or {}).get(kind) or {}
    if not rec:
        raise WordRefused("kind", "вид не найден")
    example = _word_path(project, rec.get("docx_example"), "docx_example", (".docx",), must_exist=True)
    if not example:
        raise WordRefused("no-example", "не задан docx_example")
    template = _word_path(project, rec.get("docx_template"), "docx_template", (".docx", ".dotx"),
                          must_exist=True)
    DR, _DP = _word_modules()
    try:
        got = DR.build(example, os.path.join(project, WORD_DIR), kind, template or None)
    except Exception as exc:  # noqa: BLE001 — DocxRefused, OSError и zipfile одинаково объясняются странице
        # Причина W1 бывает динамической и русской; странице отдаём стабильную строку
        # (её перевод есть в каталоге), а техническую подробность — только в `detail`.
        raise WordRefused("build", "не удалось собрать эталон Word", str(exc)) from exc
    return {"ok": True, "reference": _word_reference_state(project, kind, rec),
            "built": str(got.get("status") or "")}


def word_script_create(project: str, kind: str) -> dict:
    """Собрать декларативный скрипт-план W5 из последнего документа вида.

    Кода здесь нет: план — JSON «разделы, разрывы, оглавление», который W5 проверит и
    использует при preview. Источник и checks хешируются, чтобы страница видела stale.
    """
    kind = _word_kind(kind)
    rec = (AG_KINDS.read_kinds(project) or {}).get(kind) or {}
    if not rec:
        raise WordRefused("kind", "вид не найден")
    checks, checks_rel, checks_code = _word_checks(project, kind, rec)
    if checks_code:
        raise WordRefused("no-checks", "docx_checks не читается")
    source_path = _word_source(project, kind, rec)
    with open(source_path, "rb") as fh:
        source_bytes = fh.read()
    sections = _word_sections(source_bytes.decode("utf-8", "replace"))
    if not sections:
        raise WordRefused("no-sections", "в документе нет заголовков для плана")
    missing = _word_required_missing(checks, sections)
    if missing:
        raise WordRefused("required-missing", "в документе нет обязательных разделов: " + ", ".join(missing[:5]))
    _DR, DP = _word_modules()
    plan = {"version": 1, "kind": kind,
            "source_sha256": hashlib.sha256(source_bytes).hexdigest(),
            "sections": sections}
    toc = checks.get("toc") or {}
    if toc.get("enabled", True) and toc.get("depth"):
        plan["toc_depth"] = int(toc["depth"])
    try:
        plan = DP.validate_plan(plan, kind=kind,
                                toc_enabled=bool(toc.get("enabled", True)),
                                toc_depth=(toc.get("depth") if toc.get("enabled", True) else None))
    except Exception as exc:  # noqa: BLE001
        raise WordRefused("plan-invalid", "план Word не прошёл проверку", str(exc)) from exc
    plan_path, meta_path = _word_script_paths(project, kind)
    os.makedirs(os.path.dirname(plan_path), exist_ok=True)
    text = DP.dump_plan(plan)
    # plan_sha256 считается по text в UTF-8 с LF: на Windows текстовый режим
    # превратил бы файл в CRLF и статус сразу стал бы plan-changed.
    write_text_atomic(plan_path, text, newline="")
    checks_path = _word_path(project, checks_rel, "docx_checks", (".json",), must_exist=True) if checks_rel else ""
    checks_sha = ""
    if checks_path:
        with open(checks_path, "rb") as fh:
            checks_sha = hashlib.sha256(fh.read()).hexdigest()
    meta = {
        "version": WORD_PLAN_META_VERSION,
        "kind": kind,
        "plan_sha256": hashlib.sha256(text.encode("utf-8")).hexdigest(),
        "source": real_rel(project, source_path),
        "source_sha256": hashlib.sha256(source_bytes).hexdigest(),
        "docx_checks": checks_rel,
        "checks_sha256": checks_sha,
        "generated_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
    }
    write_text_atomic(meta_path, json.dumps(meta, ensure_ascii=False, indent=1, sort_keys=True) + "\n")
    return {"ok": True, "script": _word_script_state(project, kind, rec)}


def word_statuses(project: str, kinds: dict) -> dict:
    """Word-статусы каждого вида: эталон W1 и скрипт-план W5. Ошибка одного вида не роняет форму."""
    out = {}
    for kind, rec in sorted((kinds or {}).items()):
        rec = rec or {}
        if not WORD_KIND_RE.fullmatch(str(kind or "")):
            continue
        plan_path, _meta = _word_script_paths(project, kind)
        # Пустые docx-поля появляются в `read_kinds` у любого вида (это умолчания формы).
        # Статусы показывает только вид, у которого Word действительно настроен или собран.
        if not (any(k.startswith("docx_") and str(v or "").strip() for k, v in rec.items())
                or os.path.isfile(os.path.join(project, WORD_DIR, kind + ".docx"))
                or os.path.isfile(plan_path)):
            continue
        try:
            reference = _word_reference_state(project, kind, rec)
        except Exception as exc:  # noqa: BLE001 — кривой вид не должен ломать чтение остальных
            reference = {"state": "stale", "why_codes": ["invalid"], "detail": str(exc)[:300],
                         "path": real_rel(project, os.path.join(project, WORD_DIR, kind + ".docx")),
                         "meta_path": "", "example": "", "template": "", "generated_at": ""}
        try:
            script = _word_script_state(project, kind, rec)
        except Exception as exc:  # noqa: BLE001
            script = {"state": "stale", "why_codes": ["invalid"], "detail": str(exc)[:300],
                      "path": real_rel(project, plan_path), "meta_path": "", "source": "", "generated_at": ""}
        out[kind] = {"reference": reference, "script": script}
    return out


def kinds_read(project: str) -> dict:
    """Реестр артефактов проекта + что из объявленного не существует на диске."""
    sys.path.insert(0, os.path.join(KIT, "scripts"))
    import make_kinds as MK
    import importlib
    importlib.reload(MK)
    kinds = MK.read_kinds(project)
    # Состояние скрипта страницы — отдельной картой, а не полем вида: форма отправляет `kinds` назад целиком, и
    # служебный `script_status` уехал бы в aurora.config.yaml чужим полем.
    scripts = {}
    try:
        import publish_script as PS
        importlib.reload(PS)
        for kind, rec in kinds.items():
            try:
                scripts[kind] = PS.status(project, kind, rec or {})
            except (OSError, ValueError):       # кривой путь в поле вида не прячет состояние остальных
                continue
    except Exception:  # noqa: BLE001 — без скриптов форма показывает только движок и поля
        scripts = {}
    return {"kinds": kinds, "known": MK.KNOWN, "review_profiles": list(MK.REVIEW_PROFILES),
            "slots": list(MK.BUILTIN_SLOTS),          # встроенные подстановки пути и заголовка — для справки формы
            "scripts": scripts,
            "docx": word_statuses(project, kinds),
            "digest": MK.registry_digest(kinds),
            "problems": [{"kind": k, "why": w} for k, w in MK.check(project, kinds)],
            "templates": sorted(
                f for f in os.listdir(os.path.join(project, "Templates"))
                if (f.endswith(".md") or f.casefold().endswith((".docx", ".dotx", ".xml")))
                and not is_folder_guide(f)) if os.path.isdir(os.path.join(project, "Templates")) else []}


def kinds_mcp(project: str) -> list:
    """MCP-серверы, из которых вид артефакта выбирает свои (поле `mcp`): те, что получит прогон, — серверы кита и
    сервер самой Авроры (`mcp_config`). → [{name, own, about}]: описание — то, что человек написал в настройке
    сервера; у сервера Авроры (`own`) его пишет панель своим каталогом строк."""
    import agent_core as AG
    try:
        servers = AG.mcp_config(project, kit=KIT, with_aurora=True).get("mcpServers") or {}
    except Exception:  # noqa: BLE001 — без списка форма показывает записанные имена как есть
        return []
    return [{"name": n, "own": n == AG.AURORA_MCP, "about": "" if n == AG.AURORA_MCP
             else str((s or {}).get("about") or (s or {}).get("description") or "")}
            for n, s in sorted(servers.items(), key=lambda x: x[0].casefold())]


sys.path.insert(0, os.path.join(KIT, "scripts"))
import make_kinds as AG_KINDS          # noqa: E402 — список полей типа артефакта


def artifact_files(project: str, kind: str) -> list:
    """Готовые документы этого вида: имя, размер, состояние цепочки, опубликован ли."""
    rec = (AG_KINDS.read_kinds(project) or {}).get(kind) or {}
    folder = os.path.join(project, rec.get("out") or "")
    if not rec.get("out") or not os.path.isdir(folder):
        return []
    out = []
    # Подпапки того же вида — часть «Продуктивности»: AC в Activity/Epic и т.п.
    # Папки других видов, вложенные в эту, не подмешиваются.
    kinds = AG_KINDS.read_kinds(project) or {}
    other = [os.path.normpath(os.path.join(project, rec.get("out") or ""))
             for key, rec in kinds.items()
             if key != kind and rec.get("out")
             and os.path.normpath(os.path.join(project, rec.get("out") or "")).startswith(
                 os.path.normpath(folder) + os.sep)]
    for root, dirs, files in os.walk(folder):
        dirs[:] = sorted(d for d in dirs
                         if not any(os.path.normpath(os.path.join(root, d)) == p
                                    or os.path.normpath(os.path.join(root, d)).startswith(p + os.sep)
                                    for p in other))
        for name in sorted(files):
            if not name.endswith(".md") or is_folder_guide(name):
                continue
            path = os.path.join(root, name)
            head = read_text(path, limit=4000)
            fm = {}
            for line in head.splitlines():
                m = re.match(r"^([\w_]+)\s*:\s*(.*)$", line)
                if m:
                    fm[m.group(1)] = m.group(2).strip().strip('"')
            rel = os.path.relpath(path, project).replace("\\", "/")
            # Состояние кнопки — то же, что у «Файлов» (`publish_info`): «Продуктивность» не решает сама, можно ли публиковать.
            text = read_text(path, limit=MAX_EDIT)
            out.append({"name": name, "rel": rel,
                        "status": fm.get("status", "—"),
                        "published": fm.get("published", ""),
                        "url": fm.get("published_url", ""),
                        "size": os.path.getsize(path),
                        "publish": publish_info(project, rel, path, frontmatter(text), text)})
    return out


KINDS_LOCK = threading.Lock()               # два окна панели не пишут секцию `artifacts:` одновременно


def kinds_write(project: str, kinds: dict, expect: str = "") -> dict:
    """Переписать секцию `artifacts:` в aurora.config.yaml, не трогая остальной конфиг.

    Реестр правится из панели, а живёт в файле проекта: он в git, его видит любая IDE и ассистент через MCP. Панель
    здесь — удобный ввод, а не хранилище: разойтись им негде.

    `expect` — слепок реестра, который страница прочитала (`kinds_read` → `digest`, считается по тому, как секцию читает
    движок: комментарии и пустые строки изменением не считаются). Если на диске уже другое — вторая вкладка или правка
    руками, — запись не делается: `{"conflict": True, …}` и свежее состояние, как у «Типов карточек». Слепок не прислан —
    запись без проверки («Записать моё поверх»). Остальной конфиг остаётся как был байт в байт: метка порядка байтов,
    окончания строк, пустые строки между секциями; файл подменяется целиком, а не пишется на месте."""
    if not isinstance(expect, str):
        return {"error": "слепок expect должен быть строкой"}
    path = os.path.join(project, "aurora.config.yaml")
    if not os.path.isfile(path):
        return {"error": "в проекте нет aurora.config.yaml"}
    if not isinstance(kinds, dict) or not all(isinstance(r, dict) or r is None for r in kinds.values()):
        return {"error": "реестр видов — объект «вид → поля»"}
    bad = [k for k in kinds if not re.fullmatch(r"[a-z][a-z0-9\-]{1,30}", k)]
    if bad:
        return {"error": "имя типа — латиница, цифры и дефис: " + ", ".join(bad[:3])}
    # Обязательные поля вида (как у `make_kinds.check`): шаблон и папка результата. Поле, которого запись не прислала,
    # берётся с диска — запись его не стирает.
    known = AG_KINDS.read_kinds(project) or {}
    for kind, rec in sorted(kinds.items()):
        have = {**(known.get(kind) or {}), **(rec or {})}
        if not str(have.get("template") or "").strip():
            return {"error": f"вид «{kind}»: не указан шаблон — без него документ выйдет не по форме", "kind": kind,
                    "field": "template"}
        if not str(have.get("out") or "").strip():
            return {"error": f"вид «{kind}»: не указана папка результата — документу некуда лечь", "kind": kind,
                    "field": "out"}
    # Папку результата создаём ниже сразу — значит, проверяем её до записи, а не после:
    # путь к файлу в этом поле давал каталог с именем файла.
    for kind, rec in sorted(kinds.items()):
        why = AG_KINDS.out_problem(str((rec or {}).get("out") or ""))
        if why:
            return {"error": f"вид «{kind}»: папка результата — {why}"}
    # Каждое значение пишется в одну строку конфига: перевод строки превратил бы остаток в чужое поле вида.
    for kind, rec in sorted(kinds.items()):
        task = (rec or {}).get("task") or {}
        for field, value in list((rec or {}).items()) + (list(task.items()) if isinstance(task, dict) else []):
            if field == "task":
                continue
            if isinstance(value, (list, tuple)):
                value = ", ".join(str(x) for x in value)
            if AG_KINDS.value_problem(value):
                return {"error": f"вид «{kind}»: поле «{field}» — значение занимает несколько строк или содержит управляющие знаки"}
    with KINDS_LOCK:
        try:
            with open(path, encoding="utf-8", newline="") as fh:
                old = fh.read()
        except UnicodeDecodeError:
            return {"error": "aurora.config.yaml не в кодировке UTF-8 — файл не тронут"}
        except OSError as e:
            return {"error": f"не удалось прочитать aurora.config.yaml: {e.strerror or e}"}
        if expect and expect != AG_KINDS.registry_digest(AG_KINDS.read_kinds(project)):
            return {"conflict": True, "error": "виды артефактов изменились на диске с момента открытия",
                    **kinds_read(project)}
        new = AG_KINDS.write_kinds_block(old, kinds)
        # Папку результата создаём сразу: объявить её и не найти — та же ловушка,
        # что и с несуществующим шаблоном, только вскрывается в момент записи артефакта.
        for rec in kinds.values():
            out = str((rec or {}).get("out") or "").strip()
            if out and not os.path.isabs(out):
                os.makedirs(os.path.join(project, out), exist_ok=True)
        if new != old:
            try:
                import aurora_fs
                aurora_fs.write_atomic(path, new, newline="", makedirs=False)       # «\r\n» остаётся «\r\n», «\n» — «\n»
            except OSError as e:
                return {"error": f"не удалось записать aurora.config.yaml: {e.strerror or e}", "failed": True}
        digest = AG_KINDS.registry_digest(AG_KINDS.read_kinds(project))
    return {"ok": True, "kinds": len(kinds), "target": path, "digest": digest}


# ----------------------------------------------------------------- типы карточек проекта
#
# «Настройки проекта → Типы карточек». Подпись, описание и выключатель типа живут в блоке `cards:` конфига проекта, текст
# инструкции «Как определить тип карточки» — в файле `Prompts/KB_classify.md`: панель здесь только удобный ввод, а не
# хранилище, и пишет ровно три вещи — блок `cards:`, файл инструкции и каталог типов `meta/card_types.md`, который
# собирается по блоку. Разбор блока, его запись, реестр и каталог — модуль `card_types` (тот же, что у `kb:cards`);
# здесь — проверка того, что прислала страница, защита от потерянного обновления и ответ страницы.
#
# Защита от потерянного обновления — тот же слепок, что у «Файлов» (`file_write`): страница отдаёт назад то, что прочитала
# (`overrides_digest`, `guide.digest`), а сервер пишет, только если на диске всё ещё оно. Слепок блока считается по
# тому, как блок читает движок, а не по байтам: комментарий или пустая строка в нём изменением не считаются. Слепок
# файла инструкции — sha256 его байтов, у отсутствующего файла — `CARDS_ABSENT`. Слепок не прислан — запись без проверки
# (так «Оставить мою версию» пишет поверх чужого, когда человек так решил).

import card_types as CARDS                  # noqa: E402 — реестр типов карточек, блок `cards:`, инструкция выбора типа

CARDS_LOCK = threading.Lock()              # два окна панели не пишут блок и инструкцию одновременно
CARDS_ABSENT = "absent"                    # слепок файла, которого на диске нет
CARDS_GUIDE_MAX = 50_000                   # знаков: больше инструкции быть не может (предупреждение — с `CARDS.GUIDE_LIMIT`)
CARDS_MAX_TYPES = 200                      # записей в одном запросе: типов тринадцать и свои, двух сотен хватает всем


def _one_line(text) -> str:
    """Текст в одну строку: управляющие знаки и переводы строк — пробелами, подряд идущие пробелы — одним."""
    return " ".join(head_value("" if text is None else str(text)).split())


def _cards_digest_of(raw: bytes) -> str:
    return hashlib.sha256(raw).hexdigest()


def _cards_guide_target(project: str) -> str:
    """Путь файла инструкции — или "" (файл или его папка лежит за ссылкой).

    `inside()` отдаёт путь с уже разрешёнными ссылками: ссылка `Prompts/KB_classify.md` → `../aurora.config.yaml` прошла бы
    как «внутри проекта», и инструкция записалась бы в конфиг. Поэтому разрешённый путь обязан совпасть с прямым:
    `<проект>/Prompts/KB_classify.md` без единой ссылки по дороге. Читается и пишется только такой файл."""
    want = os.path.join(os.path.realpath(project), *CARDS.GUIDE_REL.split("/"))
    full = inside(project, CARDS.GUIDE_REL)
    return full if full and os.path.normcase(full) == os.path.normcase(want) else ""


def _cards_encodable(value, depth: int = 0) -> bool:
    """Все строки внутри (и ключи словарей) записываются в UTF-8. Одиночный суррогат в JSON разбирается, но не кодируется:
    ни записать его в файл, ни вернуть странице в ответе — соединение оборвалось бы. Вглубь — до трёх уровней
    (`тип → поле → значение`): глубже запрос всё равно отклоняется как не тот объект."""
    if isinstance(value, str):
        try:
            value.encode("utf-8")
        except UnicodeEncodeError:
            return False
        return True
    if depth < 3 and isinstance(value, dict):
        return all(_cards_encodable(k, depth + 1) and _cards_encodable(v, depth + 1) for k, v in value.items())
    if depth < 3 and isinstance(value, (list, tuple)):
        return all(_cards_encodable(v, depth + 1) for v in value)
    return True


def _cards_overrides_digest(project: str) -> str:
    """Слепок блока `cards:` так, как его видит движок: типы и их поля, без комментариев и пустых строк."""
    found, _problems = CARDS.read_config_overrides(project)
    blob = json.dumps({tid: rec for tid, rec in found.items() if rec}, sort_keys=True, ensure_ascii=True)
    return _cards_digest_of(blob.encode("utf-8"))


def _cards_type_row(t, reg, lang: str) -> dict:
    """Один тип для таблицы: то, что показано, и то, что умолчание шаблона (на языке интерфейса)."""
    ru = lang == DEFAULT_LANG
    p = t.passport
    default_name = _one_line(p.get("name") if ru else t.name_en)
    default_text = _one_line(p.get("description") if ru else t.description_en)
    # Своя подпись проекта — данные проекта и показывается как есть; остальное — на языке интерфейса.
    name = _one_line(t.name) if "title" in t.overridden else default_name
    text = _one_line(t.description) if "description" in t.overridden else default_text
    own = reg.overrides.get(t.id, {})
    return {"id": t.id, "name": name, "description": text,
            "default_name": default_name, "default_description": default_text,
            "template": t.template_file, "version": t.version, "versions": list(t.versions),
            "section": t.section, "class": t.cls, "kinds": list(t.kinds), "home": t.home,
            "enabled": bool(t.enabled), "origin": t.origin, "overridden": list(t.overridden),
            # выключен самим реестром (два шаблона в одном разделе), а не проектом: настройкой не включается
            "locked": (not t.enabled) and own.get("enabled") is not False}


def _cards_types(reg, lang: str) -> list:
    """Типы в порядке каталога: типы кита как в таблице плана, затем проектные по идентификатору."""
    def key(t):
        order = CARDS.KIT_TYPE_ORDER
        return (0, order.index(t.id), "") if t.id in order else (1, 0, t.id)
    return [_cards_type_row(t, reg, lang) for t in sorted(reg.types.values(), key=key)]


def _cards_read_file(full: str):
    """(байты, отказ) файла до потолка редактора. Нет файла — (None, ""); больше потолка или не читается — отказ-код."""
    if not full or not os.path.isfile(full):
        return None, ""
    try:
        with open(full, "rb") as f:
            raw = f.read(MAX_EDIT + 1)
    except OSError:
        return None, "unreadable"
    return (None, "big") if len(raw) > MAX_EDIT else (raw, "")


def _cards_kit_guide():
    """Текст инструкции кита и слепок его файла: (текст, слепок). Нет файла — ("", "")."""
    raw, _why = _cards_read_file(inside(KIT, CARDS.KIT_GUIDE_REL))
    if raw is None:
        return "", ""
    sn = sniff_text(raw)
    return (sn["text"] if sn["strict"] else ""), sn["digest"]


def _cards_same_text(a: str, b: str) -> bool:
    return a.replace("\r\n", "\n").strip() == b.replace("\r\n", "\n").strip()


def _cards_guide(project: str) -> dict:
    """Инструкция выбора типа: эффективный текст (файл проекта, иначе кита), его слепок и что в нём не так.

    `readonly` — почему файл проекта нельзя сохранить из панели: `lossy` (не читается как UTF-8 или cp1251), `big`
    (больше потолка редактора), `unreadable`, `link` (файл или его папка лежит за ссылкой: через ссылки панель не
    читает и не пишет); пусто — можно."""
    full = _cards_guide_target(project)
    raw, why = _cards_read_file(full)
    kit_text, kit_digest = _cards_kit_guide()
    mine, digest, readonly = "", CARDS_ABSENT, ""
    if not full:
        digest, readonly = "", "link"
    elif why:
        digest, readonly = "", why             # прочитать не вышло: слепка нет, и писать поверх вслепую нельзя
    elif raw is not None:
        sn = sniff_text(raw)
        mine, digest = sn["text"], sn["digest"]
        readonly = "" if sn["strict"] else "lossy"
    project_text = bool(mine.strip())
    text = mine if project_text else kit_text
    return {"path": CARDS.GUIDE_REL, "exists": raw is not None or bool(why),
            "source": "project" if project_text else ("kit" if kit_text else ""),
            "text": text, "digest": digest, "kit_digest": kit_digest, "kit_available": bool(kit_text),
            "modified": project_text and bool(kit_text) and not _cards_same_text(mine, kit_text),
            "readonly": readonly, "chars": len(text), "limit": CARDS.GUIDE_LIMIT, "checks": CARDS.guide_checks(text)}


def _cards_stats(project: str, reg):
    """Сводка `kb:cards --stats` по базе: сколько карточек по шаблонам, до-шаблонных и с нарушениями.
    Читает всю базу, поэтому отдаётся только по просьбе (`stats=1`). Нет типов или базы — None."""
    if not reg.types or not os.path.isdir(os.path.join(project, CARDS.KB_ROOT)):
        return None
    try:
        st = CARDS.stats_of(CARDS.check_cards(project, reg, (), "advisory"), reg)
    except Exception:  # noqa: BLE001 — сводка не повод ронять страницу настроек: счётчики просто не показываются
        return None
    return {"total": st["cards"], "stamped": st["stamped"], "legacy": st["legacy"], "pre_template": st["pre_template"],
            "by_template": st["by_template"], "outdated": st["outdated"], "violations": st["with_violations"],
            "by_code": st["by_code"]}


def cards_state(project: str, lang: str = DEFAULT_LANG, stats: bool = False) -> dict:
    """Всё, что нужно странице «Типы карточек»: типы, инструкция, каталог, проблемы реестра (и, по просьбе, сводка)."""
    reg = CARDS.safe_registry(project, KIT)
    out = {"types": _cards_types(reg, lang), "problems": list(reg.problems),
           "overrides": {tid: dict(rec) for tid, rec in reg.overrides.items()},
           "overrides_digest": _cards_overrides_digest(project),
           "limits": {"title": CARDS.TITLE_LIMIT, "description": CARDS.DESCRIPTION_LIMIT},
           "catalog": {"state": CARDS.catalog_state(project, reg, KIT), "pinned": CARDS.catalog_pinned(project),
                       "path": CARDS.CATALOG_REL},
           "guide": _cards_guide(project)}
    if stats:
        out["stats"] = _cards_stats(project, reg)
    return out


def cards_status(res: dict) -> int:
    """Код ответа по результату записи: расхождение — 409, отказ записать — 500, неверный запрос — 400."""
    if res.get("conflict"):
        return 409
    if res.get("failed"):
        return 500
    return 400 if res.get("error") else 200


def _cards_clean(overrides, reg):
    """Что прислала страница → (блок к записи, отказ). Блок — только отличия от умолчаний шаблонов: подпись или описание,
    равные умолчанию (на любом языке паспорта), и включённый тип переопределением не считаются — возврат к умолчанию
    убирает запись. Отказ — готовый ответ с `error`: тип вне реестра, чужое поле, не строка, длиннее предела."""
    if not isinstance(overrides, dict):
        return None, {"error": "переопределения — объект вида «тип → поля title, description, enabled»"}
    if len(overrides) > CARDS_MAX_TYPES:
        return None, {"error": "в запросе слишком много типов"}
    limits = {"title": CARDS.TITLE_LIMIT, "description": CARDS.DESCRIPTION_LIMIT}
    clean = {}
    for tid, rec in overrides.items():
        if not isinstance(tid, str) or not CARDS.TYPE_ID_RE.match(tid):
            return None, {"error": f"имя типа «{_one_line(tid)[:40]}» не подходит: 2–31 знак, a-z, 0-9 и «-»"}
        t = reg.types.get(tid)
        if t is None:
            return None, {"error": f"типа «{tid}» нет в реестре проекта"}
        if rec is None:
            continue
        if not isinstance(rec, dict):
            return None, {"error": f"у типа «{tid}» нужен объект с полями title, description, enabled"}
        bad = [_one_line(k)[:40] for k in rec if k not in CARDS.OVERRIDE_FIELDS]
        if bad:
            return None, {"error": f"у типа «{tid}» нельзя переопределять «{bad[0]}»: допустимы только title, description, "
                                   "enabled — раздел, класс, шаблон, виды и статусы принадлежат шаблону"}
        row = {}
        for key, defaults in (("title", (t.passport.get("name"), t.name_en)),
                              ("description", (t.passport.get("description"), t.description_en))):
            value = rec.get(key)
            if value is None:
                continue
            if not isinstance(value, str):
                return None, {"error": f"у типа «{tid}» поле «{key}» должно быть строкой"}
            text = _one_line(value)
            if len(text) > limits[key]:
                return None, {"error": f"у типа «{tid}» поле «{key}» длиннее {limits[key]} знаков"}
            if text and text not in {_one_line(d) for d in defaults}:
                row[key] = text
        flag = rec.get("enabled")
        if flag is not None and flag != "":
            if isinstance(flag, str) and flag.strip().lower() in ("true", "false"):
                flag = flag.strip().lower() == "true"
            if not isinstance(flag, bool):
                return None, {"error": f"у типа «{tid}» поле «enabled» — true или false"}
            if flag is False:
                row["enabled"] = False
        if row:
            clean[tid] = row
    return clean, None


def cards_save(project: str, overrides, expect="", lang: str = DEFAULT_LANG) -> dict:
    """Записать блок `cards:` целиком (то, что прислано, и есть новое состояние) и пересобрать каталог типов.

    Пишется только блок `cards:` конфига — остальной конфиг, комментарии вне блока и окончания строк остаются как были.
    Записи блока о типах, которых в реестре нет (шаблон убрали, тип ждёт возвращения), страница не знает и не стирает.
    Ответ — как у `cards_state`, плюс `ok` и `catalog_result`: `written`, `unchanged`, `pinned` (проект оставил каталог
    себе), `none` (базы или типов нет) или `failed`."""
    if not isinstance(expect, str) or not _cards_encodable(expect):
        return {"error": "слепок expect должен быть строкой"}
    if not _cards_encodable(overrides):
        return {"error": "в запросе есть знаки, которых нет в Юникоде (одиночные суррогаты): запрос отклонён"}
    reg = CARDS.safe_registry(project, KIT)
    if not reg.types:
        return {"error": "в реестре проекта нет ни одного типа: шаблоны карточек не доставлены — выполните kit:update"}
    clean, refusal = _cards_clean(overrides, reg)
    if refusal:
        return refusal
    with CARDS_LOCK:
        if expect and expect != _cards_overrides_digest(project):
            return {"conflict": True, "error": "настройки типов карточек изменились на диске с момента открытия",
                    **cards_state(project, lang)}
        current, _problems = CARDS.read_config_overrides(project)
        keep = {tid: rec for tid, rec in current.items() if rec and tid not in reg.types}
        try:
            CARDS.save_overrides(project, {**keep, **clean}, known=set(reg.types) | set(keep))
        except FileNotFoundError:
            return {"error": "в проекте нет aurora.config.yaml"}
        except UnicodeDecodeError:
            return {"error": "aurora.config.yaml не в кодировке UTF-8 — файл не тронут"}
        except ValueError:
            return {"error": "переопределения не приняты: проверьте названия, описания и выключатели типов"}
        except OSError as e:
            return {"error": f"не удалось записать aurora.config.yaml: {e.strerror or e}", "failed": True}
        fresh = CARDS.safe_registry(project, KIT)
        result = "none"
        if CARDS.catalog_pinned(project):
            result = "pinned"
        elif CARDS.catalog_state(project, fresh, KIT):
            try:
                result = "written" if CARDS.write_catalog(project, fresh, kit_root=KIT) else "unchanged"
            except OSError:
                result = "failed"
    out = {**cards_state(project, lang), "ok": True, "catalog_result": result}
    if result == "failed":
        out["warning"] = "настройки типов записаны, но каталог типов карточек не пересобран — пересоберите его командой kb:cards --write --apply"
    return out


def _cards_guide_commit(project: str, expect, lang: str, build) -> dict:
    """Записать файл инструкции: сверить слепок, собрать байты (`build(sn, raw)` → (байты, отказ)) и подменить файл
    целиком (временный файл рядом + замена). Путь один и от страницы не берётся; файл за ссылкой не пишется."""
    if not isinstance(expect, str) or not _cards_encodable(expect):
        return {"error": "слепок expect должен быть строкой"}
    full = _cards_guide_target(project)
    if not full:
        return {"error": "Prompts/KB_classify.md или его папка — ссылка: через ссылки панель не пишет"}
    with CARDS_LOCK:
        raw, why = _cards_read_file(full)
        if why:
            return {"error": "файл инструкции больше потолка редактора или не читается — правьте его в редакторе"}
        if raw is None and os.path.exists(full):
            return {"error": "Prompts/KB_classify.md — не файл: переименуйте или уберите его и сохраните снова"}
        digest = CARDS_ABSENT if raw is None else _cards_digest_of(raw)
        sn = sniff_text(raw) if raw is not None else None
        if expect and expect != digest:
            return {"conflict": True, "error": "файл инструкции изменился на диске с момента открытия",
                    "disk": sn["text"] if sn else "", "digest": digest, **cards_state(project, lang)}
        data, refusal = build(sn, raw)
        if refusal:
            return refusal
        if data == raw:
            return {**cards_state(project, lang), "ok": True, "unchanged": True}
        # Временный файл — со случайным именем и созданный заново (`O_EXCL`): готовая ссылка с предсказуемым именем
        # рядом с инструкцией не заставит панель перезаписать чужой файл.
        tmp = ""
        try:
            os.makedirs(os.path.dirname(full), exist_ok=True)
            fd, tmp = tempfile.mkstemp(prefix=".KB_classify.", suffix=".aurora-tmp", dir=os.path.dirname(full))
            with os.fdopen(fd, "wb") as f:
                f.write(data)
            try:
                shutil.copymode(full, tmp)      # права прежнего файла переходят к новому
            except OSError:
                os.chmod(tmp, 0o644)            # файла ещё не было: права обычного нового файла, а не 0600 от mkstemp
            replace_file(tmp, full)
        except OSError as e:
            if tmp:
                try:
                    os.remove(tmp)
                except OSError:
                    pass
            return {"error": f"не удалось записать файл: {e.strerror or e}", "failed": True}
    return {**cards_state(project, lang), "ok": True}


def cards_guide_write(project: str, text, expect="", lang: str = DEFAULT_LANG) -> dict:
    """Записать текст инструкции в `Prompts/KB_classify.md`. Кодировка и окончания строк файла сохраняются; текст без
    перевода строки в конце получает его. Пустой текст и текст длиннее `CARDS_GUIDE_MAX` отклоняются; длиннее
    `CARDS.GUIDE_LIMIT`, без шагов 0–7 или без формата ответа — записывается, а `guide.checks` называет, что не так."""
    if not isinstance(text, str) or not _cards_encodable(text):
        return {"error": "текст инструкции должен быть строкой"}
    if not text.strip():
        return {"error": "текст инструкции пуст — чтобы вернуться к тексту кита, нажмите «Вернуть текст кита»"}
    if len(text) > CARDS_GUIDE_MAX:
        return {"error": f"инструкция длиннее {CARDS_GUIDE_MAX} знаков"}
    body = text.removeprefix("\ufeff")
    body = body if body.endswith("\n") else body + "\n"
    try:
        CARDS.guide_checks(body)         # текст разбирается до записи: непригодный не должен оставить файл, который ломает чтение
    except Exception:  # noqa: BLE001 — любой сбой разбора: отказ без записи
        return {"error": "текст инструкции не разбирается: проверьте заголовки шагов «## Шаг N.»"}

    def build(sn, _raw):
        if sn is not None and not sn["strict"]:
            return None, {"error": "файл инструкции не читается как UTF-8 или cp1251: сохранение потеряло бы байты"}
        enc, eol = (sn["encoding"], sn["eol"]) if sn else ("utf-8", "lf")
        data, bad = encode_text(body, enc, eol)
        if data is None:
            return None, {"error": f"знака «{bad}» нет в кодировке файла ({enc}): файл не сохранён"}
        return data, None
    return _cards_guide_commit(project, expect, lang, build)


def cards_guide_reset(project: str, expect="", lang: str = DEFAULT_LANG) -> dict:
    """Вернуть инструкции текст кита: файл проекта заменяется копией `<кит>/scaffold/Prompts/KB_classify.md` байт в байт."""
    kit_raw, _why = _cards_read_file(inside(KIT, CARDS.KIT_GUIDE_REL))
    if kit_raw is None or not sniff_text(kit_raw)["strict"] or not kit_raw.strip():
        return {"error": "текста кита нет: scaffold/Prompts/KB_classify.md не найден — обновите кит"}
    return _cards_guide_commit(project, expect, lang, lambda _sn, _raw: (kit_raw, None))


def cards_guide_check(text) -> dict:
    """Проверка текста инструкции без записи: что в нём не так (`CARDS.guide_checks`) и сколько в нём знаков."""
    if not isinstance(text, str) or not _cards_encodable(text):
        return {"error": "текст инструкции должен быть строкой"}
    if len(text) > CARDS_GUIDE_MAX:
        return {"error": f"инструкция длиннее {CARDS_GUIDE_MAX} знаков"}
    try:
        return {"checks": CARDS.guide_checks(text), "chars": len(text), "limit": CARDS.GUIDE_LIMIT}
    except Exception:  # noqa: BLE001 — страница получает отказ, а не оборванное соединение
        return {"error": "текст инструкции не разбирается: проверьте заголовки шагов «## Шаг N.»"}


def agent_ping(project: str) -> dict:
    """Живой прогон цепочки. Подпроцессом и с cwd проекта: наслоение .env — как у агента."""
    script = script_path(project or KIT, "agent_core.py")
    try:
        p = subprocess.run([python_executable(), script, "--ping", "--json"],
                           cwd=project or KIT, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=180)
        return json.loads(p.stdout.strip().splitlines()[-1])
    except Exception as e:  # noqa: BLE001
        return {"error": f"ping не выполнен: {type(e).__name__}: {e}"}


def agent_venv_install() -> dict:
    """Поставить/обновить Pydantic AI. Синхронно: локальная панель, пользователь ждёт."""
    try:
        p = subprocess.run([python_executable(), os.path.join(KIT, "scripts", "agent_core.py"),
                            "--venv-install"], capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=2400)
        CACHE.pop("env", None)      # строка в «Установке» обязана обновиться
        CACHE.pop("access", None)   # и настоящий запуск — тоже
        return {"ok": p.returncode == 0, "log": (p.stdout + p.stderr).strip()[-600:]}
    except Exception as e:  # noqa: BLE001
        return {"error": f"установка не выполнена: {type(e).__name__}: {e}"}


# ----------------------------------------------------------------- надстройки движка

def _extras():
    sys.path.insert(0, os.path.join(KIT, "scripts"))
    import aurora_extras as EX
    return EX


def extras_state(fresh: bool = False) -> dict:
    """Надстройки движка: что стоит, что вышло в git и на PyPI, подключён ли граф в MCP.

    Сеть спрашивается раз в шесть часов (кэш модуля), `fresh` — по кнопке «Проверить».
    """
    return {"extras": _extras().status(fresh=fresh)}


_ACCESS_LOCK = threading.Lock()


def run_adapter(project: str = "") -> str:
    """Файл адаптера той копии движка, которой пойдёт прогон: `<проект>/.aurora/scripts/agents/…`, если у
    проекта есть свой движок (`script_path`), иначе — кита."""
    core = script_path(project, "agent_core.py") if project else os.path.join(KIT, "scripts", "agent_core.py")
    return os.path.join(os.path.dirname(core), "agents", "pydantic_ai_adapter.py")


def me() -> dict:
    """Кто эта панель (`access_check.whoami`): пользователь процесса не меняется, пока панель жива."""
    if "me" not in CACHE:
        import access_check as AC
        CACHE["me"] = AC.whoami()
    return CACHE["me"]


def install_access(project: str = "", fresh: bool = False) -> dict:
    """Для кого проверено и работают ли надстройки ДЛЯ ЭТОГО пользователя — настоящим запуском, как в
    прогоне выбранного проекта (`access_check.report`). Запуск адаптера стоит секунды, поэтому ответ
    держится в памяти панели до «Проверить снова» (`fresh`) или установки из панели."""
    with _ACCESS_LOCK:
        got = CACHE.setdefault("access", {})
        if fresh or project not in got:
            import access_check as AC
            got[project] = AC.report(run_adapter(project), project or None)
            CACHE["me"] = got[project]["me"]
        return got[project]


def extras_check(extra_id: str) -> dict:
    """Проверить заново, совместима ли установленная версия Pydantic AI с Авророй."""
    EX = _extras()
    if extra_id != "pydantic-ai":
        return {"ok": False, "error": "проверка совместимости есть только у Pydantic AI"}
    have = EX.installed_version(extra_id)
    if not have:
        return {"ok": False, "error": "Pydantic AI не установлен"}
    chk = EX.check_compat(have)
    return {"ok": bool(chk.get("ok")), "version": have, "problems": chk.get("problems") or []}


def extras_install(extra_id: str) -> dict:
    """Поставить или обновить надстройку. Синхронно: локальная панель, человек ждёт.

    Установка одна на кит — `aurora_extras.install`: тот же путь, что из терминала,
    вместе с подключением MCP-сервера графа после graphify.
    """
    EX = _extras()
    if extra_id not in EX.EXTRAS:
        return {"error": f"неизвестная надстройка: {extra_id}"}
    res = EX.install(extra_id)
    CACHE.pop("env", None)          # строки «Установки» обязаны обновиться
    CACHE.pop("access", None)       # и настоящий запуск — тоже
    return res


# ----------------------------------------------------------------- выполнение

def _int_or_zero(value) -> int:
    """Число вызовов из файла тревог: файл правили руками — строка не роняет `/api/state`."""
    try:
        return int(value or 0)
    except (TypeError, ValueError):
        return 0


def adapter_alarm() -> list:
    """Тревоги вызова модели, которые пишет движок (`agent_core`): [{key, path, area, kind, sub, fix,
    args, at, why, project, calls}].

    `area`: `adapter` — Pydantic AI выбран, а вызовы идут мимо него (`note_bypass`), снимает первый
    же вызов того же пути, прошедший через адаптер; `link` — нет связи с бэкендом
    (`link_note`), снимает первый же ответ этого бэкенда; `timeout` — ответа за срок нет:
    `model_timeout` (адаптер исправен) или `adapter_hang` (причина не установлена), тоже
    снимается успешным вызовом пути.
    `kind` — вид по таблице причин движка, `fix` — куда ведёт кнопка: `install`, `version`,
    `models` или ничего. `key` — ключ записи в файле тревог: по нему панель снимает одну
    полосу, не трогая соседние. Строка без вида (написана до 1.176.0) читается как
    неисправность адаптера, вид — по тексту."""
    import agent_core as AG
    # Кит могли обновить наполовину: старый agent_core не знает скрытия — полоса просто останется видимой.
    snoozed = AG.read_alarm_snooze() if hasattr(AG, "read_alarm_snooze") else {}
    rows = []
    for key, row in sorted(AG.read_alarm().items()):
        if isinstance(row, dict):
            if key in snoozed:
                continue              # человек скрыл эту тревогу на сутки; проверка идёт своим чередом
            try:
                cause = AG.alarm_cause(row)
            except (TypeError, ValueError, KeyError):
                continue                  # строку тревоги правили руками: панель из-за неё не падает
            if cause.area == "link" and AG.alarm_age(row) > AG.LINK_ALARM_TTL:
                continue                  # забытая тревога связи (бэкенд убран из настройки) не висит вечно
            if cause.area in ("adapter", "timeout") and hasattr(AG, "adapter_alarm_fresh") \
                    and not AG.adapter_alarm_fresh(row):
                AG.forget_alarm(key)      # разовый сбой или таймаут не держит полосу неделю
                continue
            project_path = str(row.get("project") or "")
            if (cause.area == "link" and project_path and not os.path.isdir(project_path)
                    and AG.alarm_age(row) > AG.LINK_ALARM_DEAD_PROJECT):
                # Проект удалён или его диск отключён давно: ответа этому бэкенду уже
                # не будет, и красная полоса на всей машине — ложная.
                AG.forget_alarm(key)
                continue
            rows.append({"key": key, "path": str(row.get("path") or key), "area": cause.area,
                         "kind": cause.kind,
                         "sub": cause.sub, "fix": cause.fix, "args": dict(cause.args),
                         "at": row.get("at", ""), "why": str(cause),
                         "project": os.path.basename(str(row.get("project") or "")),
                         "calls": _int_or_zero(row.get("calls")),
                         # беда venv лечится «Установкой» — и она для того, кто запустил панель (а с ней прогон):
                         # имя называет живая полоса, в файле тревоги и итоге прогона его нет (`_shown_path`)
                         **({"user": me().get("user") or ""} if cause.area == "adapter" and cause.fix == "install"
                            else {})})
    return rows


def forget_link_alarm(key: str) -> bool:
    """Скрыть тревогу связи `link:N`, бота `bot:*` или агента `agent:*` на сутки.

    Ждать ответа бэкенда некому: он убран из настройки или вызовы давно идут через основной.
    Тогда полоса висела бы до суток, хотя решение уже принято человеком. Новый отказ того же
    бэкенда снова запишет тревогу, но панель не покажет её до срока; ответ бэкенда снимает
    скрытие сразу — проверка не выключается."""
    import agent_core as AG
    check = getattr(AG, "alarm_key_snoozable", None)
    allowed = check(key) if callable(check) else bool(re.fullmatch(r"link:\d+", str(key or "")))
    if not allowed:
        return False
    if hasattr(AG, "snooze_alarm"):
        AG.snooze_alarm(key)
    else:
        AG.forget_alarm(key)
    return True


def bots_brief(project: str) -> list:
    """Боты проекта коротко — для выбора в шаге цепочки: [{file, name, enabled}]."""
    try:
        return [{"file": b["file"], "name": b["meta"].get("name") or b["file"],
                 "enabled": bool(b["meta"].get("enabled"))}
                for b in BOTS.list_bots(project, with_checks=False)]
    except Exception:  # noqa: BLE001 — битый бот не гасит раздел
        return []


def _bot_rel(project: str, file: str) -> str:
    """Файл бота только из папки bots/ проекта: путь приходит из браузера."""
    rel = str(file or "").replace("\\", "/")
    if not re.match(r"^bots/[^/]+\.md$", rel):
        raise ValueError("файл бота — только .md в папке bots/ проекта")
    if not os.path.isfile(os.path.join(project, rel)):
        raise ValueError("бота нет")
    return rel


# Реплика разбора идёт минутами (модели с рассуждениями). Окно могут закрыть и открыть снова,
# а вторая реплика к тому же боту, пока идёт первая, писала бы разговор наперегонки: пока
# реплика идёт, вторая получает отказ, а окно ждёт и подхватывает ответ из файла разговора.
COACH_BUSY: dict = {}
COACH_LOCK = threading.Lock()


def _coach_key(project: str, rel: str) -> tuple:
    return os.path.realpath(project), rel


def coach_state(project: str, file: str) -> dict:
    """Разговор о промпте бота: реплики, идёт ли реплика сейчас, когда спрашивали
    инструменты серверов."""
    import bot_coach as BCo
    try:
        rel = _bot_rel(project, file)
    except ValueError as e:
        return {"error": str(e)}
    data = BCo.load(project, rel)
    with COACH_LOCK:
        since = COACH_BUSY.get(_coach_key(project, rel))
    return {"messages": data.get("messages") or [], "busy": since is not None,
            "busy_since": since, "inventory_at": (data.get("inventory") or {}).get("at")}


def coach_action(project: str, payload: dict, lang: str) -> dict:
    """Реплика разговора о промпте (`bot_coach.turn`) или «начать заново»."""
    import bot_coach as BCo
    try:
        rel = _bot_rel(project, payload.get("file", ""))
    except ValueError as e:
        return {"ok": False, "error": str(e)}
    key = _coach_key(project, rel)
    with COACH_LOCK:
        if key in COACH_BUSY:
            return {"ok": False, "busy": True,
                    "error": "разбор этого бота уже идёт — ответ придёт в окно разбора"}
        COACH_BUSY[key] = time.time()
    try:
        if payload.get("reset"):
            return BCo.reset(project, rel)
        meta = BOTS.clean_meta(payload.get("meta") or {})
        return BCo.turn(project, rel, meta, str(payload.get("body") or ""),
                        str(payload.get("message") or ""), str(payload.get("pick") or ""),
                        refresh=bool(payload.get("refresh")), lang=lang)
    except BCo.CoachError as e:
        return {"ok": False, "error": str(e)}
    finally:
        with COACH_LOCK:
            COACH_BUSY.pop(key, None)


def harness_state(versions: bool = False) -> dict:
    """Ассистенты из каталога кита (`scripts/harnesses.json`) и два сервера в каждом.

    Строк вдвое больше, чем ассистентов: у каждой своё поле `server` (`aurora` — знания,
    `aurora-remote` — управление), своя запись, свой сниппет и свои копии файла.
    Пояснения к ассистентам — в каталоге строк раздела, а не в ответе: так они на языке
    интерфейса.
    """
    import harness_mcp as HM
    try:
        rows = HM.detect(versions=versions)
    except Exception as e:  # noqa: BLE001 — битый каталог не роняет раздел
        return {"error": f"каталог ассистентов не прочитан: {e}"}
    for r in rows:
        r.pop("note", None)
    command, args = HM.server_command(KIT)
    remote_command, remote_args = HM.server_command(KIT, "aurora-remote")
    return {"harnesses": rows, "command": command, "args": args,
            "servers": {"aurora": {"command": command, "args": args},
                        "aurora-remote": {"command": remote_command,
                                          "args": remote_args}}}


def harness_action(action: str, payload: dict) -> dict:
    """Подключить MCP Авроры к ассистенту или вернуть его файл из копии."""
    import harness_mcp as HM
    hid = str(payload.get("id") or "")
    server = str(payload.get("server") or HM.NAME)
    mode = str(payload.get("mode") or "local")
    try:
        if action == "add":
            return HM.add(hid, server=server, mode=mode)
        return HM.restore(hid, str(payload.get("stamp") or ""), server=server)
    except HM.HarnessError as e:
        return {"ok": False, "error": str(e)}


def job_path_hint(project: str, cmd: str, parent: str) -> str:
    """Выгрузка одной кнопкой: длинные пути названы одной строкой в начале. Шаг маршрута её не печатает —
    маршрут сказал о них один раз на весь прогон. Справка не имеет права помешать запуску команды."""
    try:
        if parent or cmd not in RR.sync_commands(project):
            return ""
        return RR.paths_lines(sys.modules[__name__], project, RR.Texts(sys.modules[__name__], "ru"))[0]
    except Exception:  # noqa: BLE001
        return ""


def _args_for_old_script(path: str, args: list) -> list:
    """`--allow КОД` не уходит скрипту движка проекта, который его не знает.

    Проект ещё не обновлён после выхода нового кита (состояние «устарел»): скрипт `publish_doc.py` старше
    предохранителя выходных команд (BL-SEC-22) отверг бы запуск «unrecognized arguments: --allow …», а
    предохранителя в нём нет — разрешать нечего. Кнопка работает как до обновления."""
    if "--allow" not in args:
        return args
    try:
        with open(path, encoding="utf-8", errors="replace") as f:
            if re.search(r"""["']--allow["']""", f.read()):
                return args
    except OSError:
        return args
    out, i = [], 0
    while i < len(args):
        if args[i] == "--allow":
            i += 2
            continue
        out.append(args[i])
        i += 1
    return out


def start_job(project: str, cmd: str, extra: list, parent: str = "", net_policy: str = "", net_wait: bool = False) -> str:
    row = command_by_name(cmd)
    if not row or not row["runnable"]:
        raise ValueError(f"команда «{cmd}» не запускается панелью")
    allowed = set(row["flags"]) | {"--apply", "--allow-dirty", "--force", "--json"}
    args = list(row["fixed_flags"])
    for a in extra:
        head = a.split("=")[0]
        if head.startswith("--") and head not in allowed:
            raise ValueError(f"флаг {head} не объявлен командой «{cmd}»")
        args.append(a)

    path = script_path(project, row["script"])
    args = _args_for_old_script(path, args)
    job_id = secrets.token_hex(8)
    run_id = utc_slug() + "-" + job_id[:6]
    run_dir = os.path.join(runs_dir(project), run_id)
    queued_at = time.time()
    job = {"id": job_id, "cmd": cmd, "args": args, "project": project, "rc": None,
           "out": [], "started": queued_at, "queued_at": queued_at,
           "active_started": None, "done": False, "run_id": run_id,
           "run_dir": run_dir, "net_long": 0,
           "parent": parent, "last_out": time.time(), "cancel": threading.Event(),
           "state": "queued", "resources": list(TS.resources_for(cmd, args)),
           # Долгий шаг, которому нужна связь: при обрыве сторож приостановит его, а не
           # снимет. Шаг маршрута/цепочки — всегда; одиночные агент, синк и карта — тоже.
           "pausable": bool(parent or net_policy or cmd.startswith(
               ("agent:", "sync:", "kb:map", "kb:embed", "kb:repair"))),
           "queue_reason": ""}
    with JOBS_LOCK:
        # Та же команда с теми же аргументами в том же проекте уже идёт — второй процесс рядом не
        # заводим, а отдаём идущее задание: двойной щелчок, вторая вкладка или повтор после
        # обрыва связи иначе запускали два одинаковых пишущих прогона над одной базой. Проверка
        # и запись — под одним замком, иначе два запроса одновременно оба не найдут друг друга.
        for running in JOBS.values():
            if (not running["done"] and running["project"] == project
                    and running["cmd"] == cmd and running["args"] == args
                    and (running.get("parent") or "") == (parent or "")):
                return running["id"]
        trim_jobs()
        JOBS[job_id] = job

    def worker():
        run_log = None
        try:
            with JOBS_LOCK:
                job["state"] = "running"
                job["started"] = time.time()
                job["active_started"] = job["started"]
                job["queue_reason"] = ""
            # Архив прогона — до запуска, а не после. Раньше папка появлялась только у
            # запустившегося процесса, и шаг, упавший на самом запуске, не оставлял ничего:
            # в PRJ-A 21.09 kb:embed и дважды sync:confluence встали с кодом 2 без вывода
            # и без журнала — разобрать, что случилось, было не по чему.
            run_cdir = run_dir
            try:
                os.makedirs(run_cdir, exist_ok=True)
                run_log = open(os.path.join(run_cdir, "console.log"), "w", encoding="utf-8")
            except OSError:
                run_log = None
            # Строка истории: что запущено, кем и когда. Шаг маршрута помечен родителем —
            # история показывает маршрут одной строкой, а не россыпью его шагов.
            RR.write_meta(run_cdir, {"kind": "step" if parent else "command", "id": run_id,
                                     "parent": parent, "title": (cmd + " " + " ".join(args)).strip(),
                                     "cmd": cmd, "args": args, "started": utc_stamp(),
                                     "queued_at": RR._iso(job.get("queued_at")),
                                     "active_started": RR._iso(job.get("active_started")),
                                     "queue_ms": max(0, int(round((
                                         float(job.get("active_started") or job["started"])
                                         - float(job.get("queued_at") or job["started"])) * 1000))),
                                     "who": who(project), "kit": kit_version(),
                                     "status": "running"})
            try:
                NO.start("job", project, run_id, run_cdir, cmd, parent)
            except Exception:  # noqa: BLE001 — снимок сети не имеет права ломать запуск
                pass
            # Python буферизует stdout, когда на том конце не терминал: длинная команда
            # (синк на семьсот страниц, прогон агента) молчала минутами, а потом
            # вываливала всё разом. Человек в это время не знает, работает она или висит.
            # Заодно вычищаем Malloc*-переменные отладчика: их предупреждения врезаются
            # в строку прогресса и читаются как ошибка движка.
            # Папка прогона — команде: рядом с её `console.log` движок пишет журнал сбоев
            # (`failures.jsonl`) — что не вышло, на чём и весь ход вызова модели.
            env = child_env(project, PYTHONUNBUFFERED="1", AURORA_RUN_DIR=run_cdir)
            if parent:
                # Шаг маршрута или цепочки доводит работу до конца: без бюджета по времени,
                # вызов модели не сдаётся по сроку и обрыву (`agent_core.persist_mode`).
                env["AURORA_PERSIST"] = "1"
            if net_policy:
                # Политика прогона без связи: процесс шага (вызов модели, синк) узнаёт, ждать ли ему восстановления.
                env["AURORA_NET_POLICY"] = net_policy
            mark_running(job["id"], cmd, project, True)
            if net_wait and not net_wait_for(job, project, cmd):
                job["rc"] = -15              # ожидание прервано: команда не запускалась, как прерванный процесс
                return
            # Скрипт взят из кита, потому что у проекта нет движка или он неполный: молчать об этом
            # нельзя — прогон идёт не тем, что лежит в проекте. Что исполняется, не меняется.
            note = "\n".join(x for x in (engine_fallback_note(project, row["script"], path),
                                         job_path_hint(project, cmd, parent)) if x)
            if note:
                with JOBS_LOCK:
                    for one in note.split("\n"):
                        job_push(job, one)
                if run_log is not None:
                    try:
                        run_log.write(note + "\n")
                        run_log.flush()
                    except OSError:
                        pass
            argv = [python_executable(), path, *args]
            with JOBS_LOCK:
                if job["cancel"].is_set():   # Не запускать процесс после принятой остановки.
                    job["rc"] = -15
                    return
                p = subprocess.Popen(argv, cwd=project, env=env,
                                     stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                     text=True, encoding="utf-8", errors="replace", bufsize=1)
                job["proc"] = p
            for line in p.stdout:
                with JOBS_LOCK:
                    job_push(job, line.rstrip("\n"))
                    job["last_out"] = time.time()      # пульс шага — для сторожа (`watchdog`)
                if run_log is not None:
                    try:
                        run_log.write(line)
                        run_log.flush()
                    except OSError:
                        pass
            p.wait()
            job["rc"] = p.returncode
        except Exception as e:
            # Причина — и на экран, и в архив: код 2 без единой строки не разобрать.
            note = f"cockpit: команда не запустилась — {type(e).__name__}: {e}"
            with JOBS_LOCK:
                job_push(job, note)
            if run_log is not None:
                try:
                    run_log.write(note + "\n" + traceback.format_exc())
                except OSError:
                    pass
            job["rc"] = 2       # команда не отработала вовсе — это не «нашла, что чинить»
        finally:
            if run_log is not None:
                try:
                    run_log.close()
                except OSError:
                    pass
            job["finished"] = time.time()
            try:
                mark_running(job["id"], cmd, project, False)
                net_summary = {}
                try:
                    net_data = NO.finish("job", project, run_id, run_dir, cmd, parent,
                                         started=job["started"])
                    net_summary = net_data.get("summary") or {}
                except Exception:  # noqa: BLE001
                    pass
                meta = RR.read_meta(os.path.join(runs_dir(project), run_id))
                if meta:
                    active_started = float(job.get("active_started") or job.get("started") or
                                           job.get("queued_at") or time.time())
                    queued = float(job.get("queued_at") or active_started)
                    queue_ms = max(0, int(round((active_started - queued) * 1000)))
                    wall_seconds = max(0, int(round(job["finished"] - queued)))
                    paused_ms = max(0, int(job.get("paused_ms") or 0))
                    paused_service_ms = max(0, int(job.get("paused_service_ms") or paused_ms))
                    meta.update(status="done", rc=job["rc"], finished=utc_stamp(),
                                seconds=wall_seconds, active_started=RR._iso(active_started),
                                queue_ms=queue_ms, paused_ms=paused_ms)
                    if net_summary:
                        meta["net"] = net_summary
                    meta["timing"] = T.legacy_timing(
                        max(0.0, job["finished"] - queued), net_summary,
                                                     queue_ms=queue_ms,
                                                     service_ms=(
                                                         int(job.get("net_wait_ms") or 0)
                                                         + paused_service_ms or None))
                    RR.write_meta(os.path.join(runs_dir(project), run_id), meta)
                    # Полный `timing.jsonl` задания читает владелец прогона: сводка из
                    # памяти теряет ранние спаны после 5000. Ошибка замера не меняет итог.
                    try:
                        T.record_run(project, run_id, run_dir, kind="job", task=cmd)
                    except Exception:  # noqa: BLE001
                        pass
                write_runlog(project, cmd, job["rc"], (cmd + " " + " ".join(args)).strip(),
                             int(job["finished"] - job["started"]),
                             timing=meta.get("timing") if meta else None)
                if run_log is not None:
                    trim_runs(project)
            finally:
                # `run_job` ждёт этот флаг и сразу читает meta: итог должен быть уже на диске.
                with JOBS_LOCK:
                    job["state"] = "stopped" if job["cancel"].is_set() else "done"
                    job["done"] = True
                TASKS.release(job_id)

    def launch():
        threading.Thread(target=worker, daemon=True).start()

    def _net_jobs():
        with JOBS_LOCK:
            return [dict(j) for j in JOBS.values()]

    def _net_routes():
        with ROUTES_LOCK:
            return [dict(r) for r in ROUTES.values()]

    def _net_long(job_view, snap):
        if job_view.get("route"):
            route = job_view["route"]
            run = route.get("run") if isinstance(route, dict) else None
            if run is not None and hasattr(run, "say") and not getattr(run, "done_flag", False):
                try:
                    run.say("note", NO.line(snap))
                except Exception:  # noqa: BLE001
                    pass
            return
        with JOBS_LOCK:
            actual = JOBS.get(str(job_view.get("id") or ""))
            if actual is not None and not actual.get("done"):
                RR.job_push(actual, NO.line(snap))

    try:
        NO.ensure_started(_net_jobs, _net_routes, _net_long)
    except Exception:  # noqa: BLE001 — наблюдатель не имеет права ломать запуск
        pass
    task = TS.make_task(job_id, project, cmd, args, parent=parent, start=launch)
    state = TASKS.submit(task)
    with JOBS_LOCK:
        if not job["done"] and job["state"] == "queued":
            job["state"] = state
            if state == "queued":
                job["queue_reason"] = task.conflict
                job_push(job, f"⏳ ждёт ресурс: {task.conflict or 'очередь'}")
    return job_id


def mark_interrupted_jobs() -> int:
    """Задачи, которые шли в момент перезапуска панели, помечаются в своём архиве.

    Процесс не подхватываем: продолжить чужой процесс нельзя. Но история не должна
    выглядеть так, будто задача исчезла без причины.
    """
    store = TASKS.store_path()
    if not store:
        return 0
    done = 0
    for row in TS.TaskScheduler.read_active(store):
        spec = row.get("spec") if isinstance(row, dict) else None
        if not isinstance(spec, dict):
            continue
        project = str(spec.get("project") or "")
        run_id = str(spec.get("run_id") or "")
        if not project or not run_id:
            continue
        base = os.path.join(runs_dir(project), run_id)
        meta = RR.read_meta(base)
        if not meta:
            meta = {"kind": "command", "id": run_id,
                    "title": (str(spec.get("cmd") or "") + " " +
                              " ".join(str(a) for a in spec.get("args") or [])).strip(),
                    "cmd": str(spec.get("cmd") or ""), "args": list(spec.get("args") or []),
                    "started": utc_stamp(), "who": who(project), "kit": kit_version()}
        meta.update(status="interrupted", finished=utc_stamp(),
                    note="панель перезапущена, задача прервана")
        try:
            os.makedirs(base, exist_ok=True)
            RR.write_meta(base, meta)
            with open(os.path.join(base, "console.log"), "a", encoding="utf-8") as f:
                f.write("■ Панель перезапущена, задача прервана. Повторите запуск вручную.\n")
            done += 1
        except OSError:
            continue
    try:
        TS.TaskScheduler.clear_active(store)
    except OSError:
        pass
    return done


def restore_queued_jobs() -> list[str]:
    """Поднять очередь, пережившую перезапуск панели. Шаги маршрутов не восстанавливаем:
    их родитель уже закрыт, а сам маршрут продолжается своим состоянием."""
    store = TASKS.store_path()
    if not store:
        return []
    mark_interrupted_jobs()
    out = []
    for row in TS.TaskScheduler.read_store(store):
        spec = row.get("spec") if isinstance(row, dict) else None
        if not isinstance(spec, dict) or spec.get("parent"):
            continue
        project = str(spec.get("project") or "")
        cmd = str(spec.get("cmd") or "")
        if not project or not cmd or not os.path.isdir(project):
            continue
        try:
            out.append(start_job(project, cmd, [str(a) for a in spec.get("args") or []]))
        except (OSError, ValueError):
            continue
    return out


# --------------------------------------------------------------------- сервер

# Панель показывает чужое: зеркала Confluence и сайтов, отчёты с именами людей из Jira. Всё,
# что там попадёт в разметку, не должно стать кодом в origin панели: у этого origin токен
# сессии, а токен даёт запуск команд. Поэтому у страницы своя политика — скрипты только свои
# и один встроенный с одноразовым `nonce` (атрибутов-обработчиков и `javascript:` нет), без
# плагинов, без `<base>`, без вставки в чужую рамку. Стили оставлены встроенными: их держат
# атрибуты `style=` и сам редактор, а исполнять они ничего не могут.
PAGE_CSP = ("default-src 'self'; script-src 'self' 'nonce-{nonce}'{hashes}; "
            "style-src 'self' 'unsafe-inline'; img-src 'self' data: blob:; "
            "font-src 'self' data:; connect-src 'self'; worker-src 'self' blob:; "
            "object-src 'none'; base-uri 'none'; form-action 'self'; frame-ancestors 'none'")
# Редактор сам вставляет в страницу встроенный скрипт со значками панели: читает `icons/ant.js`
# запросом и кладёт текст в `<script>` (nonce у него, конечно, нет). Разрешаем ровно этот
# текст по хэшу, а не встроенные скрипты вообще; хэш считается с файла, а не вшит —
# обновление вендора ничего не ломает.
VENDOR_INLINE_SCRIPTS = ("vditor/dist/js/icons/ant.js",)


@functools.lru_cache(maxsize=1)
def page_csp_hashes() -> str:
    """Хэши встроенных скриптов вендора для `script-src`: ` 'sha256-…'` на каждый файл."""
    out = ""
    for rel in VENDOR_INLINE_SCRIPTS:
        full = inside(VENDOR_DIR, rel)
        if full and os.path.isfile(full):
            with open(full, "rb") as f:
                out += " 'sha256-%s'" % base64.b64encode(hashlib.sha256(f.read()).digest()).decode()
    return out


# Отчёт — самостоятельный документ чужой сборки. Он отдаётся в песочнице без своего origin
# (нет `allow-same-origin`): токена в хранилище и куках у него нет. Сеть закрыта целиком
# (`connect-src 'none'`, картинки только из самой страницы), чтобы скрипт отчёта не мог
# дёрнуть API панели; единственный разрешённый внешний скрипт — график с публичного CDN,
# как и было (в закрытом контуре его кладут рядом, см. шаблон отчёта).
REPORT_CSP = ("sandbox allow-scripts allow-downloads; default-src 'none'; "
              "script-src 'unsafe-inline' https://cdn.jsdelivr.net; style-src 'unsafe-inline'; "
              "img-src data: blob:; font-src data:; connect-src 'none'; form-action 'none'; "
              "base-uri 'none'; frame-ancestors 'none'")
# Правки вендоренного кода при отдаче (сам файл в репозитории остаётся как пришёл от
# автора): редактор рисует mermaid с `securityLevel:"loose"` и этого не настраивает — в
# этом режиме `click A href "javascript:…"` в чужой схеме исполняется по клику, а итоговый
# SVG не чистится. Включаем `strict`: ссылки чистятся, вызов функций по имени выключен.
# Тест следит, что подменяемая строка в файле есть: сменился вендор — правка пересматривается.
VENDOR_PATCHES = {
    "vditor/dist/index.min.js": ((b'securityLevel:"loose"', b'securityLevel:"strict"'),),
}


# --- вход в панель: одноразовый код → токен, билеты на ссылки
# Токен сессии даёт запуск команд, поэтому его нельзя ни вшивать в страницу, которую отдают
# любому, кто достучался до порта (общий сервер, терминальный Windows), ни носить в адресе
# (история браузера, `argv` программы «открыть», Referer). В адресе — код: живёт две минуты,
# расходуется первым обменом. Ссылкам, которые открывает сам браузер (отчёт в новой вкладке),
# заголовок приложить нечем — им выдаётся билет на один адрес и одно открытие.
LAUNCH_TTL = 120
LINK_TTL = 60
LINK_PATHS = ("/api/report/file",)
MAX_BODY = 10 * 1024 * 1024
_AUTH_LOCK = threading.Lock()
_LAUNCH_CODES: dict = {}            # код -> когда истекает (monotonic)
_LINK_TICKETS: dict = {}            # билет -> (когда истекает, адрес, на который выдан)

# Пределы выпуска и вращения токенов: 5/мин на пользователя и 10/мин на адрес. Счёт
# ведёт панель, поэтому прямой запрос к API не обходит предел (контракт 10.6).
TOKEN_RATE_SCOPES = {
    "create": ("tokens:create:user", "tokens:create:ip"),
    "rotate": ("tokens:rotate:user", "tokens:rotate:ip"),
}
TOKEN_LIMITER = G.RateLimiter({
    "tokens:create:user": (5, 60),
    "tokens:create:ip": (10, 60),
    "tokens:rotate:user": (5, 60),
    "tokens:rotate:ip": (10, 60),
})


def _tokens_env_path() -> str:
    return (os.environ.get("AURORA_MCP_TOKENS_FILE") or "").strip()


def _tokens_kit():
    """Кит для реестра: тестовый env главнее настоящего кита, путь к нему даёт env."""
    return None if _tokens_env_path() else KIT


def _token_audit_path() -> str:
    env = _tokens_env_path()
    if env:
        return os.path.join(os.path.dirname(os.path.abspath(env)), "audit", "mcp-tokens.jsonl")
    return os.path.join(KIT, "local", "audit", "mcp-tokens.jsonl")


def _token_audit(action: str, *, ctx=None, record=None, error: str = "") -> None:
    """Строка аудита токенов: только событие и идентификаторы, без секрета и хэша."""
    row = {"tool": "mcp_tokens", "result": action, "error": str(error)[:300]}
    if ctx is not None:
        row.update(actor=ctx.kind, client=ctx.client_ip, token_id=ctx.token_id,
                   scope=",".join(sorted(ctx.scopes or ())), vpn=ctx.vpn)
    if isinstance(record, dict):
        row.update(token_id=record.get("id", ""), kind=record.get("kind", ""),
                   user=record.get("user", ""), project=list(record.get("projects") or []))
    try:
        G.audit_write(_token_audit_path(), row)
    except OSError:
        pass                        # аудит не имеет права сорвать выпуск токена


def _auth_prune(store: dict) -> None:
    now = time.monotonic()
    for k in [k for k, v in store.items() if (v if isinstance(v, float) else v[0]) < now]:
        store.pop(k, None)
    while len(store) > 200:         # выдают только вошедшие; предел — от забывчивой страницы
        store.pop(next(iter(store)), None)


def issue_launch_code() -> str:
    """Код для входа в панель: `/?c=<код>`. Расходуется первым обменом на токен."""
    code = secrets.token_urlsafe(18)
    with _AUTH_LOCK:
        _auth_prune(_LAUNCH_CODES)
        _LAUNCH_CODES[code] = time.monotonic() + LAUNCH_TTL
    return code


def take_launch_code(code: str) -> bool:
    with _AUTH_LOCK:
        _auth_prune(_LAUNCH_CODES)
        return _LAUNCH_CODES.pop(str(code or ""), None) is not None


def link_path_ok(path: str) -> bool:
    """Билет выдаётся только на чтение файла отчёта: остальным адресам заголовка достаточно."""
    u = urlparse(path)
    return (u.path in LINK_PATHS and not u.fragment and path.startswith("/")
            and not path.startswith("//") and "c" not in parse_qs(u.query))


def _link_key(path: str) -> tuple:
    """Адрес без билета в каноническом виде: путь и параметры запроса, а не строка. Браузер
    нормализует адрес (апостроф в запросе уходит как `%27`, а страница отправила его как есть),
    и сравнение строк отказывало бы в открытии отчёта, чей путь содержит такой знак."""
    u = urlparse(path)
    return (u.path, tuple(sorted((k, v) for k, v in parse_qsl(u.query, keep_blank_values=True)
                                 if k != "c")))


def issue_link(path: str) -> str:
    """Адрес с билетом: `<путь>&c=<билет>`; «» — этот путь билетом открывать нельзя."""
    if not link_path_ok(path):
        return ""
    ticket = secrets.token_urlsafe(18)
    with _AUTH_LOCK:
        _auth_prune(_LINK_TICKETS)
        _LINK_TICKETS[ticket] = (time.monotonic() + LINK_TTL, _link_key(path))
    return path + ("&" if "?" in path else "?") + "c=" + ticket


def take_link(full_path: str, ticket: str) -> bool:
    """Билет подходит, если выдан на этот самый адрес (без `c=`) и ещё не истёк."""
    key = _link_key(full_path)
    with _AUTH_LOCK:
        _auth_prune(_LINK_TICKETS)
        row = _LINK_TICKETS.pop(str(ticket or ""), None)
    return row is not None and row[1] == key


def _split_hostport(value: str):
    """`localhost:8787` -> (`localhost`, `8787`); `[::1]:8787` -> (`[::1]`, `8787`)."""
    value = value.strip().lower()
    if value.startswith("[") and "]" in value:
        end = value.index("]") + 1
        return value[:end], value[end:].lstrip(":")
    host, _, port = value.partition(":")
    return host, port


def _origin_matches_host(origin: str, host_header: str) -> bool:
    """Origin страницы — петлевой адрес с тем же портом, что в Host запроса."""
    origin = origin.strip().lower()
    if not origin.startswith("http://"):
        return False
    o_host, o_port = _split_hostport(origin[len("http://"):])
    _h_host, h_port = _split_hostport(host_header)
    return o_host in ("127.0.0.1", "localhost", "[::1]") and o_port == h_port


# ── 0021 v18: локальные признаки клиентов (read-only, только macOS) ──────────
# Ручной поиск шести известных признаков в двух закреплённых папках. Это подсказка,
# а не доказательство установки, отсутствия, подлинности или исполнимости: сканер
# ничего не запускает и не открывает найденные объекты, только читает имена и типы.
INVENTORY_ANCHOR = "/"
INVENTORY_TARGETS = (
    b"/api/harness-inventory/v1",
    b"/api/harness-inventory/v1?lang=en",
)
INVENTORY_IDS = (
    ("chatgpt-desktop", ("Applications",), "ChatGPT.app", "dir"),
    ("codex", ("usr", "local", "bin"), "codex", "file"),
    ("pi", ("usr", "local", "bin"), "pi", "file"),
    ("opencode", ("usr", "local", "bin"), "opencode", "file"),
    ("oh-my-pi", ("usr", "local", "bin"), "omp", "file"),
    ("deepseek-harness", ("usr", "local", "bin"), "dsh", "file"),
)
INVENTORY_OPEN_MAX = 5       # якорь и четыре фиксированных компонента
INVENTORY_NEXT_MAX = 512     # начатых next() на корень
INVENTORY_META_MAX = 6       # отдельных metadata-проверок совпадений
INVENTORY_EDGE_MAX = 8       # четыре сверки до и четыре после
_INVENTORY_SLOT = threading.Lock()


def _inventory_capable() -> bool:
    """Только macOS со всеми нужными fd-возможностями stdlib (ADR-073/RFC 0020 §3)."""
    try:
        return (sys.platform == "darwin"
                and os.open in os.supports_dir_fd
                and os.stat in os.supports_dir_fd
                and os.stat in os.supports_follow_symlinks
                and os.scandir in os.supports_fd
                and all(hasattr(os, name) for name in
                        ("O_DIRECTORY", "O_NOFOLLOW", "O_CLOEXEC")))
    except AttributeError:
        return False


# Возможности платформы не меняются на ходу; фиксируем их до возможных подмен в тестах.
_INVENTORY_SUPPORTED = _inventory_capable()


def _inventory_supported() -> bool:
    return _INVENTORY_SUPPORTED


def _inventory_flags() -> int:
    return os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC


def _inventory_open(component: str, parent_fd: int, budget: dict) -> tuple:
    """Открыть ровно один компонент от удерживаемого fd; вернуть (fd, (dev, ino))."""
    fd = os.open(component, _inventory_flags(), dir_fd=parent_fd)
    budget["fstats"] += 1
    try:
        st = os.fstat(fd)
        if not stat.S_ISDIR(st.st_mode):
            raise OSError("linked object is not a directory")
    except BaseException:
        try:
            os.close(fd)
        except OSError:
            pass
        raise
    return fd, (st.st_dev, st.st_ino)


def _inventory_edge_ok(component: str, parent_fd: int, ident: tuple) -> bool:
    """Именованное ребро всё ещё ведёт на тот же закреплённый каталог."""
    try:
        st = os.stat(component, dir_fd=parent_fd, follow_symlinks=False)
    except (OSError, ValueError):
        return False
    return stat.S_ISDIR(st.st_mode) and (st.st_dev, st.st_ino) == ident


def _inventory_type_ok(st: os.stat_result, kind: str) -> bool:
    return stat.S_ISDIR(st.st_mode) if kind == "dir" else stat.S_ISREG(st.st_mode)


def _inventory_branch(anchor_fd: int, components: tuple, items: list, budget: dict) -> dict:
    """Один корень: цепочка по одному компоненту, сверки, один scandir по leaf-fd."""
    result = {item[0]: "unknown" for item in items}
    fds: list = []
    edges: list = []
    failed = False
    try:
        parent = anchor_fd
        for component in components:
            if budget["opens"] >= INVENTORY_OPEN_MAX:
                failed = True
                break
            budget["opens"] += 1
            try:
                fd, ident = _inventory_open(component, parent, budget)
            except (OSError, ValueError):
                failed = True
                break
            fds.append(fd)
            edges.append((component, parent, fd, ident))
            parent = fd
        if not failed:
            for component, parent_fd, _fd, ident in edges:
                if budget["edges"] >= INVENTORY_EDGE_MAX:
                    failed = True
                    break
                budget["edges"] += 1
                if not _inventory_edge_ok(component, parent_fd, ident):
                    failed = True
                    break
        found: set = set()
        per_id_unknown: set = set()
        seen: set = set()
        duplicates: set = set()
        if not failed:
            it = None
            eof = False
            try:
                it = os.scandir(fds[-1])
                for _ in range(INVENTORY_NEXT_MAX):
                    budget["next"] += 1
                    try:
                        entry = next(it)
                    except StopIteration:
                        eof = True
                        break
                    except OSError:
                        failed = True
                        break
                    item = next((x for x in items if x[2] == entry.name), None)
                    if item is None:
                        continue            # посторонние имена не сохраняем и не stat'им
                    if entry.name in seen:
                        duplicates.add(item[0])     # дубликат не даёт повторного stat
                        continue
                    seen.add(entry.name)
                    if budget["meta"] >= INVENTORY_META_MAX:
                        per_id_unknown.add(item[0])
                        continue
                    budget["meta"] += 1
                    try:
                        st = os.stat(entry.name, dir_fd=fds[-1], follow_symlinks=False)
                    except (OSError, ValueError):
                        per_id_unknown.add(item[0])
                        continue
                    if not _inventory_type_ok(st, item[3]):
                        per_id_unknown.add(item[0])  # ссылка, битая ссылка, не тот тип
                        continue
                    found.add(item[0])
                else:
                    failed = True                  # 512 записей без EOF: 513-й next нет
            except (OSError, ValueError):
                failed = True
            finally:
                if it is not None:
                    try:
                        it.close()                 # одна логическая попытка cleanup
                    except Exception:              # noqa: BLE001 — наблюдаемый сбой cleanup
                        failed = True
            if not eof:
                failed = True
        if not failed:
            for component, parent_fd, _fd, ident in edges:
                if budget["edges"] >= INVENTORY_EDGE_MAX:
                    failed = True
                    break
                budget["edges"] += 1
                if not _inventory_edge_ok(component, parent_fd, ident):
                    failed = True
                    break
        if not failed:
            for item in items:
                if item[0] in per_id_unknown or item[0] in duplicates:
                    result[item[0]] = "unknown"
                elif item[0] in found:
                    result[item[0]] = "found"
                else:
                    result[item[0]] = "not_found"
    finally:
        close_error = False
        for fd in reversed(fds):
            try:
                os.close(fd)
            except OSError:
                close_error = True
        if close_error:
            result = {item[0]: "unknown" for item in items}
    return result


def _inventory_scan(anchor: str | None = None) -> dict:
    """Один допущенный скан: общий якорь, две независимые ветви, без второго прохода."""
    ids = [item[0] for item in INVENTORY_IDS]
    result = {item: "unknown" for item in ids}
    if not _inventory_supported():
        return result
    anchor = INVENTORY_ANCHOR if anchor is None else anchor
    budget = {"opens": 0, "fstats": 0, "edges": 0, "meta": 0, "next": 0}
    fd = None
    anchor_failed = False
    try:
        if budget["opens"] >= INVENTORY_OPEN_MAX:
            anchor_failed = True
        else:
            budget["opens"] += 1
            try:
                fd = os.open(anchor, _inventory_flags())
                budget["fstats"] += 1
                st = os.fstat(fd)
                if not stat.S_ISDIR(st.st_mode):
                    anchor_failed = True
            except (OSError, ValueError):
                anchor_failed = True
        if not anchor_failed:
            apps = [item for item in INVENTORY_IDS if item[1] == ("Applications",)]
            bins = [item for item in INVENTORY_IDS if item[1] == ("usr", "local", "bin")]
            result.update(_inventory_branch(fd, ("Applications",), apps, budget))
            result.update(_inventory_branch(fd, ("usr", "local", "bin"), bins, budget))
    finally:
        if fd is not None:
            try:
                os.close(fd)
            except OSError:
                anchor_failed = True
    if anchor_failed:
        return {item: "unknown" for item in ids}
    return result


def _inventory_states() -> dict:
    """Состояния шести признаков: слот неблокирующий, не-macOS не делает файлового скана."""
    ids = [item[0] for item in INVENTORY_IDS]
    unknown = {item: "unknown" for item in ids}
    if not _inventory_supported():
        return unknown
    if not _INVENTORY_SLOT.acquire(blocking=False):
        return unknown
    try:
        return _inventory_scan()
    except Exception:  # noqa: BLE001 — ответ остаётся шестью unknown, а не 500
        return unknown
    finally:
        _INVENTORY_SLOT.release()


def _inventory_raw_target(handler) -> bytes | None:
    """Второй token уже прочитанной стартовой строки, как у BaseHTTPRequestHandler.parse_request."""
    raw = getattr(handler, "raw_requestline", b"") or b""
    try:
        line = raw.decode("iso-8859-1").rstrip("\r\n")
    except (AttributeError, UnicodeError):
        return None
    words = line.split()
    if len(words) < 3:
        return None
    try:
        return words[1].encode("iso-8859-1")
    except UnicodeEncodeError:
        return None


class Handler(BaseHTTPRequestHandler):
    server_version = "AuroraCockpit"

    def log_message(self, fmt, *args):
        pass

    # --- защита: только localhost, только со своим токеном
    def host_ok(self) -> bool:
        """Запрос пришёл на петлевой адрес. Иначе чужая страница, чьё имя перенаправили на
        127.0.0.1 (DNS rebinding), прочла бы ответы панели от имени владельца."""
        host = (self.headers.get("Host") or "").strip()
        host = host[:host.index("]") + 1] if host.startswith("[") and "]" in host \
            else host.split(":")[0]
        if host in ("127.0.0.1", "localhost", "[::1]"):
            return True
        self.send_json({"error": "панель отвечает только на 127.0.0.1"}, 403)
        return False

    def need_project(self, project: str) -> bool:
        """Проект входит в права токена и существует. Отказ уже отправлен клиенту."""
        try:
            G.require_project(getattr(self, "auth", None), project)
        except G.AuthError as e:
            self.send_json({"error": e.message, "code": e.code}, e.status)
            return False
        return self._known(project)

    def visible(self, names) -> list:
        """Имена проектов, видимые текущему токену."""
        return G.visible_projects(getattr(self, "auth", None), names)

    def guarded(self, query: dict) -> bool:
        self.auth = None
        if not self.host_ok():
            return False
        # Вендоренная статика — без токена. Не послабление: браузер грузит `<script src>`
        # и `<link href>` сам, а сама библиотека тянет своё (lute, mermaid, KaTeX, язык)
        # по путям, которые мы не подписываем. Токен защищает данные проекта; здесь их
        # нет — это чужой код, тот же самый у всех, и петлевой интерфейс уже проверен.
        if self.path.startswith("/vendor/"):
            return True
        # Файлы раздела — по той же причине. Раздел грузится модулем ES и тянет свои
        # соседние файлы сам (`import "./routes.js"`), а относительный импорт уходит без
        # запроса-строки: подписать его нечем. Данных проекта в этих файлах нет — это наш
        # код, одинаковый у всех; всё, что отдаёт данные, остаётся под токеном.
        if self.path.startswith("/modules/"):
            return True
        if not self.fetch_ok():
            return False
        peer = self.client_address[0] if getattr(self, "client_address", None) else ""
        tok = self.headers.get("X-Aurora-Token", "")
        authz = self.headers.get("Authorization", "")
        bearer = authz[7:].strip() if authz.lower().startswith("bearer ") else ""
        if tok or bearer:
            ctx = G.authenticate(self.headers, peer, session_token=TOKEN, kit=_tokens_kit())
            if ctx is not None:
                self.auth = ctx
                if ctx.kind != "session":
                    if not G.remote_allowed(ctx, self.command, self.path):
                        _token_audit("denied", ctx=ctx, error="endpoint")
                        self.send_json({"error": "этот путь доступен только сессии панели",
                                        "code": "endpoint"}, 403)
                        return False
                    scope = G.endpoint_scope(self.command, self.path)
                    if scope and not G.scope_ok(ctx, scope):
                        _token_audit("denied", ctx=ctx, error="scope")
                        self.send_json({"error": f"токену не хватает права {scope}",
                                        "code": "scope"}, 403)
                        return False
                return True
            # Значение вида `aur_*` — это предъявленный, но негодный токен: 401, а не
            # «сессия закончилась» (контракт 10.7, правило 6). Старые значения без
            # префикса сохраняют прежний текст панели, чтобы открытая вкладка понимала,
            # что делать.
            if bearer or str(tok).startswith(("aur_kn_", "aur_rm_")):
                self.send_json({"error": "токен не подошёл: истёк, отозван или выдан другим китом",
                                "code": "token"}, 401)
                return False
        # Ссылка, которую браузер открывает сам (отчёт в новой вкладке): заголовок ей
        # приложить нечем, у неё билет на этот адрес и одно открытие.
        u = urlparse(self.path)
        ticket = (query.get("c") or [""])[0]
        if (ticket and self.command == "GET" and u.path in LINK_PATHS
                and take_link(self.path, ticket)):
            self.auth = G.session_context(self.headers, peer, kit=_tokens_kit())
            return True
        # Прежняя страница после «Обновить кит» опрашивает `/api/ping?t=<токен>`, пока панель
        # не поднимется. Токен при перезапуске из панели тот же; отвечаем только версией и
        # готовностью (данных проекта нет), иначе она по таймауту сообщает, что панель не
        # поднялась, хотя та работает. Для остальных путей токен в адресе по-прежнему не принимается.
        old_t = (query.get("t") or [""])[0]
        if (old_t and self.command == "GET" and u.path == "/api/ping"
                and secrets.compare_digest(old_t.encode("utf-8"), TOKEN.encode("utf-8"))):
            self.auth = G.session_context(self.headers, peer, kit=_tokens_kit())
            return True
        # Вкладка отчёта: билет расходуется первым открытием, и F5, «Назад» или восстановление
        # вкладок повторяют адрес с уже потраченным `c=`. Совет «откройте отчёт ещё раз» — только
        # тут; без билета (старая вкладка с `?t=`, скрипт) ответ про токен и сессию, как у всех.
        if ticket and self.command == "GET" and u.path in LINK_PATHS:
            self.send_json({"error": "ссылка на отчёт одноразовая — откройте отчёт из раздела "
                            "«Отчёты» ещё раз", "code": "link"}, 403)
        elif "t" in query:
            self.send_json({"error": "токен в адресе (?t=) больше не принимается — обновите "
                            "страницу (F5); скрипту — передавайте заголовок X-Aurora-Token",
                            "code": "session"}, 403)
        elif tok:
            self.send_json({"error": "сессия панели закончилась (панель запущена заново) — "
                            "обновите страницу (F5) или откройте адрес из консоли",
                            "code": "session"}, 403)
        else:
            self.send_json({"error": "нет токена сессии — откройте адрес из консоли",
                            "code": "session"}, 403)
        return False

    def fetch_ok(self) -> bool:
        """Запрос сделала страница самой панели, а не чужая. Токен в заголовке чужой странице
        недоступен, но проверка источника — второй рубеж: он не зависит от того, не утёк ли
        токен, и закрывает запросы, которые браузер шлёт сам (формы, `<img>`, `text/plain`)."""
        site = (self.headers.get("Sec-Fetch-Site") or "").lower()
        origin = self.headers.get("Origin")
        # Порт берём из заголовка Host, а не у сервера: при пробросе порта (`ssh -L 9000:…`)
        # страница открыта на другом порту, и Origin у неё соответственно другой. Имя хоста
        # уже ограничено петлёй в `host_ok`; чужая страница на соседнем порту петли
        # (Origin `localhost:3000` при Host `localhost:8787`) по-прежнему отклоняется.
        own = origin is not None and _origin_matches_host(origin, self.headers.get("Host") or "")
        # `none` — человек сам открыл адрес (ссылка, закладка): чужая страница так не умеет.
        if (site and site not in ("same-origin", "none")) or (origin is not None and not own):
            self.send_json({"error": "запрос пришёл не со страницы панели", "code": "origin"}, 403)
            return False
        return True

    def send_safety_headers(self, csp: str = "", frame: bool = False):
        """Заголовки, без которых браузер вправе угадать тип ответа и встроить его в чужую рамку."""
        self.send_header("X-Content-Type-Options", "nosniff")
        # Код входа живёт в адресе страницы: уходить дальше в Referer он не должен.
        self.send_header("Referrer-Policy", "no-referrer")
        # Ответы панели не встраиваются чужой страницей (`<img>`, `<script>` с другого origin).
        self.send_header("Cross-Origin-Resource-Policy", "same-origin")
        if frame:
            self.send_header("X-Frame-Options", "DENY")
        if csp:
            self.send_header("Content-Security-Policy", csp)

    def send_json(self, payload, code: int = 200, headers: dict | None = None):
        # Язык просит страница (`?lang=en`, в том числе у POST): сообщения об ошибках и отказах
        # переводятся здесь, в одной точке, а не в каждом из сотни мест, где они рождаются.
        lang = request_lang(parse_qs(urlparse(self.path).query))
        if lang != DEFAULT_LANG:
            payload = translate_payload(payload, lang)
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        for key, value in (headers or {}).items():
            self.send_header(str(key), str(value))
        self.send_safety_headers()
        self.end_headers()
        self.wfile.write(body)

    def send_mcp(self, payload):
        """Ответ MCP-обработчика: служебные `_status` и `_retry` в JSON не уходят."""
        if not isinstance(payload, dict):
            return self.send_json(payload)
        status = int(payload.pop("_status", 200) or 200)
        retry = int(payload.pop("_retry", 0) or 0)
        self.send_json(payload, status, {"Retry-After": str(retry)} if retry else None)

    def send_bytes(self, body: bytes, content_type: str, filename: str, disposition: str = "") -> None:
        """Файл для скачивания: архив диагностики не JSON и не проходит через перевод.

        `disposition` — готовая строка `Content-Disposition`, когда имя не влезает в latin-1
        (кириллица в имени документа): заголовок HTTP разрешает только эту кодировку.
        """
        self.send_response(200)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Content-Disposition", disposition or f'attachment; filename="{filename}"')
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_safety_headers()
        self.end_headers()
        self.wfile.write(body)

    # Копия файла проекта для карточки: `.docx` и `.md` — своими типами, остальное — байтами.
    DOWNLOAD_TYPES = {".docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
                      ".md": "text/markdown; charset=utf-8"}

    def send_file_download(self, project: str, rel: str) -> None:
        """«Сохранить копию…» из карточки: только локальная сессия, только внутри проекта.

        Служебные файлы и секреты не отдаются даже по ссылке с обычным именем
        (`why_service_real`). Имя в `Content-Disposition` очищено от кавычек и переводов
        строк: это чужой текст, а заголовок — не место для перевода строки.
        """
        if getattr(self, "auth", None) is not None and self.auth.kind != "session":
            self.send_json({"error": "файл доступен только панели", "code": "session"}, 403)
            return
        full = inside(project, rel)
        if not full or not os.path.isfile(full):
            self.send_json({"error": "файл не найден в этом проекте"}, 404)
            return
        svc = why_service_real(project, rel, full)
        if svc:
            self.send_json({"error": svc, "service": True}, 403)
            return
        size = os.path.getsize(full)
        if size > DOWNLOAD_LIMIT:
            self.send_json({"error": "файл больше 50 МБ — сохраните его системным приложением"}, 413)
            return
        try:
            with open(full, "rb") as f:
                body = f.read()
        except OSError:
            self.send_json({"error": "файл не читается"}, 500)
            return
        name = re.sub(r'["\r\n\\\x00-\x1f]', "", os.path.basename(norm_rel(rel))).strip() or "file"
        # Заголовок HTTP кодируется latin-1: кириллическое имя едет в `filename*` (RFC 6266),
        # а в `filename` остаётся безопасная замена — иначе ответ падает на отправке.
        plain = name.encode("latin-1", "replace").decode("latin-1")
        disposition = f'attachment; filename="{plain}"'
        if plain != name:
            disposition += "; filename*=UTF-8''" + quote(name, safe="")
        kind = self.DOWNLOAD_TYPES.get(os.path.splitext(full)[1].lower(), "application/octet-stream")
        self.send_bytes(body, kind, name, disposition)

    # Типы известны заранее: раздаём только то, из чего состоит собранная библиотека.
    # Списком, а не через mimetypes: угадывание типа по расширению на чужом дереве —
    # лишняя степень свободы там, где она не нужна.
    STATIC_TYPES = {".js": "text/javascript", ".css": "text/css", ".map": "application/json",
                    ".woff": "font/woff", ".woff2": "font/woff2", ".ttf": "font/ttf",
                    ".svg": "image/svg+xml", ".png": "image/png", ".json": "application/json",
                    ".wasm": "application/wasm"}

    def send_module(self, rel: str):
        """Разметка, скрипт и строки модуля. Свой код, но путь проверяем как у чужого."""
        mod, _, tail = rel.partition("/")
        full = module_file(mod, tail) if tail else ""
        if not full:
            self.send_error(404)
            return
        with open(full, "rb") as f:
            body = f.read()
        ext = os.path.splitext(full)[1].lower()
        self.send_response(200)
        self.send_header("Content-Type", MODULE_FILES[ext] + "; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        # Модуль — наш код и меняется вместе с китом: кэшировать его нельзя, иначе
        # после обновления человек получит старый раздел и новое ядро.
        self.send_header("Cache-Control", "no-store")
        self.send_safety_headers()
        self.end_headers()
        self.wfile.write(body)

    def send_static(self, base: str, rel: str):
        """Файл из вендоренной папки. Путь проверяем так же, как файлы проекта."""
        full = inside(base, rel)
        ext = os.path.splitext(full)[1].lower() if full else ""
        if not full or not os.path.isfile(full) or ext not in self.STATIC_TYPES:
            self.send_error(404)
            return
        with open(full, "rb") as f:
            body = f.read()
        for was, now in VENDOR_PATCHES.get(os.path.relpath(full, os.path.realpath(base)).replace("\\", "/"), ()):
            body = body.replace(was, now)
        self.send_response(200)
        self.send_header("Content-Type", self.STATIC_TYPES[ext] + "; charset=utf-8"
                         if ext in (".js", ".css", ".json", ".svg") else self.STATIC_TYPES[ext])
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "max-age=86400")
        self.send_safety_headers()
        self.end_headers()
        self.wfile.write(body)

    # --- токены MCP: только локальная сессия панели, без удалённого администратора
    def _token_session_only(self) -> bool:
        ctx = getattr(self, "auth", None)
        if ctx is None or ctx.kind != "session":
            _token_audit("denied", ctx=ctx, error="endpoint")
            self.send_json({"error": "управление токенами доступно только сессии панели",
                            "code": "endpoint"}, 403)
            return False
        return True

    def _token_rate_ok(self, action: str) -> bool:
        ctx = getattr(self, "auth", None)
        pair = TOKEN_RATE_SCOPES[action]
        who = (ctx.user or "session", ctx.client_ip or "")
        for scope, subject in ((pair[0], who[0]), (pair[1], who[1])):
            allowed, retry = TOKEN_LIMITER.allow((scope, ctx.token_id, subject, action))
            if not allowed:
                self.send_json({"error": "слишком часто — повторите позже",
                                "code": "rate_limited"}, 429,
                               {"Retry-After": str(retry)})
                return False
        return True

    def _token_fail(self, error: Exception) -> None:
        if isinstance(error, MT.TokenError):
            self.send_json({"error": error.message, "code": error.code}, error.status)
        elif isinstance(error, RuntimeError):
            self.send_json({"error": str(error), "code": "internal"}, 500)
        else:
            self.send_json({"error": "реестр токенов недоступен", "code": "internal"}, 500)

    def _tokens_get(self, query: dict) -> None:
        if not self._token_session_only():
            return
        kind = (query.get("kind") or [""])[0]
        try:
            self.send_json({"tokens": MT.list_tokens(kind or None, kit=_tokens_kit())})
        except Exception as e:                  # noqa: BLE001 — отказ уходит кодом контракта
            self._token_fail(e)

    def _tokens_post(self, action: str, payload: dict) -> None:
        if not self._token_session_only():
            return
        if action in ("create", "rotate") and not self._token_rate_ok(action):
            return
        try:
            if action == "create":
                result = MT.new_token(payload.get("kind"), payload.get("name"),
                                      payload.get("user", ""), payload.get("scopes"),
                                      payload.get("projects"), payload.get("expires_days"),
                                      kit=_tokens_kit())
                _token_audit("created", ctx=self.auth, record=result.get("record"))
            elif action == "rotate":
                result = MT.rotate(str(payload.get("id") or ""), kit=_tokens_kit())
                _token_audit("rotated", ctx=self.auth, record=result.get("record"))
            elif action == "revoke":
                result = MT.revoke(str(payload.get("id") or ""), kit=_tokens_kit())
                _token_audit("revoked", ctx=self.auth, record=result.get("record"))
            elif action == "rename":
                result = MT.rename(str(payload.get("id") or ""), payload.get("name"),
                                   kit=_tokens_kit())
                _token_audit("renamed", ctx=self.auth, record=result.get("record"))
            else:
                self.send_json({"error": "неизвестное действие с токеном",
                                "code": "bad_request"}, 400)
                return
            self.send_json(result)
        except Exception as e:                  # noqa: BLE001 — отказ уходит кодом контракта
            self._token_fail(e)

    def do_GET(self):
        u = urlparse(self.path)
        q = parse_qs(u.query)
        if u.path in ("/", "/index.html"):
            if not self.host_ok():
                return
            html = ui_source()
            if not html:
                html = "<h1>cockpit/ui/index.html не найден</h1>"
            nonce = secrets.token_urlsafe(18)
            # Встроенный скрипт страницы — единственный; ему и выдаём одноразовый nonce.
            html = html.replace("<script>", f'<script nonce="{nonce}">')
            # Токена в странице нет: она его выменивает на код из адреса (`/?c=`), см. panel.js.
            # Русский каталог уезжает вместе со страницей, а не отдельным запросом.
            # Пока за ним ходили по сети, панель зависела от него до первой отрисовки:
            # сервер не ответил — и вместо надписей человек видит имена ключей, а то и
            # пустые экраны. Язык по умолчанию не имеет права зависеть от сети.
            # «<» в JSON уходит как \u003c: строка с `</script>` иначе закрывает встроенный
            # скрипт посреди каталога и дописывает свой.
            html = html.replace('"__AURORA_I18N__"', json.dumps(
                i18n_catalogue(DEFAULT_LANG).get("strings") or {},
                ensure_ascii=False).replace("<", "\\u003c"))
            body = html.encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_safety_headers(PAGE_CSP.format(nonce=nonce, hashes=page_csp_hashes()), frame=True)
            self.send_header("Content-Length", str(len(body)))
            # Страница собирается заново на каждый запрос (nonce, каталог строк) — её
            # кэширование делает обновление кита невидимым до очистки кэша браузера.
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)
            return
        if not self.guarded(q):
            return
        if u.path == "/api/harness-inventory/v1":
            # 0021 v18: только штатная сессия панели. Remote/knowledge сюда не проходят
            # даже если когда-нибудь окажутся в allowlist — проверка стоит после guard.
            if getattr(self, "auth", None) is None or self.auth.kind != "session":
                self.send_json({"error": "этот путь доступен только сессии панели",
                                "code": "endpoint"}, 403)
                return
            # Сырой request-target: dispatch уже выбрал маршрут по self.path, но допускаются
            # только два точных origin-form литерала. Никакого percent-декодирования.
            if _inventory_raw_target(self) not in INVENTORY_TARGETS:
                self.send_json({"error": "недопустимый request-target",
                                "code": "inventory_bad_target"}, 400)
                return
            states = _inventory_states()
            self.send_json({"schema": 1, "clients": [
                {"id": item[0], "state": states[item[0]]} for item in INVENTORY_IDS]})
            return
        if u.path == "/api/ping":
            # По этому ответу второй запуск узнаёт свою же панель, а не чужую программу.
            # `ready` — реестр собран: по нему страница ждёт перезапуска. `/api/state` для
            # этого не годится — он сам собирает реестр и висит, пока не соберёт.
            self.send_json({"app": "aurora-cockpit", "kit": kit_version(),
                            "pid": os.getpid(), "ready": registry_ready()})
        elif u.path == "/api/state" and (q.get("part") or [""])[0] == "extra":
            # Вторая половина состояния — реестр команд и окружение. Реестр после обновления
            # кита собирается полминуты (`--help` полусотни скриптов), и пока он был внутри
            # общего ответа, Мостик всё это время стоял пустым.
            self.send_json({"env": localized_environment(environment(), request_lang(q)),
                            "commands": localized_commands(registry(), request_lang(q)),
                            "commands_total": registry_total()})
        elif u.path == "/api/state":
            projects = find_projects(self.server.roots)
            if getattr(self, "auth", None) is not None and self.auth.kind != "session":
                allowed = set(self.visible([p["path"] for p in projects]))
                projects = [p for p in projects if p["path"] in allowed]
            else:
                self.server.storage_projects = frozenset(p["path"] for p in projects)
            # Опрос отметок Мостика идёт по этому списку: обход папок стоит полсекунды,
            # а отметки спрашивают каждые пять.
            self.server.seen_projects = [p["path"] for p in projects]
            for p in projects:
                p["activity"] = project_activity(p["path"])
            core = (q.get("part") or [""])[0] == "core"
            self.send_json({
                # Репозиторий, ОС и Python — для формы обращения на GitHub (1.169.0): то, что
                # панель знает наверняка и что можно отдать в открытый репозиторий.
                "kit": {"version": kit_version(), "path": KIT, **issue_facts()},
                # `stale_process` живёт ВНУТРИ `ui`: панель читает его как `ui.stale_process`,
                # и пока он лежал рядом, предупреждение не срабатывало ни разу. Случай
                # ровно тот, ради которого оно заведено: разметка отдаётся с диска
                # свежая, а процесс отвечает старым кодом — новые кнопки есть, а API под
                # ними нет, и человек ищет поломку в себе.
                "ui": {"version": ui_version(),
                       "behind": ui_version() != kit_version(),
                       "stale_process": os.path.getmtime(os.path.abspath(__file__)) > STARTED},
                "projects": projects,
                # Тревоги вызова модели красной полосой поверх любого раздела: Pydantic AI выбран, а
                # вызовы идут мимо него (1.161.0), и нет связи с бэкендом — это разные полосы (область
                # в каждой строке). Опрашивается и отдельно, раз в 20 с.
                "adapter_alarm": adapter_alarm(),
                # Единая конфигурация Python: источник, база, effective_python и результат
                # перепроверки. Панель по ней решает, показывать ли блокирующий экран выбора.
                "runtime": runtime_state(),
                # Что панель сняла на старте: брошенные процессы прежней — один раз тостом.
                "reaped": {"at": STARTED, "items": REAPED},
                # пасхалка «Разработка» открывается только там, где есть что разрабатывать
                "dev_available": kit_is_source(),
                # `part=core` — без реестра и окружения: их панель спрашивает следом.
                # Ответ целиком несёт реестр и окружение: `extra` — чтобы плитки Мостика после
                # такого ответа показывали числа, а не ждали второй половины, которая не придёт.
                **({} if core else {
                    "env": localized_environment(environment(), request_lang(q)),
                    "commands": localized_commands(registry(), request_lang(q)),
                    "commands_total": registry_total(), "extra": True}),
            })
        elif u.path == "/api/health":
            project = q.get("project", [""])[0]
            if not self.need_project(project):
                return
            self.send_json(health(project, request_lang(q), (q.get("part") or [""])[0],
                                  fresh=bool((q.get("fresh") or [""])[0])))
        elif u.path == "/api/git/head":
            # Точка, от которой итог маршрута посчитает изменения базы.
            project = q.get("project", [""])[0]
            if not self._known(project):
                return
            self.send_json({"head": RS.git_head(project)})
        elif u.path == "/api/config":
            project = q.get("project", [""])[0]
            if not self._known(project):
                return
            cfg_text = read_text(os.path.join(project, "aurora.config.yaml"))
            # Полный seed с query живёт только в `.aurora/cache/web_seeds.json`;
            # странице, ответам и логам достаётся `scheme://host/path`.
            self.send_json({"text": AS.redact_config_text(cfg_text), "path": "aurora.config.yaml",
                            "values": config_values(cfg_text)})
        elif u.path == "/api/paths":
            project = q.get("project", [""])[0]
            if not self._known(project):
                return
            self.send_json(path_findings(project))
        elif u.path == "/api/extras":
            self.send_json(localized_extras(extras_state(fresh=bool(q.get("fresh"))),
                                            request_lang(q)))
        elif u.path == "/api/install/access":
            # «Установка»: для кого проверено и поднимаются ли надстройки так, как в прогоне выбранного
            # проекта (`install_access`). Запуск адаптера — секунды: ответ из памяти, `fresh` — заново.
            project = (q.get("project") or [""])[0]
            if project and not self._known(project):
                return
            self.send_json(install_access(project, fresh=bool(q.get("fresh"))))
        elif u.path == "/api/bots":
            project = (q.get("project") or [""])[0]
            if not self._known(project):
                return
            self.send_json(bots_state(project))
        elif u.path == "/api/bots/file":
            project = (q.get("project") or [""])[0]
            if not self._known(project):
                return
            self.send_json(bot_file(project, (q.get("file") or [""])[0]))
        elif u.path == "/api/bots/coach":
            # Разговор о промпте бота — продолжается после перезапуска панели.
            project = (q.get("project") or [""])[0]
            if not self._known(project):
                return
            self.send_json(coach_state(project, (q.get("file") or [""])[0]))
        elif u.path == "/api/gitmods":
            self.send_json(gitmods_state(fresh=bool(q.get("fresh"))))
        elif u.path == "/api/harness":
            # Ассистенты машины и MCP Авроры в них. Версии спрашиваются у самих команд
            # (`--version`) — секунды, поэтому только по кнопке «Найти».
            self.send_json(harness_state(versions=bool(q.get("versions"))))
        elif u.path == "/api/gitsync":
            project = (q.get("project") or [""])[0]
            if not self._known(project):
                return
            self.send_json(gitsync_state(project))
        elif u.path == "/api/code":
            # Раздел «Код»: реестр репозиториев и состояние клонов; сеть не трогается.
            project = (q.get("project") or [""])[0]
            if not self._known(project):
                return
            self.send_json(code_state(project, request_lang(q)))
        elif u.path == "/api/code/index":
            # Индекс кода: что построено и сколько сущностей; только чтение.
            project = (q.get("project") or [""])[0]
            if not self._known(project):
                return
            self.send_json(code_index_state(project))
        elif u.path == "/api/code/find":
            # Поиск по индексу кода: модель и сеть не нужны.
            project = (q.get("project") or [""])[0]
            if not self._known(project):
                return
            try:
                limit = max(1, min(200, int((q.get("limit") or ["30"])[0])))
            except ValueError:
                limit = 30
            self.send_json(code_find_state(project, (q.get("q") or [""])[0],
                                           (q.get("kind") or [""])[0], limit))
        elif u.path == "/api/code/artifacts":
            # Виды артефактов по коду: паспорт, шаблон, промпт, папка; только чтение.
            project = (q.get("project") or [""])[0]
            if not self._known(project):
                return
            self.send_json(code_artifacts_state(project, request_lang(q)))
        elif u.path == "/api/code/pack":
            # Пакет требований истории: источники, критерии, связи и пробелы; только чтение.
            project = (q.get("project") or [""])[0]
            if not self._known(project):
                return
            self.send_json(code_pack_state(project, (q.get("story") or [""])[0], request_lang(q)))
        elif u.path == "/api/env":
            # «Проверить снова» на странице «Установка»: без перезапуска панели.
            self.send_json({"env": localized_environment(environment(fresh=bool(q.get("fresh"))),
                                                         request_lang(q))})
        elif u.path == "/api/runtime":
            # Состояние единой конфигурации Python и найденные интерпретаторы. `fresh=1` —
            # обойти все кандидаты заново: это дорого (запуск каждого), поэтому по кнопке.
            project = (q.get("project") or [""])[0]
            self.send_json(runtime_state(include_candidates=bool(q.get("fresh")),
                                         force=bool(q.get("fresh")),
                                         project=project if project and self._known(project) else ""))
        elif u.path == "/api/mcp/tokens":
            self._tokens_get(q)
        elif u.path == "/api/mcp/tokens/last-used":
            if not self._token_session_only():
                return
            token_id = (q.get("id") or [""])[0]
            try:
                self.send_json(MT.last_used(token_id, kit=_tokens_kit()))
            except Exception as e:              # noqa: BLE001 — отказ уходит кодом контракта
                self._token_fail(e)
        elif u.path == "/api/mcp/kit":
            # Серверы машины: значения секретов заменены маской — см. `mcp_mask`.
            self.send_json(mcp_kit_state(self.auth))
        elif u.path == "/api/mcp/confirmations":
            # Очередь подтверждений: только сессия панели, удалённый токен сюда не ходит.
            self.send_json(mcp_confirmations())
        elif u.path == "/api/mcp/probe":
            # Работают ли серверы кита: каждый запускается как в прогоне и называет свои
            # инструменты. Запуск — только POST (см. `do_POST`): GET ничего не исполняет.
            self.send_json({"error": "проверка запускает серверы — только запросом POST"}, 405)
        elif u.path == "/api/runlog":
            # Журнал запусков — своим маршрутом. Он читается мгновенно, а ехал внутри
            # `/api/health`, который зовёт несколько команд и занимает секунды: на живом
            # проекте девять. Всё это время вкладка «Консоль» показывала «выберите
            # проект» при выбранном проекте, и это читалось как «журнал потерян».
            project = (q.get("project") or [""])[0]
            self.send_json({"runs": read_runlog(project)}
                           if project and self._known(project)
                           else {"error": "проект не выбран"})
        elif u.path == "/api/run/logs":
            # Хронология архивов прогонов (каждый прогон — папка в `.aurora/runs`).
            project = q.get("project", [""])[0]
            if not self.need_project(project):
                return
            self.send_json({"archive": run_archive(project, limit=RUNS_SHOW)}
                         if project else {"archive": []})

        elif u.path == "/api/run/file":
            # Полный вывод прошлого прогона из архива `.aurora/runs`. В отличие от
            # `/api/job` он читается из файла, а не из памяти: живой прогон идёт своим
            # буфером, архив — этим, и раскрытие старого не трогает текущий вывод.
            project = q.get("project", [""])[0]
            run_id = (q.get("run") or [""])[0]
            if not self.need_project(project):
                return
            self.send_json(read_run_console(project, run_id))
        elif u.path == "/api/run/errors":
            # Ошибки прогона для удалённого MCP: только тексты ошибок, без промптов,
            # тел запросов и полных логов. Файл читает панель на сервере.
            project = (q.get("project") or [""])[0]
            run_id = (q.get("run") or [""])[0]
            if not project:
                self.send_json({"error": "проект не выбран", "code": "invalid_project"}, 400)
                return
            check = getattr(self, "need_project", None) or self._known
            if not check(project):
                return
            try:
                limit = max(1, min(100, int((q.get("limit") or ["50"])[0] or 50)))
            except ValueError:
                limit = 50
            payload = read_run_errors(project, run_id, limit)
            self.send_json(payload, 404 if payload.get("code") == "not_found" else 200)
        elif u.path == "/api/run/steps":
            # События шагов маршрута из архивного events.jsonl — то, что маршрут POST`ил по
            # ходу. Кнопка «Продолжить маршрут» читает их, чтобы не повторять нецикличные
            # шаги, уже завершившиеся успехом. Файла нет (другой проект, старый прогон) —
            # возвращаем пустой список: продолжение тогда равно честному полному повтору.
            project = q.get("project", [""])[0]
            run_id = (q.get("run") or [""])[0]
            if not self.need_project(project):
                return
            # id рождается на клиенте и держит путь до файла — пропускаем только безопасное.
            if not run_id or "/" in run_id or run_id.startswith(".."):
                self.send_json({"error": "недопустимый id прогона"}, 400)
                return
            events = []
            try:
                path = os.path.join(runs_dir(project),
                                   os.path.basename(run_id), "events.jsonl")
                with open(path, encoding="utf-8", errors="replace") as f:
                    for line in f:
                        line = line.strip()
                        if not line:
                            continue
                        try:
                            events.append(json.loads(line))
                        except ValueError:
                            continue    # битая строка — не повод ронять остальное чтение
            except OSError:
                pass                   # события ещё не писались: продолжение = полный повтор
            self.send_json({"steps": events})
        elif u.path == "/api/route/state":
            # Последний остановленный маршрут — «Продолжить маршрут» после перезапуска
            # вкладки/процесса. Путь фиксирован внутри проекта; из запроса берём только проект,
            # выбранный из списка известных, — каких-либо компонентов пути извне здесь нет.
            project = q.get("project", [""])[0]
            if not self._known(project):
                return
            self.send_json({"state": read_route_state(project)})
        elif u.path == "/api/metrics":
            try:
                days = int((q.get("days") or ["7"])[0])
            except ValueError:
                days = 7
            self.send_json(metrics_state(find_projects(self.server.roots), days))
        elif u.path == "/api/usage":
            try:
                self.send_json(usage_state(find_projects(self.server.roots), q))
            except ValueError as e:
                self.send_json({"error": str(e), "code": "bad_request"}, 400)
        elif u.path == "/api/report":
            project = q.get("project", [""])[0]
            if not self.need_project(project):
                return
            self.send_json(report_state(project))
        elif u.path == "/api/report/file":
            # Собранный отчёт — обычный самодостаточный HTML: отдаём его как есть, чтобы
            # открывался вкладкой рядом с панелью. Путь берём из состояния, а не из
            # запроса: иначе параметром можно было бы вытащить любой файл проекта.
            project = q.get("project", [""])[0]
            if not self._known(project):
                return
            wanted = q.get("id", ["analyst"])[0]
            stamp = (q.get("stamp") or [""])[0]
            if stamp:
                # Старая версия из истории: путь берём из списка сохранённого, а не из
                # запроса — иначе именем версии можно вытащить любой файл проекта.
                old_path = report_version_path(project, wanted, stamp)
                if not old_path:
                    self.send_json({"error": "такой версии отчёта нет"}, 404)
                    return
                body = read_text(old_path, limit=64_000_000).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_safety_headers(REPORT_CSP, frame=True)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return
            row = next((r for r in report_state(project).get("reports", [])
                        if r["id"] == wanted), None)
            if not row or not row["output"]["exists"]:
                self.send_json({"error": "отчёт ещё не собран"}, 404)
                return
            body = read_text(os.path.join(project, row["output"]["path"]),
                             limit=64_000_000).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_safety_headers(REPORT_CSP, frame=True)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        elif u.path == "/api/roots":
            self.send_json({"roots": [norm(r) for r in self.server.roots],
                            "file": ROOTS_FILE})
        elif u.path == "/api/hidden":
            self.send_json(hidden_state())
        elif u.path == "/api/card":
            project = (q.get("project") or [""])[0]
            self.send_json(card_text(project, (q.get("path") or [""])[0])
                           if project and self._known(project) else {"error": "проект не выбран"})
        elif u.path == "/api/agent/ping":
            # Живая проверка связи — по кнопке, а не на каждое открытие дашборда:
            # это сетевой запрос к каждому бэкенду, и вкладка открывалась бы секундами
            # ради числа, которое меняется раз в неделю.
            project = q.get("project", [""])[0]
            if project and not self._known(project):
                return
            rc, out = run_capture(project or KIT, "agent_core.py", ["--ping"], timeout=180)
            self.send_json(ping_state(project or KIT, out, rc))
        elif u.path == "/api/context/suggest":
            # Подсказки поля задачи: `@` — файлы и папки проекта и MCP-серверы, `/` — навыки.
            project = q.get("project", [""])[0]
            if not self._known(project):
                return
            import agent_core as AG
            import request_context as RC
            names = sorted((AG.mcp_config(project, kit=KIT, with_aurora=bool(project)).get("mcpServers") or {}))
            self.send_json({"items": RC.suggest(project, q.get("q", [""])[0], names, kit=KIT)})
        elif u.path == "/api/artifacts":
            # Что уже создано по типу: список файлов из его папки. Публиковать выбирают
            # из готового, а не набирают путь руками — иначе первая же опечатка уходит
            # в Confluence чужой страницей.
            project = q.get("project", [""])[0]
            if not self.need_project(project):
                return
            self.send_json({"files": artifact_files(project, q.get("kind", [""])[0])})
        elif u.path == "/api/kinds/example":
            # Пример пути вида для формы: куда ляжет страница последнего документа вида (значения формы — из запроса).
            project = (q.get("project") or [""])[0]
            if not project or not self._known(project):
                self.send_json({"error": "проект не выбран"}, 400)
                return
            self.send_json(kinds_example(project, (q.get("kind") or [""])[0],
                                         {k: (q.get(k) or [""])[0] for k in ("publish_url", "publish_path",
                                                                              "publish_title", "out") if k in q}))
        elif u.path == "/api/kinds":
            project = (q.get("project") or [""])[0]
            if not project:
                self.send_json({"error": "проект не выбран"}, 400)
                return
            if not self.need_project(project):
                return
            # `mcp` — серверы, из которых форма вида выбирает поле `mcp` (окно «Выбрать MCP…»).
            payload = dict(localized_kinds(kinds_read(project), request_lang(q)), mcp=kinds_mcp(project))
            # Word-статусы — локальное состояние файлов; удалённому MCP их не отдаём.
            self.send_json(kinds_for_client(payload, getattr(self, "auth", None)))
        elif u.path in ("/api/docx/reference", "/api/docx/reference/status",
                        "/api/docx/script", "/api/docx/script/status"):
            # Word-статусы только для страницы панели: remote_allowed не знает этих путей.
            project = (q.get("project") or [""])[0]
            kind = (q.get("kind") or [""])[0].strip()
            if not project:
                self.send_json({"error": "проект не выбран"}, 400)
                return
            if not self.need_project(project):
                return
            rec = (AG_KINDS.read_kinds(project) or {}).get(kind)
            if not rec:
                self.send_json({"error": "вид не найден"}, 404)
                return
            try:
                if u.path.startswith("/api/docx/reference"):
                    self.send_json({"ok": True, "reference": _word_reference_state(project, kind, rec)})
                else:
                    self.send_json({"ok": True, "script": _word_script_state(project, kind, rec)})
            except Exception as exc:  # noqa: BLE001 — страница получает причину, а не оборванный ответ
                self.send_json({"error": f"Word-состояние не прочитано: {type(exc).__name__}", "failed": True}, 500)
        elif u.path == "/api/cards":
            # Типы карточек проекта: реестр, инструкция выбора типа, каталог. Сводка по базе (`stats=1`) читает все
            # карточки, поэтому приходит отдельным запросом — страница настроек не ждёт её.
            project = (q.get("project") or [""])[0]
            if not project:
                self.send_json({"error": "проект не выбран"}, 400)
            elif self._known(project):         # неизвестный проект `_known` уже отшил своим ответом
                try:
                    res = cards_state(project, request_lang(q), (q.get("stats") or [""])[0] == "1")
                except Exception as e:  # noqa: BLE001 — страница получает отказ с причиной, а не оборванное соединение
                    res = {"error": f"запрос к типам карточек не выполнен: {type(e).__name__}", "failed": True}
                self.send_json(res, cards_status(res))
        elif u.path == "/api/ask/threads":
            project = (q.get("project") or [""])[0]
            self.send_json(ask_threads(project) if project and self._known(project)
                           else {"error": "проект не выбран"})
        elif u.path == "/api/ask/thread":
            project = (q.get("project") or [""])[0]
            self.send_json(ask_thread(project, (q.get("id") or [""])[0])
                           if project and self._known(project)
                           else {"error": "проект не выбран"})
        elif u.path == "/api/ask/state":
            project = (q.get("project") or [""])[0]
            if not project or not self._known(project):
                return
            self.send_json(ask_pipeline_state(project, (q.get("id") or [""])[0]))
        elif u.path == "/api/raptor":
            project = (q.get("project") or [""])[0]
            self.send_json(raptor_state(project) if project and self._known(project)
                           else {"error": "проект не выбран"})
        elif u.path == "/api/make/runs":
            project = (q.get("project") or [""])[0]
            if not project or not self._known(project):
                return
            self.send_json(make_runs_state(project))
        elif u.path == "/api/make/state":
            project = (q.get("project") or [""])[0]
            if not project or not self._known(project):
                return
            self.send_json(make_pipeline_state(project, (q.get("sid") or [""])[0]))
        elif u.path == "/api/agent":
            # Настройка агента одна на кит, но `project` приносит имена MCP-серверов
            # проекта: чужой проект через этот параметр не читается.
            project = q.get("project", [""])[0]
            if project and not self.need_project(project):
                return
            self.send_json(agent_state(project))
        elif u.path == "/api/models":
            self.send_json(models_state(find_projects(self.server.roots)))
        elif u.path == "/api/net/state":
            project = (q.get("project") or [""])[0]
            if project and getattr(self, "auth", None) is not None \
                    and self.auth.kind != "session":
                if not self.need_project(project):
                    return
                self.send_json(net_state(project))
            else:
                self.send_json(net_state(self._quiet_project(project)))
        elif u.path == "/api/net/access":
            project = (q.get("project") or [""])[0]
            if not self._known(project):
                return
            self.send_json(net_access(project, request_lang(q)))
        elif u.path == "/api/ingest/settings":
            project = (q.get("project") or [""])[0]
            if not self._known(project):
                return
            self.send_json(ingest_settings(project))
        elif u.path == "/api/connectors/roles":
            project = (q.get("project") or [""])[0]
            if not self._known(project):
                return
            self.send_json(connector_roles(project, request_lang(q)))
        elif u.path == "/api/task/options":
            project = (q.get("project") or [""])[0]
            if not self._known(project):
                return
            self.send_json(task_options(project, q))
        elif u.path == "/api/publish/tree":
            # Дочерние страницы вики для окна выбора места публикации; `parent` — спуск внутрь выбранной папки.
            project = (q.get("project") or [""])[0]
            if not self._known(project):
                return
            self.send_json(publish_tree(project, (q.get("path") or [""])[0],
                                        (q.get("parent") or [""])[0], (q.get("fresh") or [""])[0],
                                        (q.get("base") or [""])[0]))
        elif u.path == "/api/task/doc":
            project = (q.get("project") or [""])[0]
            if not self._known(project):
                return
            self.send_json(task_doc_state(project, q, request_lang(q)))
        elif u.path == "/api/net/commands":
            project = (q.get("project") or [""])[0]
            self.send_json(net_commands(self._quiet_project(project)))
        elif u.path == "/api/net/brief":
            project = (q.get("project") or [""])[0]
            self.send_json(net_brief(self._quiet_project(project)))
        elif u.path == "/api/llm/calls":
            # Где работают модели: каталог вызовов и живые цепочки ролей кита.
            self.send_json(llm_calls_state(request_lang(q)))
        elif u.path == "/api/agent/pydantic":
            project = (q.get("project") or [""])[0]
            self.send_json(pydantic_state(project if project and self._known(project) else ""))
        elif u.path == "/api/about":
            self.send_json(about())
        elif u.path == "/api/scenarios":
            self.send_json({"scenarios": scenarios_payload(request_lang(q), q.get("all", [""])[0] == "1")})
        elif u.path == "/api/route/live":
            rid = q.get("id", [""])[0]
            with ROUTES_LOCK:
                route = ROUTES.get(rid)
                route_project = str(route.get("project") or "") if route else ""
            if route_project and not self.need_project(route_project):
                return
            self.send_json(route_live(q.get("id", [""])[0],
                                      int((q.get("since") or ["0"])[0] or 0)))
        elif u.path == "/api/history":
            project = q.get("project", [""])[0]
            if not self.need_project(project):
                return
            self.send_json({"runs": history(project)})
        elif u.path == "/api/history/run":
            project = q.get("project", [""])[0]
            if not self.need_project(project):
                return
            self.send_json(history_run(project, q.get("id", [""])[0]))
        elif u.path == "/api/routes":
            project = q.get("project", [""])[0]
            if not self._known(project):
                return
            self.send_json({"routes": routes_live(project)})
        elif u.path == "/api/cron":
            # Расписание — свойство машины: проекты все, а не выбранный на Мостике.
            projects = [{"name": p["name"], "path": p["path"]}
                        for p in find_projects(self.server.roots)]
            if getattr(self, "auth", None) is not None and self.auth.kind != "session":
                allowed = set(self.visible([p["path"] for p in projects]))
                projects = [p for p in projects if p["path"] in allowed]
            st = scheduler().state(projects)
            st["projects"] = projects
            if getattr(self, "auth", None) is not None and self.auth.kind != "session":
                # Задание принадлежит проектам своих шагов; прогон и очередь — своим
                # заданиям. Задание без владельца проектному токену не показывается.
                tasks = [row for row in st.get("tasks") or []
                         if G.schedule_visible(self.auth, row)]
                visible_ids = {str(row.get("id") or "") for row in tasks}
                st["tasks"] = tasks
                st["runs"] = [row for row in st.get("runs") or []
                              if self._cron_run_visible(row)]
                st["current"] = (st.get("current")
                                 if self._cron_run_visible(st.get("current"))
                                 else None)
                st["queue"] = [tid for tid in st.get("queue") or []
                               if str(tid) in visible_ids]
            # Боты проектов — для шага «бот» цепочки: проект → его боты (1.163.0).
            st["bots"] = {p["path"]: bots_brief(p["path"]) for p in st["projects"]}
            # Cron запускает, а не показывает: ему нужны все маршруты, профиль их лишь прячет.
            st["routes"] = [{"id": r["id"], "title": r["title"], "group": r["group"]}
                            for r in localized_scenarios(all_scenarios(), request_lang(q))]
            self.send_json(st)
        elif u.path == "/api/cron/live":
            # Поток идущей цепочки для Консоли — со строки `since` (1.167.0).
            got = scheduler().live(int((q.get("since") or ["0"])[0] or 0))
            got["pulse"] = cron_pulse()     # жив ли шаг, который идёт в цепочке (1.170.0)
            self.send_json(got)
        elif u.path == "/api/live":
            # Всё, что идёт на машине: маршруты, команды, цепочка — по всем проектам.
            live = live_now()
            if getattr(self, "auth", None) is not None and self.auth.kind != "session":
                live["routes"] = [r for r in live.get("routes") or []
                                  if G.project_ok(self.auth, r.get("project", ""))]
                live["jobs"] = [j for j in live.get("jobs") or []
                                if G.project_ok(self.auth, j.get("project", ""))]
                for key in ("active", "queued"):
                    live.setdefault("tasks", {})[key] = [
                        t for t in (live.get("tasks") or {}).get(key) or []
                        if G.project_ok(self.auth, t.get("project", ""))]
                current = getattr(scheduler(), "current", None)
                if not G.schedule_run_visible(self.auth, current):
                    live["cron"] = None
            self.send_json(live)
        elif u.path == "/api/threads":
            # Сколько потоков параллельной работы идёт и сколько выпало — кнопка в шапке.
            projects = None
            if getattr(self, "auth", None) is not None and self.auth.kind != "session":
                with JOBS_LOCK:
                    names = [j["project"] for j in JOBS.values() if not j.get("done")]
                projects = self.visible(names)
            self.send_json(threads_all(request_lang(q), projects=projects))
        elif u.path == "/api/cron/run":
            run_id = q.get("id", [""])[0]
            if not re.match(r"^[\w-]{1,64}$", run_id):
                self.send_json({"error": "недопустимый id прогона"}, 400)
                return
            run = CRON._read_json(CRON.run_path(run_id), {})
            self.send_json(run if run else {"error": "прогон не найден"}, 200 if run else 404)
        elif u.path == "/api/skins":
            rows = skins()
            # скин, не принятый проверкой, в список выбора не входит: причина — в `rejected`
            # (не `errors`: этот ключ перевод читает как список строк, а здесь записи `{id, error}`)
            self.send_json({"skins": localized_skins([r for r in rows if "error" not in r],
                                                     request_lang(q)),
                            "rejected": [r for r in rows if "error" in r]})
        elif u.path == "/api/modules":
            self.send_json({"modules": modules()})
        elif u.path == "/api/profiles":
            self.send_json(profiles_state(request_lang(q)))
        elif u.path.startswith("/modules/"):
            self.send_module(u.path[len("/modules/"):])
        elif u.path == "/api/skin":
            css = skin_css(q.get("id", [""])[0])
            body = css.encode("utf-8")
            self.send_response(200 if css else 404)
            self.send_header("Content-Type", "text/css; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        elif u.path == "/api/files/tree":
            project = (q.get("project") or [""])[0]
            self.send_json(file_tree(project) if project and self._known(project)
                           else {"error": "проект не выбран"})
        elif u.path == "/api/files/read":
            project = (q.get("project") or [""])[0]
            self.send_json(file_read(project, (q.get("path") or [""])[0])
                           if project and self._known(project)
                           else {"error": "проект не выбран"})
        elif u.path == "/api/files/lifecycle":
            # Карточка жизненного цикла — только локальной панели: удалённый токен получает 403
            # на границе HTTP (в `REMOTE_READ_PATHS` этого пути нет).
            if getattr(self, "auth", None) is not None and self.auth.kind != "session":
                self.send_json({"error": "карточка доступна только панели", "code": "session"}, 403)
                return
            project = (q.get("project") or [""])[0]
            if not project:
                self.send_json({"error": "проект не выбран"})
                return
            if not self._known(project):
                return
            res = lifecycle_read(project, (q.get("path") or [""])[0])
            self.send_json(res, LIFECYCLE_REFUSE.get(res.get("code", ""), 200) if res.get("error") else 200)
        elif u.path == "/api/files/download":
            # «Сохранить копию…» из карточки: двоичный файл проекта, тоже только локальной панели.
            if getattr(self, "auth", None) is not None and self.auth.kind != "session":
                self.send_json({"error": "файл доступен только панели", "code": "session"}, 403)
                return
            project = (q.get("project") or [""])[0]
            if not project:
                self.send_json({"error": "проект не выбран"})
                return
            if not self._known(project):
                return
            self.send_file_download(project, (q.get("path") or [""])[0])
        elif u.path == "/api/fs/list":
            # Окно выбора пути: один уровень папки проекта или машины, только имена (`fs_list`).
            scope = (q.get("scope") or ["project"])[0]
            project = (q.get("project") or [""])[0]
            if scope == "project" and not project:
                self.send_json({"error": "проект не выбран"}, 400)
                return
            if scope == "project" and not self._known(project):
                return
            res = fs_list(scope, project, (q.get("path") or [""])[0], (q.get("want") or ["any"])[0],
                          (q.get("hidden") or [""])[0] in ("1", "true"))
            self.send_json(res, FS_REFUSE.get(res.get("code", ""), 200) if res.get("error") else 200)
        elif u.path == "/api/agent/models":
            self.send_json(backend_models((q.get("n") or ["1"])[0]))
        elif u.path == "/api/graph":
            project = (q.get("project") or [""])[0]
            if (q.get("rebuild") or [""])[0]:
                # Пересчёт запускает обход базы — только POST (см. `do_POST`).
                self.send_json({"error": "пересчёт графа — только запросом POST"}, 405)
                return
            self.send_json(graph_state(project, False)
                           if project and self._known(project)
                           else {"error": "проект не выбран"})
        elif u.path == "/api/files/clean":
            project = (q.get("project") or [""])[0]
            self.send_json(clean_preview(project, (q.get("path") or [""])[0])
                           if project and self._known(project)
                           else {"error": "проект не выбран"})
        elif u.path == "/api/git":
            project = (q.get("project") or [""])[0]
            self.send_json(git_state(project) if project and self._known(project)
                           else {"error": "проект не выбран"})
        elif u.path == "/api/i18n":
            self.send_json(i18n_catalogue((q.get("lang") or [""])[0]))
        elif u.path.startswith("/vendor/"):
            self.send_static(VENDOR_DIR, u.path[len("/vendor/"):])
        elif u.path == "/api/kit/status":
            self.send_json(kit_update_status(fresh=(q.get("fresh") or [""])[0] == "1"))
        elif u.path == "/api/storage/migration":
            project = (q.get("project") or [""])[0]
            if self._known_storage_project(project):
                self.send_json(local_storage.status(project))
        elif u.path == "/api/doc":
            rel = os.path.normpath(q.get("path", [""])[0]).lstrip("/")
            if not any(rel == r or rel.startswith(r.rstrip("/") + "/") for r in DOC_ROOTS):
                self.send_json({"error": "этот файл панель не показывает"}, 403)
                return
            full = os.path.join(KIT, rel)
            if not os.path.isfile(full):
                self.send_json({"error": f"нет файла {rel}"}, 404)
                return
            self.send_json({"path": rel, "text": read_text(full)})
        elif u.path == "/api/adapter/alarm":
            self.send_json({"alarm": adapter_alarm()})
        elif u.path == "/api/activity":
            # Отметки на карточках Мостика: что идёт и что встало в каждом проекте.
            names = list(getattr(self.server, "seen_projects", []) or [])
            if getattr(self, "auth", None) is not None and self.auth.kind != "session":
                names = self.visible(names)
            self.send_json({"projects": {path: project_activity(path) for path in names}})
        elif u.path == "/api/jobs":
            # Что сейчас выполняется в этом проекте. Задание живёт в процессе панели, а
            # консоль — в открытой странице: перезагрузили её, и работающая команда
            # становится невидимой. Человек видит пустую консоль, решает, что всё
            # оборвалось, и запускает второй маршрут поверх первого.
            project = (q.get("project") or [""])[0]
            if project and not self._job_project(project):
                return
            allowed = None
            if not project and getattr(self, "auth", None) is not None \
                    and self.auth.kind != "session":
                with JOBS_LOCK:
                    running = [j["project"] for j in JOBS.values() if not j["done"]]
                allowed = set(self.visible(running))
            with JOBS_LOCK:
                live = [{"id": j["id"], "cmd": j["cmd"], "args": j["args"],
                         "started": j["started"], "lines": j.get("base", 0) + len(j["out"]),
                         "state": j.get("state", "running"), "parent": j.get("parent", ""),
                         "queue_reason": j.get("queue_reason", ""),
                         "paused": bool(j.get("paused")), "pause_why": j.get("pause_why", ""),
                         "paused_at": j.get("paused_at") or 0,
                         "resources": j.get("resources") or []}
                        for j in JOBS.values()
                        if not j["done"] and (not project or j["project"] == project)
                        and (allowed is None or j["project"] in allowed)]
            self.send_json({"jobs": sorted(live, key=lambda j: j["started"])})
        elif u.path == "/api/tasks":
            project = (q.get("project") or [""])[0]
            if project and not self.need_project(project):
                return
            snap = TASKS.snapshot(project or "")
            if not project and getattr(self, "auth", None) is not None \
                    and self.auth.kind != "session":
                for key in ("active", "queued"):
                    snap[key] = [t for t in snap.get(key) or []
                                 if G.project_ok(self.auth, t.get("project", ""))]
            self.send_json(snap)
        elif u.path == "/api/job":
            since = int(q.get("since", ["0"])[0])
            job_id = q.get("id", [""])[0]
            with JOBS_LOCK:
                job = JOBS.get(job_id)
                project = str(job.get("project") or "") if job else ""
            if not job:
                self.send_json({"error": "задание не найдено"}, 404)
                return
            if not self._job_project(project):
                return
            with JOBS_LOCK:
                job = JOBS.get(job_id)
                if not job:
                    self.send_json({"error": "задание не найдено"}, 404)
                    return
                lines, nxt = job_slice(job, since)
                reply = {"id": job["id"], "lines": lines, "next": nxt,
                         "done": job["done"], "rc": job["rc"], "cmd": job["cmd"],
                         "project": project, "args": job["args"], "state": job.get("state", ""),
                         "queue_reason": job.get("queue_reason", ""),
                         "paused": bool(job.get("paused")), "pause_why": job.get("pause_why", ""),
                         "paused_at": job.get("paused_at") or 0,
                         "resources": job.get("resources") or []}
            # Пульс — вне замка заданий: он читает файлы папки прогона.
            reply["pulse"] = None if reply["done"] else job_pulse(job)
            self.send_json(reply)
        else:
            self.send_json({"error": "неизвестный маршрут"}, 404)

    def read_json_body(self):
        """Тело запроса как объект; при отказе ответ уже отправлен, возвращается None.

        Только `application/json`: тело `text/plain` браузер шлёт чужой странице без
        предварительной проверки, и без этого условия оно прошло бы как JSON."""
        ctype = (self.headers.get("Content-Type") or "").split(";")[0].strip().lower()
        if ctype != "application/json":
            self.send_json({"error": "тело запроса должно быть JSON (Content-Type: "
                            "application/json)", "code": "bad_content_type"}, 415)
            return None
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            length = -1
        if length < 0 or length > MAX_BODY:
            self.send_json({"error": "слишком большой запрос", "code": "too_large"}, 413)
            return None
        try:
            payload = json.loads(self.rfile.read(length) or b"{}")
        except Exception:
            self.send_json({"error": "тело запроса не разобрано", "code": "bad_request"}, 400)
            return None
        return payload

    def do_POST(self):
        u = urlparse(self.path)
        q = parse_qs(u.query)
        if u.path == "/api/session":
            # Единственный маршрут без токена: здесь токен и выдаётся — за код из адреса.
            if not (self.host_ok() and self.fetch_ok()):
                return
            payload = self.read_json_body()
            if payload is None:
                return
            if take_launch_code(str(payload.get("code") or "") if isinstance(payload, dict) else ""):
                self.send_json({"token": TOKEN})
            else:
                self.send_json({"error": "код входа не подошёл: он живёт две минуты и "
                                "работает один раз — запустите `aurora.py cockpit` ещё раз",
                                "code": "session"}, 403)
            return
        if not self.guarded(q):
            return
        payload = self.read_json_body()
        if payload is None:
            return
        if not isinstance(payload, dict):
            self.send_json({"error": "тело запроса не разобрано", "code": "bad_request"}, 400)
            return
        if u.path == "/api/storage/migration/compare":
            project = payload.get("project")
            protocol = payload.get("protocol")
            if (not isinstance(project, str) or type(protocol) is not int or protocol != local_storage.PROTOCOL
                    or set(payload) != {"project", "protocol"}):
                self.send_json({"protocol": local_storage.PROTOCOL, "code": "bad_request",
                                "error": "для сверки укажите проект и версию протокола"}, 400)
            elif self._known_storage_project(project):
                self.send_json(local_storage.compare(project))
            return
        if u.path == "/api/launch":
            # Новый код для второго запуска `aurora.py cockpit`: панель уже работает, а
            # адрес прежнего запуска давно израсходован.
            self.send_json({"code": issue_launch_code()})
            return
        if u.path == "/api/link":
            # Билет на открытие отчёта в новой вкладке: ссылке заголовок не приложить.
            url = issue_link(str(payload.get("path") or ""))
            self.send_json({"url": url} if url else {"error": "для этого адреса билет не выдаётся"},
                           200 if url else 400)
            return
        if u.path == "/api/diagnostics":
            project = str(payload.get("project") or "")
            if project or (getattr(self, "auth", None) is not None
                           and self.auth.kind != "session"):
                if not self.need_project(project):
                    return
            job_id = str(payload.get("job_id") or "")
            run_id = str(payload.get("run_id") or "")
            with JOBS_LOCK:
                job = JOBS.get(job_id) if job_id else None
            if job:
                job_project = str(job.get("project") or "")
                # Номер задания приносит свой проект: он тоже проверяется, иначе
                # заявленный свой проект скрывал бы чтение чужого архива.
                if job_project and getattr(self, "auth", None) is not None \
                        and self.auth.kind != "session":
                    if not self.need_project(job_project):
                        return
                project = job_project or project
                run_id = run_id or str(job.get("run_id") or "")
            context = {
                "source": str(payload.get("source") or "panel"),
                "message": str(payload.get("message") or "")[:4000],
                "key": str(payload.get("key") or ""),
                "area": str(payload.get("area") or ""),
                "kind": str(payload.get("kind") or ""),
                "sub": str(payload.get("sub") or ""),
                "why": str(payload.get("why") or "")[:4000],
                "path": str(payload.get("path") or "")[:500],
                "view": str(payload.get("view") or "")[:80],
                "browser": str(payload.get("browser") or "")[:500],
                "job_id": job_id,
            }
            deep = bool(payload.get("deep")) or context["area"] == "adapter"
            try:
                import diagnostics as D
                filename, blob = D.build(project, context, run_id=run_id, deep=deep)
            except Exception as e:  # noqa: BLE001 — архив не должен ронять панель
                self.send_json({"error": "не удалось собрать диагностику",
                                "detail": f"{type(e).__name__}: {e}"[:300]}, 500)
                return
            self.send_bytes(blob, "application/zip", filename)
            return
        if u.path == "/api/adapter/alarm/forget":
            # «Скрыть» на полосе связи: снимает одну запись, а не выключает проверку.
            if not forget_link_alarm(str(payload.get("key") or "")):
                self.send_json({"error": "снять можно тревогу связи link:N, бота bot:* или агента agent:*"}, 400)
                return
            self.send_json({"alarm": adapter_alarm()})
            return
        if u.path == "/api/mcp/probe":
            # Запускает чужие серверы MCP — действие, а не чтение, поэтому не GET.
            import agent_core as AC
            self.send_json(AC.mcp_probe(""))
            return
        if u.path == "/api/graph":
            project = payload.get("project", "")
            if not self._known(project):
                return
            self.send_json(graph_state(project, bool(payload.get("rebuild"))))
            return
        if u.path == "/api/route/run":
            project = payload.get("project", "")
            if not self.need_project(project):
                return
            if (denied := _mcp_route_guard(self.auth, payload, project)):
                self.send_mcp(denied)
                return
            # Маршрут по проекту со старым движком не начинаем — тот же отказ, что у шага.
            if (gap := version_gap(project)):
                self.send_json({"error": f"Маршрут не начат: {gap}"}, 409)
                return
            # Проверка соединений: маршрут, которому не хватает связи, спрашивает человека (диалог страницы): запустить
            # только доступное, встать в очередь или отменить. Выбор приходит в `net` и становится политикой этого прогона.
            net = str(payload.get("net") or "")
            if net_enabled() and net not in ("partial", "queue"):
                chk = net_check_route(project, str(payload.get("scId") or ""), bool(payload.get("write", True)),
                                      payload.get("resume") if isinstance(payload.get("resume"), dict) else None)
                if not chk["ok"]:
                    self.send_json({"net_blocked": dict(chk, route=str(payload.get("scId") or ""),
                                                        choices=["partial", "queue", "cancel"])}, 409)
                    return
            res = route_start(project, str(payload.get("scId") or ""),
                              bool(payload.get("write", True)),
                              payload.get("resume") if isinstance(payload.get("resume"), dict)
                              else None, request_lang(q), net=net)
            self.send_json(res, 200 if res.get("route") and not res.get("error") else 409)
            return
        if u.path == "/api/route/stop":
            route_id = str(payload.get("id") or "")
            if not self._id_acl("route", route_id):
                return
            self.send_json(route_action(route_id, "stop"))
            return
        if u.path == "/api/route/wake":
            self.send_json(route_action(str(payload.get("id") or ""), "wake"))
            return
        if (u.path == "/api/cron/save" or u.path == "/api/cron/delete"
                or u.path == "/api/cron/toggle" or u.path == "/api/cron/start"
                or u.path == "/api/cron/stop"):
            action = u.path[len("/api/cron/"):]
            if (denied := _mcp_cron_guard(self.auth, payload, action)):
                self.send_mcp(denied)
                return
            projects = find_projects(self.server.roots)
            if not self.cron_acl(action, payload, projects):
                return
            self.send_json(cron_action(action, payload, projects))
            return
        if u.path == "/api/run/summary":
            # Итог маршрута складывает движок (`run_summary`) — тот же составитель, что у
            # одиночного агента: панель своих счётов не ведёт.
            project = payload.get("project", "")
            if not self._known(project):
                return
            self.send_json(RS.route(project, payload.get("since", ""),
                                    float(payload.get("seconds") or 0),
                                    payload.get("steps") or [],
                                    timing=payload.get("timing")
                                    if isinstance(payload.get("timing"), dict) else None,
                                    lang=request_lang(parse_qs(urlparse(self.path).query))))
            return
        if u.path == "/api/config":
            project = payload.get("project", "")
            if not self._known(project):
                return
            res = self._write_config(project, payload.get("text", ""))
            self.send_json(res, 400 if res.get("code") else 200)
            return
        if u.path == "/api/report/forget":
            project = payload.get("project", "")
            if not self._known(project):
                return
            self.send_json(forget_version(project, payload.get("id", "analyst"),
                                          payload.get("stamp", "")))
            return
        if u.path == "/api/files/write":
            project = payload.get("project", "")
            if not self._known(project):
                return
            self.send_json(file_write(project, payload.get("path", ""),
                                      payload.get("text", ""), payload.get("expect", "")))
            return
        if u.path == "/api/job/stop":
            job_id = str(payload.get("id") or "")
            if not self._id_acl("job", job_id):
                return
            self.send_json(stop_job(job_id, request_lang(parse_qs(u.query))))
            return
        if u.path == "/api/run/steps":
            # Шаги маршрута сохраняем на диск для позднего разбора: прогон идёт часами, и
            # «что когда началось и сколько заняло» спрашивают уже после того, как живой буфер
            # консоли остыл. JSONL строкой на шаг, перезаписью — повторная отправка для того
            # же маршрута не дублирует события, а падающий третий шаг не роняет остальных.
            project = payload.get("project", "")
            if not self._known(project):
                return
            run_id = payload.get("run", "") or ""
            # id рождается на клиенте и становится именем папки — пропускаем только безопасное.
            if not run_id or "/" in run_id or run_id.startswith(".."):
                self.send_json({"error": "недопустимый id прогона"}, 400)
                return
            try:
                base = os.path.join(runs_dir(project), run_id)
                os.makedirs(base, exist_ok=True)
                with open(os.path.join(base, "events.jsonl"), "w",
                          encoding="utf-8") as f:
                    for step in payload.get("steps") or []:
                        f.write(json.dumps(step, ensure_ascii=False) + "\n")
                self.send_json({"ok": True})
            except Exception as ex:
                self.send_json({"error": str(ex)}, 500)
            return
        if u.path == "/api/route/state":
            # Панель пишет сюда остановленный маршрут (застой/отказ/ручная остановка), а при
            # полном проходе стирает запись. Путь фиксирован внутри проекта — произвольного пути
            # из запроса нет, только проект из списка известных. Тело может быть целым `null`
            # (сброс записи) — тогда проект берём из строки запроса, как на чтении.
            project = (payload.get("project", "") if isinstance(payload, dict) else "")
            if not project:
                project = q.get("project", [""])[0]
            if not self._known(project):
                return
            if payload is None or (isinstance(payload, dict) and payload.get("clear")):
                self.send_json(clear_route_state(project))
                return
            if not isinstance(payload, dict) or not isinstance(payload.get("state"), dict):
                self.send_json({"ok": False, "error": "state должен быть объектом"}, 400)
                return
            self.send_json(write_route_state(project, payload["state"]))
            return
        if u.path == "/api/restart":
            if (denied := _mcp_restart_guard(self.auth, payload)):
                self.send_mcp(denied)
                return
            res = restart_self(self.server.server_address[1])
            self.send_json(res)
            # Отказ (проба не прошла, нет aurora.py, не запустилось) — старая панель остаётся
            # жить: убить её значило бы оставить человека вовсе без панели.
            if not res.get("error"):
                threading.Timer(0.4, lambda: os._exit(0)).start()
            return
        if u.path == "/api/files/create":
            project = payload.get("project", "")
            if not self._known(project):
                return
            self.send_json(file_create(project, payload.get("path", ""),
                                       payload.get("text", "")))
            return
        if u.path == "/api/files/rename":
            project = payload.get("project", "")
            if not self._known(project):
                return
            self.send_json(file_rename(project, payload.get("path", ""),
                                       payload.get("name", "")))
            return
        if u.path == "/api/files/delete":
            project = payload.get("project", "")
            if not self._known(project):
                return
            self.send_json(file_delete(project, payload.get("path", "")))
            return
        if u.path == "/api/files/reveal":
            project = payload.get("project", "")
            if not self._known(project):
                return
            self.send_json(reveal(project, payload.get("path", ""),
                                  payload.get("mode", "folder")))
            return
        if u.path == "/api/git/commit":
            project = payload.get("project", "")
            if not self._known(project):
                return
            self.send_json(git_commit(project, payload.get("message", ""),
                                      payload.get("paths") or None,
                                      bool(payload.get("skip_ratchet"))))
            return
        if u.path == "/api/git/push":
            project = payload.get("project", "")
            if not self._known(project):
                return
            self.send_json(git_push(project, payload.get("remote", "")))
            return
        if u.path == "/api/kit/update":
            self.send_json(kit_update())
            return
        if u.path == "/api/confluence/resolve":
            project = payload.get("project", "")
            if not self._known(project):
                return
            self.send_json(self._resolve_refs(project, payload.get("refs") or []))
            return
        if u.path == "/api/setup":
            project = payload.pop("project", "")
            if not self._known(project):
                return
            res = self._run_setup(project, payload)
            self.send_json(res, 400 if res.get("code") in SETUP_INVALID_CODES else 200)
            return
        if u.path == "/api/sources":
            project = payload.get("project", "")
            if not self._known(project):
                return
            self.send_json(self._write_sources(project, payload.get("modules") or []))
            return
        if u.path == "/api/tokens":
            project = payload.get("project", "")
            if not self._known(project):
                return
            self.send_json(self._write_tokens(project, payload))
            return
        if u.path.startswith("/api/mcp/tokens/"):
            self._tokens_post(u.path.rsplit("/", 1)[-1], payload)
            return
        if u.path == "/api/mcp/kit":
            self.send_mcp(mcp_kit_action(payload, self.auth))
            return
        if u.path == "/api/mcp/confirm/request":
            self.send_mcp(mcp_confirm_request(payload, self.auth))
            return
        if u.path in ("/api/mcp/confirm/approve", "/api/mcp/confirm/reject"):
            action = u.path.rsplit("/", 1)[-1]
            self.send_mcp(mcp_confirm_action({**payload, "action": action}, self.auth))
            return
        if u.path == "/api/context/upload":
            # Вложение к задаче: только текст, в `.aurora/context/<день>/` проекта — папку
            # временного контекста запросов, закрытую .gitignore и чистящуюся сама.
            project = payload.get("project", "")
            if not self._known(project):
                return
            import request_context as RC
            text = payload.get("text")
            if not isinstance(text, str):
                return self.send_json({"error": "вложение пришло не текстом"})
            self.send_json(RC.save_attachment(project, payload.get("name", ""),
                                              text.encode("utf-8")))
            return
        if u.path == "/api/project/new":
            self.send_json(self._create_project(payload))
            return
        if u.path == "/api/project/git/check":
            # Проверка адреса и входа до создания проекта из git: проекта ещё нет, сохранять нечего.
            self.send_json(GS.check_remote(payload.get("settings") or {}, payload.get("credentials")))
            return
        if u.path == "/api/project/git/cert":
            self.send_json(cert_action(str(payload.get("url") or ""), payload))
            return
        if u.path == "/api/roots":
            self.send_json(self._edit_roots(payload))
            return
        if u.path == "/api/hidden":
            res = hidden_edit(payload, {p["path"] for p in find_projects(self.server.roots)})
            self.send_json(res, 409 if res.get("conflict") else 400 if res.get("error") else 200)
            return
        if u.path in ("/api/cards", "/api/cards/guide", "/api/cards/guide/reset", "/api/cards/guide/check"):
            # «Типы карточек»: блок `cards:` конфига, файл инструкции, проверка её текста. Путь файла от страницы не
            # приходит: запись возможна только в `Prompts/KB_classify.md` выбранного проекта.
            project = payload.get("project", "")
            if not isinstance(project, str) or not project:
                return self.send_json({"error": "проект не выбран"}, 400)
            if not self._known(project):
                return
            lang, expect = request_lang(q), payload.get("expect", "")
            try:
                if u.path == "/api/cards":
                    res = cards_save(project, payload.get("overrides"), expect, lang)
                elif u.path == "/api/cards/guide":
                    res = cards_guide_write(project, payload.get("text"), expect, lang)
                elif u.path == "/api/cards/guide/reset":
                    res = cards_guide_reset(project, expect, lang)
                elif u.path == "/api/cards/guide/check":
                    res = cards_guide_check(payload.get("text"))
                else:
                    return self.send_json({"error": "неизвестный маршрут"}, 404)
            except Exception as e:  # noqa: BLE001 — страница получает отказ с причиной, а не оборванное соединение
                res = {"error": f"запрос к типам карточек не выполнен: {type(e).__name__}", "failed": True}
            return self.send_json(res, cards_status(res))
        if u.path == "/api/ship/plan":
            # План выпуска: сухой прогон `ship:release` (заморозка → экспорт → запись) без записи.
            # Только локальная сессия: в `REMOTE_*` этого пути нет, второй путь выпуска — `/api/run`.
            project = str(payload.get("project") or "")
            if not self.need_project(project):
                return
            if self.auth is not None and self.auth.kind != "session":
                self.send_json({"error": "план доступен только панели", "code": "session"}, 403)
                return
            res = ship_plan(project, payload)
            self.send_json(res, SHIP_REFUSE.get(res.get("code", ""), 400 if not res.get("ok") else 200))
            return
        if u.path == "/api/publish/plan":
            # План публикации: сухой прогон `ship:publish --json` — что и куда уйдёт. Ничего не пишет.
            project = payload.get("project", "")
            if not self._known(project):
                return
            self.send_json(publish_plan(project, str(payload.get("path") or "")))
            return
        if u.path == "/api/publish/script/create":
            # Разовая сборка скрипта страницы по промпту вида. Может идти минуту: модель читает промпт и образец.
            project = payload.get("project", "")
            if not self._known(project):
                return
            res = publish_script_create(project, str(payload.get("kind") or ""), apply=payload.get("apply") is not False)
            self.send_json(res, 200 if res.get("ok") else 400)
            return
        if u.path == "/api/kinds":
            project = payload.get("project", "")
            if not project or not self._known(project):
                return self.send_json({"error": "проект не выбран"})
            try:
                res = kinds_write(project, payload.get("kinds") or {}, payload.get("expect", ""))
            except Exception as e:  # noqa: BLE001 — страница получает отказ с причиной, а не оборванное соединение
                res = {"error": f"виды артефактов не записаны: {type(e).__name__}", "failed": True}
            return self.send_json(res, cards_status(res))
        if u.path in ("/api/docx/reference", "/api/docx/reference/create",
                      "/api/docx/script", "/api/docx/script/create"):
            # Только локальная сессия: `guarded` отклоняет remote-токен до чтения тела, потому
            # что этих путей нет в REMOTE_READ_PATHS/REMOTE_WRITE_PATHS.
            project = str(payload.get("project") or "")
            kind = str(payload.get("kind") or "").strip()
            if not project:
                self.send_json({"error": "проект не выбран"}, 400)
                return
            if not self.need_project(project):
                return
            if not (AG_KINDS.read_kinds(project) or {}).get(kind):
                self.send_json({"error": "вид не найден"}, 404)
                return
            try:
                res = (word_reference_create(project, kind)
                       if u.path.startswith("/api/docx/reference") else word_script_create(project, kind))
                self.send_json(res, 200)
            except WordRefused as exc:
                self.send_json({"error": exc.message, "code": exc.code,
                                **({"detail": exc.detail} if exc.detail else {})}, 400)
            except Exception as exc:  # noqa: BLE001
                self.send_json({"error": f"Word-сборка не выполнена: {type(exc).__name__}", "failed": True}, 500)
            return
        if u.path == "/api/models/save":
            # Слепок обязателен для существующего файла: запрос без него (или с null, числом) не вправе молча
            # заменить чужую правку, он считается «страница видела пустое».
            import model_config as MC
            if not isinstance(payload.get("expect"), str) and MC.file_stamp(KIT):
                payload = dict(payload, expect="")
            res = models_save(payload)
            self.send_json(res, 409 if res.get("conflict") else 503 if res.get("code") == "busy"
                           else 500 if res.get("failed") else 200)
            return
        if u.path == "/api/net/save":
            res = net_save(payload)
            project = self._quiet_project(str(payload.get("project") or ""))
            code = (200 if res.get("ok") else 409 if res.get("conflict") else 503 if res.get("code") == "busy"
                    else 500 if res.get("failed") else 400)
            self.send_json(dict(res, **({"state": net_state(project)} if res.get("ok") else {})), code)
            return
        if u.path == "/api/net/access/save":
            project = str(payload.get("project") or "")
            if not self._known(project):
                return
            res = net_access_save(project, payload, request_lang(q))
            code = 200 if res.get("ok") else 409 if res.get("conflict") else 500 if res.get("failed") else 400
            self.send_json(res, code)
            return
        if u.path == "/api/ingest/settings/save":
            project = str(payload.get("project") or "")
            if not self._known(project):
                return
            res = ingest_settings_save(project, payload)
            code = 200 if res.get("ok") else 409 if res.get("conflict") else 500 if res.get("failed") else 400
            self.send_json(res, code)
            return
        if u.path == "/api/connectors/roles/save":
            project = str(payload.get("project") or "")
            if not self._known(project):
                return
            res = connector_roles_save(project, payload, request_lang(q))
            code = 200 if res.get("ok") else 409 if res.get("conflict") else 500 if res.get("failed") else 400
            self.send_json(res, code)
            return
        if u.path == "/api/publish/place":
            # Сохранить место публикации документа — поле `publish_parent` шапки; файл менялся — 409, ничего не записано.
            project = str(payload.get("project") or "")
            if not self._known(project):
                return
            res = publish_place_save(project, payload)
            self.send_json(res, 200 if res.get("ok") else 409 if res.get("conflict") else 400)
            return
        if u.path == "/api/task/create":
            project = str(payload.get("project") or "")
            if not self._known(project):
                return
            res = task_create(project, payload)
            self.send_json(res, 200 if res.get("rc") == 0 else 400)
            return
        if u.path == "/api/task/doc":
            project = str(payload.get("project") or "")
            if not self._known(project):
                return
            res = task_doc_save(project, payload)
            self.send_json(res, 200 if res.get("ok") else 409 if res.get("conflict") else 400)
            return
        if u.path == "/api/net/probe":
            project = self._quiet_project(str(payload.get("project") or ""))
            self.send_json(net_probe(dict(payload, project=project)))
            return
        if u.path == "/api/net/tls":
            self.send_json(net_tls(payload))
            return
        if u.path == "/api/features/set":
            # Фиче-флаг машины (роли для профилей) — переключатель раздела «Разработка».
            self.send_json(feature_set(str(payload.get("name") or ""), payload.get("on") is True))
            return
        if u.path == "/api/profile/choose":
            res = profile_choose(payload.get("id"))
            self.send_json(res, 200 if res.get("ok") else 409)
            return
        if u.path == "/api/models/list":
            self.send_json(models_list(payload))
            return
        if u.path == "/api/agent/retry-primary":
            # Провайдер упал, агент ушёл на запасного и не трогает основного 15 минут.
            # Кнопка снимает отметку сразу: флаг-файл видят оба процесса — панель кладёт,
            # агент подбирает на следующем источнике и возвращается на быструю модель.
            flag = os.path.join(os.path.expanduser("~"), ".aurora", "retry-primary")
            os.makedirs(os.path.dirname(flag), exist_ok=True)
            open(flag, "w").close()
            self.send_json({"ok": True,
                            "note": "основной провайдер будет проверен на следующем "
                                    "источнике — переключение видно в консоли"})
            return
        if u.path == "/api/agent/ping":
            project = payload.get("project", "")
            if project and not self._known(project):
                return
            self.send_json(agent_ping(project))
            return
        if u.path == "/api/agent/venv":
            self.send_json(agent_venv_install())
            return
        if u.path == "/api/extras/install":
            self.send_json(extras_install(str(payload.get("id") or "")))
            return
        if u.path in ("/api/bots/save", "/api/bots/validate", "/api/bots/create",
                      "/api/bots/duplicate", "/api/bots/rename", "/api/bots/delete",
                      "/api/bots/example"):
            project = payload.get("project", "")
            if not self._known(project):
                return
            self.send_json(bots_action(u.path.rsplit("/", 1)[1], project, payload))
            return
        if u.path == "/api/env/install":
            # Пакет Python из списка «Установки» — в Python панели (`env_install`).
            self.send_json(env_install(str(payload.get("name") or "")))
            return
        if u.path == "/api/runtime":
            # Единая конфигурация Python: выбрать, проверить, поставить Pydantic AI.
            if payload.get("action") == "drop_project_home":
                project = str(payload.get("project") or "")
                if not self._known(project):
                    self.send_json({"ok": False, "error": "проект не выбран"}, 400)
                    return
                self.send_json(drop_project_home(project))
                return
            self.send_json(runtime_action(payload))
            return
        if u.path == "/api/code/parse":
            # Строка из `git clone` → сервер, адрес, ветка, вход и имя папки. С проектом
            # сервер ещё и решает, репозиторий это или GitLab-группа. Ничего не пишет.
            project = payload.get("project", "")
            if isinstance(project, str) and project:
                if not self._known(project):
                    return
                res, code = code_detect_action(project, payload)
                return self.send_json(res, code)
            import code_repos as CREPO
            self.send_json(CREPO.parse_clone(str(payload.get("text") or "")))
            return
        if u.path == "/api/code/repos" or u.path == "/api/code/check":
            project = payload.get("project", "")
            if not isinstance(project, str) or not project:
                return self.send_json({"error": "проект не выбран"}, 400)
            if not self._known(project):
                return
            res, code = code_action(u.path.rsplit("/", 1)[1], project, payload)
            return self.send_json(res, code)
        if u.path == "/api/code/groups/discover":
            project = payload.get("project", "")
            if not isinstance(project, str) or not project:
                return self.send_json({"error": "проект не выбран"}, 400)
            if not self._known(project):
                return
            res, code = code_group_action("discover", project, payload)
            return self.send_json(res, code)
        if u.path == "/api/code/groups/save":
            project = payload.get("project", "")
            if not isinstance(project, str) or not project:
                return self.send_json({"error": "проект не выбран"}, 400)
            if not self._known(project):
                return
            res, code = code_group_action("save", project, payload)
            return self.send_json(res, code)
        if u.path == "/api/code/artifacts":
            project = payload.get("project", "")
            if not isinstance(project, str) or not project:
                return self.send_json({"error": "проект не выбран"}, 400)
            if not self._known(project):
                return
            res, code = code_artifacts_save(project, payload.get("kinds"),
                                            str(payload.get("expect") or ""), request_lang(q))
            return self.send_json(res, code)
        if u.path == "/api/requirements/check":
            project = payload.get("project", "")
            if not isinstance(project, str) or not project:
                return self.send_json({"error": "проект не выбран"}, 400)
            if not self._known(project):
                return
            paths = payload.get("paths")
            if not isinstance(paths, list):
                return self.send_json({"error": "paths должен быть списком"}, 400)
            try:
                import requirements_check as RQ
                max_calls = payload.get("max_calls", 10)
                max_calls = max(0, min(100, int(max_calls))) if isinstance(max_calls, (int, float, str)) else 10
                deadline = payload.get("deadline", 300)
                deadline = max(1.0, min(900.0, float(deadline))) if isinstance(deadline, (int, float, str)) else 300.0
                return self.send_json(RQ.check(project, paths, bool(payload.get("agent")),
                                               max_calls, deadline))
            except Exception as e:  # noqa: BLE001 — форма получает причину, а не оборванный ответ
                return self.send_json({"error": f"{type(e).__name__}: {e}"[:300]}, 400)
        if u.path == "/api/requirements/export":
            project = payload.get("project", "")
            if not isinstance(project, str) or not project:
                return self.send_json({"error": "проект не выбран"}, 400)
            if not self._known(project):
                return
            paths = payload.get("paths")
            if not isinstance(paths, list):
                return self.send_json({"error": "paths должен быть списком"}, 400)
            try:
                import requirements_check as RQ
                max_calls = payload.get("max_calls", 10)
                max_calls = max(0, min(100, int(max_calls))) if isinstance(max_calls, (int, float, str)) else 10
                deadline = payload.get("deadline", 300)
                deadline = max(1.0, min(900.0, float(deadline))) if isinstance(deadline, (int, float, str)) else 300.0
                return self.send_json(RQ.write_report(project, paths,
                                                      str(payload.get("out") or ""),
                                                      bool(payload.get("agent")),
                                                      max_calls, deadline))
            except Exception as e:  # noqa: BLE001
                return self.send_json({"error": f"{type(e).__name__}: {e}"[:300]}, 400)
        if u.path == "/api/gitsync/parse":
            # Строка из `git clone` → сервер, репозиторий, ветка, логин. Ничего не пишет.
            self.send_json(GS.parse_clone(str(payload.get("text") or "")))
            return
        if u.path == "/api/bots/coach":
            project = payload.get("project", "")
            if not self._known(project):
                return
            self.send_json(coach_action(project, payload, request_lang(q)))
            return
        if u.path in ("/api/harness/add", "/api/harness/restore"):
            self.send_json(harness_action(u.path.rsplit("/", 1)[1], payload))
            return
        if u.path == "/api/gitmods/install":
            self.send_json(GS.install_module(str(payload.get("id") or ""), Path(KIT)))
            return
        if u.path in ("/api/gitsync/settings", "/api/gitsync/check", "/api/gitsync/event",
                      "/api/gitsync/cert"):
            project = payload.get("project", "")
            if not self._known(project):
                return
            if u.path == "/api/gitsync/settings":
                self.send_json(GS.save(project, payload.get("settings") or {},
                                       payload.get("credentials"),
                                       payload.get("mirror_credentials")))
            elif u.path == "/api/gitsync/check":
                self.send_json(GS.check(project, payload.get("settings"),
                                        payload.get("credentials"),
                                        str(payload.get("remote") or "") or None))
            elif u.path == "/api/gitsync/event":
                self.send_json(git_auto().event(project, str(payload.get("event") or "")))
            elif u.path == "/api/gitsync/cert":
                self.send_json(gitsync_cert(project, payload))
            return
        if u.path == "/api/extras/check":
            self.send_json(extras_check(str(payload.get("id") or "")))
            return
        if u.path == "/api/update-all":
            self.send_json(update_all_projects(self.server.roots,
                                               bool(payload.get("apply"))))
            return
        if u.path == "/api/engine/prepare":
            project = payload.get("project", "")
            if not self._known(project):
                return
            res = engine_prepare_action(project)
            self.send_json(res, 409 if res.get("error") else 200)
            return
        if u.path == "/api/ask/control":
            project = str(payload.get("project") or "")
            if not self.need_project(project):
                return
            res = ask_pipeline_control(project, payload)
            self.send_json(res, 400 if res.get("error") else 200)
            return
        if u.path == "/api/make/control":
            project = str(payload.get("project") or "")
            if not self.need_project(project):
                return
            res = make_pipeline_control(project, payload)
            self.send_json(res, 400 if res.get("error") else 200)
            return
        if u.path == "/api/task/check":
            project = str(payload.get("project") or "")
            if not self.need_project(project):
                return
            cmd = str(payload.get("cmd") or "")
            args = [str(x) for x in payload.get("args", [])]
            kind = "route" if payload.get("kind") == "route" else "job"
            resources = ("kb-write",) if kind == "route" else TS.resources_for(cmd, args)
            task = TS.Task(id="check", project=os.path.realpath(project), resources=resources,
                           kind=kind, spec={"cmd": cmd, "args": args})
            conflict = TASKS.preview(task)
            self.send_json({"resources": list(resources), "conflict": conflict,
                            "can_start": not conflict})
            return
        if u.path == "/api/task/stop":
            task_id = str(payload.get("id") or "")
            if not self._id_acl("task", task_id):
                return
            self.send_json(stop_job(task_id, request_lang(q)))
            return
        if u.path == "/api/run":
            project = payload.get("project", "")
            row = command_by_name(payload.get("cmd", ""))
            # Движковые команды выполняются в дереве кита: `dev:` целиком и `kit:skills`,
            # которая кладёт скиллы в общий каталог агента, а не в проект.
            if row and (row.get("ns") == "dev" or row.get("cmd") == "kit:skills"):
                # Контур разработки живёт в ките: и автотесты, и Development/QA лежат там,
                # а выбранный на Мостике проект к этому отношения не имеет.
                if not kit_is_source():
                    self.send_json({"error": "панель поднята не из кита — "
                                             "разрабатывать движок отсюда нечем"}, 400)
                    return
                project = KIT
                # Удалённый токен и здесь ограничен своими проектами: кит — такой же
                # путь, и без ACL он стал бы обходом проектного списка.
                if getattr(self, "auth", None) is not None and self.auth.kind != "session":
                    try:
                        G.require_project(self.auth, project)
                    except G.AuthError as error:
                        self.send_json({"error": error.message, "code": error.code},
                                       error.status)
                        return
            elif not self.need_project(project):
                return
            if (denied := _mcp_run_guard(self.auth, payload, project)):
                self.send_mcp(denied)
                return
            # Маршрут по проекту со старым движком не начинаем: он пройдёт половину
            # шагов, объявит их успешными и встанет на первой команде, которой в старом
            # движке нет. Отдельную команду запускать можно — человек видит, что делает.
            if payload.get("route") and (gap := version_gap(project)):
                self.send_json({"error": f"Маршрут не начат: {gap}"}, 409)
                return
            # Проверка соединений: запуск из панели, которому не хватает связи, спрашивает человека (диалог страницы):
            # встать в очередь до восстановления или отменить. Шаги маршрутов и цепочек идут без диалога — у них политика.
            wait = False
            if row and not payload.get("route") and project != KIT and net_enabled():
                chk = net_check_command(project, row["cmd"])
                if not chk["ok"]:
                    if str(payload.get("net") or "") != "queue":
                        self.send_json({"net_blocked": {"cmd": row["cmd"], "blocked": chk["blocked"], "state": chk.get("state"),
                                                        "choices": ["queue", "cancel"]}}, 409)
                        return
                    wait = True
            try:
                job_id = start_job(project, payload.get("cmd", ""),
                                   [str(x) for x in payload.get("args", [])], net_wait=wait)
            except ValueError as e:
                self.send_json({"error": str(e)}, 400)
                return
            with JOBS_LOCK:
                job = JOBS.get(job_id) or {}
                state = job.get("state", "running")
                reason = job.get("queue_reason", "")
                resources = job.get("resources") or []
            self.send_json({"job": job_id, "state": state, "queued": state == "queued",
                            "queue_reason": reason, "resources": resources})
        else:
            self.send_json({"error": "неизвестный маршрут"}, 404)

    def _write_config(self, project: str, text: str) -> dict:
        """Конфиг правится как текст: список корней Confluence проще дописать руками,
        чем прокликать формой. Прежняя версия сохраняется рядом — откатиться можно."""
        path = os.path.join(project, "aurora.config.yaml")
        if len(text) > 200_000:
            return {"error": "слишком большой файл"}
        if "project:" not in text:
            return {"error": "в тексте нет блока project: — это не похоже на конфиг Авроры"}
        # Редактор мог получить уже редактированную копию: полный seed с query живёт
        # только в кэше и в ключе. `prepare_config_text` прячет query, считает
        # `seed_query_sha256` и оставляет файл пользователя тем же, если менять нечего.
        try:
            new = AS.prepare_config_text(project, text)
        except AS.WebConfigError as e:
            return {"error": e.message, "code": e.code}
        except Exception as e:
            return {"error": f"не удалось записать: {e}"}
        new = new if new.endswith("\n") else new + "\n"
        # То же правило, что у `mcp_write`: сохранение без правок не трогает ни файл, ни копию «до».
        if os.path.isfile(path) and read_text(path) == new:
            return {"ok": True, "unchanged": True, "path_findings": path_findings(project),
                    "backup": "aurora.config.yaml.bak" if os.path.isfile(path + ".bak") else ""}
        try:
            if os.path.isfile(path):
                backup = path + ".bak"
                key = AS.load_web_query_key(project, create=False)
                with open(backup, "w", encoding="utf-8") as f:
                    # Копия «до» не должна вернуть в git полный seed с query:
                    # он уже перенесён в `.aurora/cache/web_seeds.json`. Хеш при этом
                    # остаётся, и откат `.bak` не теряет связь с кэшем.
                    f.write(AS.redact_config_text(read_text(path), key=key))
            with open(path, "w", encoding="utf-8") as f:
                f.write(new)
        except Exception as e:
            return {"error": f"не удалось записать: {e}"}
        return {"ok": True, "backup": "aurora.config.yaml.bak", "path_findings": path_findings(project)}

    def _write_tokens(self, project: str, payload: dict) -> dict:
        """Токены синка. Значение приходит от человека и НИКОГДА не отдаётся обратно:
        панель знает только «заполнено» или «пусто». Файл закрыт правами 600."""
        path = os.path.join(project, ".env.aurora.local")
        keys = ("CONFLUENCE_PERSONAL_TOKEN", "JIRA_PERSONAL_TOKEN")
        lines = read_text(path).splitlines() if os.path.isfile(path) else []
        base = read_text(os.path.join(KIT, "aurora.env.local.example")).splitlines() \
            if not lines else lines
        out, seen = [], set()
        for line in base:
            k = line.split("=", 1)[0].strip().lstrip("# ")
            if k in keys and k in payload:
                value = str(payload[k]).strip()
                if value:
                    out.append(f"{k}={value}")
                    seen.add(k)
                    continue
                if not line.startswith("#"):     # пустое значение — оставляем как было
                    out.append(line)
                    seen.add(k)
                    continue
            out.append(line)
        for k in keys:
            if k in payload and str(payload[k]).strip() and k not in seen:
                out.append(f"{k}={str(payload[k]).strip()}")
        try:
            with open(path, "w", encoding="utf-8") as f:
                f.write("\n".join(out) + "\n")
            os.chmod(path, 0o600)
        except Exception as e:
            return {"error": f"не удалось записать: {e}"}
        return {"ok": True}

    def _write_sources(self, project: str, modules: list) -> dict:
        """Переписать секцию `sources:` конфига — подключение и отключение модулей.

        Уже подключённые экземпляры остаются записью как есть: id и путь пишет владелец
        проекта (`Old` → `Sources/Wiki (old)`, второй экземпляр того же модуля), и пересборка
        секции из манифестов стирала бы их даже при неизменённых галочках. Манифестный
        `mirror.default_path` и проверка `ext_safe_relpath` относятся только к ВНОВЬ
        отмеченным модулям: у них своего пути ещё нет. Снятый модуль убирает свои экземпляры.

        Отключение не трогает саму папку зеркала: выгрузка — это данные, а данные
        панель не удаляет. После отключения doctor назовёт папку ничьей — это и есть
        приглашение решить её судьбу руками.
        """
        info = sources(project)
        known = {m["id"]: m for m in info.get("installed", [])}
        modules = list(dict.fromkeys(modules))
        bad = [m for m in modules if m not in known]
        if bad:
            return {"error": "не установлены модули: " + ", ".join(bad)}
        cfg = os.path.join(project, "aurora.config.yaml")
        text = read_text(cfg)
        if not text:
            return {"error": "нет aurora.config.yaml"}
        # что подключено сейчас: сырые куски записей секции (как написал владелец) читает единый
        # разбор реестра — тот же, что у `declared()` и формы настроек; запись без `module:` в нём
        # есть (module=None): реестр её не подключает, но и панель не вправе её терять. Пока секции
        # нет вовсе, — исторические зеркала из `paths:`: их реестр уже отдал с путями владельца;
        # пустой заголовок `sources:` — это «не подключено ничего», откатов к `paths:` нет
        import sources_registry as SR
        has_section = SR.has_section(text)
        head, chunks = SR.split_section(text)
        have = [(mod, raw if raw.endswith("\n") else raw + "\n") for mod, _i, _p, raw in chunks]
        if not has_section:
            have += [(i["module"], f"  - id: {i['id']}\n    module: {i['module']}\n    path: {i['path']}\n")
                     for i in info.get("instances", []) if i.get("module")]
        # модуль, которого нет среди установленных, отметить в панели нельзя — и снять тоже:
        # его запись остаётся, молча терять её нечем оправдать; запись без `module:` отметить
        # нечем вовсе — она остаётся всегда
        keep = [(mod, chunk) for mod, chunk in have if mod is None or mod in modules or mod not in known]
        new = [m for m in modules if m not in {mod for mod, _c in have}]
        # путь зеркала нового модуля уходит в конфиг строкой без экранирования: небезопасный или
        # отсутствующий `mirror.default_path` манифеста конфиг не получает
        unsafe = [m for m in new if not ext_safe_relpath((known[m].get("mirror") or {}).get("default_path"))]
        if unsafe:
            return {"error": "у модулей нет безопасного пути зеркала (mirror.default_path): "
                    + ", ".join(unsafe)}
        if has_section and len(keep) == len(have) and not new:
            return {"ok": True, "modules": modules}     # ничего не изменилось — конфиг не трогаем
        for mid in new:
            path = known[mid]["mirror"]["default_path"].rstrip("/")
            keep.append((mid, f"  - id: {os.path.basename(path)}\n    module: {mid}\n    path: {path}\n"))
        block = ["# Подключённые модули источников: id — он же имя папки в Sources/.",
                 "# Что установлено: `python3 .aurora/scripts/sources_registry.py`.",
                 "sources:"]
        body = "\n".join(block) + "\n" + head + "".join(chunk for _m, chunk in keep)
        if has_section:
            # границы секции — из реестра (одно правило для чтения и записи); комментарии прямо над заголовком
            # уходят вместе с ним, как и прежде (их заменяет шапка блока)
            start, _body, end = SR.section_span(text)
            start = re.search(r"(?:^#[^\n]*\n)*\Z", text[:start], re.M).start()
            out = text[:start] + body + text[end:]
        else:
            out = re.sub(r"^atlassian:", lambda _m: body + "\natlassian:", text, count=1, flags=re.M)
            if out == text:
                out = text.rstrip("\n") + "\n\n" + body
        try:
            with open(cfg, "w", encoding="utf-8") as f:
                f.write(out)
        except OSError as e:
            return {"error": f"конфиг не записан: {e}"}
        return {"ok": True, "modules": modules, "path_findings": path_findings(project)}

    def _resolve_refs(self, project: str, refs: list) -> dict:
        """Ссылки вида …/display/ПРОСТРАНСТВО/Заголовок → номер страницы.

        В человекочитаемом адресе номера нет — его знает только сервер. Спрашиваем его
        токеном проекта; без токена или без сети честно говорим, чего не хватило, вместо
        того чтобы записать в конфиг неработающий корень.
        """
        import confluence_export as C
        # Корень проекта передаётся читалкам явно: смена рабочей папки процесса в
        # многопоточном сервере чужим запросам подставляла чужой проект.
        cfg = C.read_config(project)
        auth, _kind = C.read_secret(project)
        out = []
        api = C.Api(cfg["base_url"], auth, project) if (auth and cfg.get("base_url")) else None
        for raw in refs:
            pid, space, title = C.parse_ref(str(raw))
            if pid:
                out.append({"raw": raw, "page_id": pid, "title": ""})
                continue
            if api is None:
                out.append({"raw": raw, "error":
                            "нужен токен Confluence и адрес в конфиге, чтобы спросить "
                            "номер страницы по ссылке"})
                continue
            pid, title, err = C.resolve_ref(api, str(raw), cfg.get("space", ""))
            out.append({"raw": raw, "page_id": pid, "title": title, "error": err})
        return {"refs": out}

    def _run_setup(self, project: str, answers: dict) -> dict:
        """Настройка формой. Записывает не панель, а сам `aurora_setup.py`:
        один способ собрать конфиг, а не два расходящихся."""
        path = script_path(project, "aurora_setup.py")
        bad = attachment_answers_error(answers, read_text(os.path.join(project, "aurora.config.yaml")))
        if bad:
            return {"error": bad}
        # Проверка до запуска: код ошибки RFC 0019 (`depth-invalid` и т. п.)
        # возвращается панели, а конфиг при отказе не переписывается вовсе.
        code, why = AS.validate_web_answers(project, answers)
        if code:
            return {"error": why, "code": code}
        try:
            p = subprocess.run([python_executable(), path, "--target", project, "--json", "-"],
                               input=json.dumps(answers, ensure_ascii=False),
                               capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=120)
        except Exception as e:
            return {"error": str(e)}
        if p.returncode != 0:
            err = (p.stderr or p.stdout)[-500:]
            # Скрипт вернул отказ уже сам: код берём из его текста, чтобы панель
            # показала причину, а не общий «настройка не записалась».
            code = next((c for c in SETUP_INVALID_CODES if c in err), "")
            out = {"error": err}
            if code:
                out["code"] = code
            return out
        return {"ok": True, "log": (p.stdout or "").splitlines()[-8:], "path_findings": path_findings(project)}

    def _edit_roots(self, payload: dict) -> dict:
        """Добавить или убрать корень поиска. Список сохраняется между запусками."""
        add, drop = (payload.get("add") or "").strip(), (payload.get("drop") or "").strip()
        roots = [norm(r) for r in self.server.roots]
        if add:
            target = norm(add)
            if not os.path.isdir(target):
                return {"error": f"нет такой папки: {target}"}
            if target not in roots:
                roots.append(target)
        if drop:
            roots = [r for r in roots if r != norm(drop)]
        if not roots:
            return {"error": "хотя бы один корень нужен — иначе панель не найдёт проекты"}
        save_roots(roots)
        self.server.roots = roots
        return {"ok": True, "roots": roots}

    def _create_project(self, payload: dict) -> dict:
        """Завести проект из панели, без терминала. Два пути, и друг с другом они не смешиваются:

        · локальный — развернуть Аврору в новую папку (потом git подключают и отправляют на его вкладке);
        · из git — клонировать репозиторий в новую папку и сразу записать его настройку (`payload["git"]`): если
          в нём уже есть проект Авроры, он и есть проект, если нет — структура разворачивается поверх, ничего не
          затирая.

        Папка проекта выбирается человеком и лежать может где угодно: kit и проекты не
        обязаны быть соседями. Если путь вне корней поиска — панель не отказывает, а
        добавляет его родителя в корни, иначе только что созданный проект сам же и
        пропал бы из списка. Не разрешены только системные деревья.
        """
        raw = (payload.get("path") or "").strip()
        name = (payload.get("name") or "").strip()
        git = payload.get("git") if isinstance(payload.get("git"), dict) else None
        if git:
            target, why = clone_target(payload, self.server.roots)
            if why:
                return {"error": why}
        else:
            if not raw or not name:
                return {"error": "нужны путь и название проекта"}
            target = os.fspath(lexical_root(raw))
        try:
            with ProjectTree(target):
                pass                       # do not normalize away links or '..' before install/clone
        except OSError as e:
            return {"error": str(e)}
        bad = writable_target(target)
        if bad:
            return {"error": bad}
        if git:
            if os.path.isfile(os.path.join(target, "aurora.config.yaml")):
                return {"error": "здесь уже есть проект Авроры"}
            return self._clone_project(target, name, git, payload)
        if os.path.isfile(os.path.join(target, "aurora.config.yaml")):
            return {"error": "здесь уже есть проект Авроры"}
        try:
            p = self._run_installer(target, name, payload)
        except Exception as e:
            return {"error": str(e)}
        if p.returncode != 0:
            return {"error": (p.stderr or p.stdout)[-500:]}
        added = self._add_root(target)
        out = {"ok": True, "path": target, "log": (p.stdout or "").splitlines()[-12:]}
        if added:
            out["added_root"] = added
        return out

    def _add_root(self, target: str) -> str:
        """Папка вне корней поиска: её родитель становится корнем. → добавленный корень или пусто."""
        roots = [norm(r) for r in self.server.roots]
        if any(target == r or target.startswith(r + os.sep) for r in roots):
            return ""
        added = os.path.dirname(target) or target
        roots.append(added)
        save_roots(roots)
        self.server.roots = roots
        return added

    def _run_installer(self, target: str, name: str, payload: dict):
        args = [os.path.join(KIT, "scripts", "install_aurora.py"),
                "--target", target, "--name", name]
        for flag, key in (("--slug", "slug"), ("--jira-key", "jira"),
                          ("--confluence-space", "space")):
            if (payload.get(key) or "").strip():
                args += [flag, payload[key].strip()]
        return subprocess.run([python_executable(), *args], capture_output=True,
                              text=True, encoding="utf-8", errors="replace", timeout=300)

    def _clone_project(self, target: str, name: str, git: dict, payload: dict) -> dict:
        """Проект из git-репозитория: клон, настройка Git проекта, затем — либо готовый проект, либо каркас поверх."""
        res = GS.clone_project(target, git.get("settings") or {}, git.get("credentials"))
        if not res.get("ok"):
            return res
        added = self._add_root(target)
        out = {"ok": True, "path": target, "branch": res.get("branch", ""), "empty": res.get("empty", False),
               "added_root": added, "mode": "existing", "log": []}
        if not os.path.isfile(os.path.join(target, "aurora.config.yaml")):
            # В репозитории проекта Авроры нет (пустой или чужой): структура ложится поверх, существующие файлы
            # установщик не трогает.
            out["mode"] = "deployed"
            try:
                p = self._run_installer(target, name or os.path.basename(target), payload)
            except Exception as e:  # noqa: BLE001 — клон остаётся: человек может повторить развёртывание
                return {**out, "ok": False, "kept": True, "error": f"клон готов, но развернуть структуру не вышло: {e}"}
            if p.returncode != 0:
                return {**out, "ok": False, "kept": True,
                        "error": "клон готов, но развернуть структуру не вышло: " + (p.stderr or p.stdout)[-400:]}
            out["log"] = (p.stdout or "").splitlines()[-12:]
        else:
            prep = engine_prepare_action(target)           # копия движка на этой машине; в git она не едет
            out["engine"] = {"ok": bool(prep.get("ok")), "error": prep.get("error", "")}
        return out

    def _quiet_project(self, project: str) -> str:
        """Проект из необязательного параметра запроса: известный — как есть, любой другой — пусто, без отказа клиенту.
        Список берётся из последнего ответа `/api/state` (обход папок дорог), и лишь потом — свежим обходом."""
        if not project:
            return ""
        if project in set(getattr(self.server, "seen_projects", None) or []):
            return project
        return project if project in {p["path"] for p in find_projects(self.server.roots)} else ""

    def _project_by_id(self, kind: str, item_id: str) -> str:
        """Проект задания, задачи или маршрута по id — для id-only endpoint'ов (10.7, п. 5)."""
        if not item_id:
            return ""
        if kind == "job":
            with JOBS_LOCK:
                return str((JOBS.get(item_id) or {}).get("project") or "")
        if kind == "task":
            snap = TASKS.snapshot()
            for bucket in ("active", "queued"):
                for row in snap.get(bucket) or []:
                    if str(row.get("id") or "") == item_id:
                        return str(row.get("project") or "")
            return ""
        with ROUTES_LOCK:
            return str((ROUTES.get(item_id) or {}).get("project") or "")

    def _id_acl(self, kind: str, item_id: str) -> bool:
        """Проверить проект по id до действия; отказ уже отправлен. Сессия не ограничена."""
        if getattr(self, "auth", None) is None or self.auth.kind == "session":
            return True
        owner = self._project_by_id(kind, item_id)
        if not owner:
            self.send_json({"error": "не найдено", "code": "not_found"}, 404)
            return False
        # Проект уже взят из живого задания/задачи/маршрута: повторный обход корней
        # не нужен и сравнивал бы realpath с путём из списка. Права проверяет тот же
        # `require_project`, что и у проектных endpoint'ов.
        try:
            G.require_project(self.auth, owner)
        except G.AuthError as error:
            self.send_json({"error": error.message, "code": error.code}, error.status)
            return False
        return True

    def _cron_rows(self, projects) -> list:
        """Задания расписания и боты проектов — для проверки владельца по шагам."""
        rows = list(CRON.load_tasks())
        try:
            rows.extend(CRON.bot_tasks(projects))
        except Exception:                       # noqa: BLE001 — битый бот не отменяет ACL
            pass
        return rows

    @staticmethod
    def _project_base(value: str) -> str:
        """Имя последней папки проекта: путь и слаг сравниваются одинаково."""
        return os.path.basename(str(value or "").strip().rstrip("/\\").replace("\\", "/"))

    def _cron_target(self, project, projects) -> str:
        """Полный путь проекта из значения запроса по списку панели; пусто — не найден.

        Путь сверяется только целиком: две папки с одинаковым именем в разных корнях
        не должны подменять друг друга. Слаг и имя проекта — отдельный, безопасный
        случай: они не содержат разделителя пути.
        """
        wanted = str(project or "").strip()
        if not wanted:
            return ""
        exact = os.path.normpath(wanted)
        for row in projects or []:
            path = str(row.get("path") or "")
            if path and os.path.normpath(path) == exact:
                return path
        if os.path.isabs(wanted) or "/" in wanted or "\\" in wanted:
            return ""
        for row in projects or []:
            path = str(row.get("path") or "")
            if not path:
                continue
            names = {self._project_base(path), str(row.get("name") or ""),
                     str(row.get("slug") or "")}
            if wanted in names:
                return path
        return ""

    def _cron_full(self, project_path: str, projects) -> bool:
        """Действующий режим проекта шага: правка расписания разрешена только в full.

        Проверяются и путь, и слаг/имя из списка панели: папка проекта может называться
        иначе, чем его слаг, а переопределение режима в `mcp.json` живёт под слагом.
        Достаточно одного `safe` у любого написания — правка запрещена.
        """
        keys = [project_path]
        for row in projects or []:
            path = str(row.get("path") or "")
            if path and os.path.normpath(path) == os.path.normpath(project_path):
                keys.extend(value for value in (row.get("name"), row.get("slug")) if value)
                break
        try:
            return all(G.effective_mode(key, kit=_tokens_kit()) == "full" for key in keys)
        except Exception:                       # noqa: BLE001 — неизвестность не разрешает
            return False

    def _cron_owners(self, task, projects) -> list:
        """Полные пути проектов задания; пусто — владелец не определён."""
        owners = []
        for owner in G.schedule_projects(task):
            path = self._cron_target(owner, projects)
            if not path:
                return []
            owners.append(path)
        return owners

    def _cron_run_visible(self, run) -> bool:
        """Прогон виден, только если все проекты его пунктов входят в права.

        Видимый id задания не заменяет проверку пунктов: цепочка могла уйти в чужой
        проект, и тогда её `runs`/`current` не показываются.
        """
        if not isinstance(run, dict):
            return False
        return G.schedule_run_visible(self.auth, run)

    def cron_acl(self, action: str, payload: dict, projects) -> bool:
        """Расписание удалённого токена: чужой проект не читается и не меняется.

        Задание не хранит проект в верхнем поле — владельца дают его шаги. Задание без
        владельца (старая запись, битый шаг) проектному токену не принадлежит. Все шаги
        обязаны совпадать с проектом запроса: `project=other` не правит задачу `alpha`,
        даже если токену разрешены оба. Правка (`save`/`delete`) дополнительно требует
        `full` у каждого затронутого проекта, а не только у названного в запросе. Сессия
        панели не ограничена.
        """
        if getattr(self, "auth", None) is None or self.auth.kind == "session":
            return True
        target = self._cron_target(payload.get("project"), projects)
        if not target:
            self.send_json({"error": "проект не найден среди обнаруженных",
                            "code": "project"}, 403)
            return False
        try:
            G.require_project(self.auth, target)
        except G.AuthError as error:
            self.send_json({"error": error.message, "code": error.code}, error.status)
            return False
        rows = self._cron_rows(projects)

        def deny_safe():
            self.send_mcp(_mcp_error("safe_mode", "команда запрещена в этом режиме", 403))
            return False

        def same_project(task):
            owners = self._cron_owners(task, projects)
            return bool(owners) and all(owner == target for owner in owners), owners

        if action == "save":
            task = payload.get("task") if isinstance(payload.get("task"), dict) else {}
            step_paths = []
            for step in task.get("steps") or []:
                if not isinstance(step, dict):
                    continue
                step_value = str(step.get("project") or "").strip()
                if not step_value:
                    continue                        # пустой шаг отклонит `clean_task`
                step_path = self._cron_target(step_value, projects)
                if not step_path or step_path != target:
                    self.send_json({"error": "шаг расписания в чужом проекте",
                                    "code": "project"}, 403)
                    return False
                step_paths.append(step_path)
            task_id = str(task.get("id") or "")
            if task_id:
                existing = next((row for row in rows
                                 if str(row.get("id") or "") == task_id), None)
                if existing is not None:
                    same, owners = same_project(existing)
                    if not same:
                        self.send_json({"error": "задание расписания принадлежит другому проекту",
                                        "code": "project"}, 403)
                        return False
                    step_paths.extend(owners)
            if any(not self._cron_full(path, projects) for path in {target, *step_paths}):
                return deny_safe()
            return True

        if action == "delete":
            item_id = str(payload.get("id") or "")
            row = next((item for item in rows
                        if str(item.get("id") or "") == item_id), None)
            if row is not None:
                same, owners = same_project(row)
                if not same:
                    self.send_json({"error": "задание расписания принадлежит другому проекту",
                                    "code": "project"}, 403)
                    return False
                if any(not self._cron_full(path, projects) for path in owners):
                    return deny_safe()
            return True

        if action == "stop":
            current = scheduler().current
            if not current:
                return True
            items = current.get("items")
            if items:
                if not isinstance(items, (list, tuple)):
                    self.send_json({"error": "идёт цепочка другого проекта",
                                    "code": "project"}, 403)
                    return False
                for item in items:
                    if not isinstance(item, dict):
                        self.send_json({"error": "идёт цепочка другого проекта",
                                        "code": "project"}, 403)
                        return False
                    item_path = self._cron_target(item.get("project"), projects)
                    if not item_path or item_path != target:
                        self.send_json({"error": "идёт цепочка другого проекта",
                                        "code": "project"}, 403)
                        return False
            else:
                top = self._cron_target(current.get("project"), projects)
                if not top or top != target:
                    self.send_json({"error": "идёт цепочка другого проекта",
                                    "code": "project"}, 403)
                    return False
            return True

        item_id = str(payload.get("id") or "")
        if not item_id:
            return True
        row = next((item for item in rows if str(item.get("id") or "") == item_id), None)
        if row is not None:
            same, _owners = same_project(row)
            if not same:
                self.send_json({"error": "задание расписания принадлежит другому проекту",
                                "code": "project"}, 403)
                return False
        return True

    def _cached_project(self, project: str) -> bool:
        # Prefer the local session's roster. The general cache can be narrowed by a scoped request.
        server = getattr(self, "server", None)
        projects = getattr(server, "storage_projects", None)
        if projects is None:
            projects = getattr(server, "seen_projects", ())
        return bool(project and projects and project in projects)

    def _known_storage_project(self, project: str) -> bool:
        # Session-only routes. Reuse discovery, never run find_projects from a poll.
        if getattr(self.auth, "kind", "") != "session":
            self.send_json({"protocol": local_storage.PROTOCOL, "code": "endpoint",
                            "error": "этот путь доступен только сессии панели"}, 403)
            return False
        if self._cached_project(project):
            return True
        self.send_json({"protocol": local_storage.PROTOCOL, "code": "project",
                        "error": "проект не найден среди обнаруженных"}, 400)
        return False

    def _job_project(self, project: str) -> bool:
        # The console already has the /api/state project roster on reconnect.
        # Clients without it and scoped tokens keep the ordinary authorization.
        return (getattr(self.auth, "kind", "") == "session"
                and self._cached_project(project)) or self.need_project(project)

    def _known(self, project: str) -> bool:
        """Путь — только из списка обнаруженных проектов, не произвольная строка."""
        known = {p["path"] for p in find_projects(self.server.roots)}
        if project in known:
            return True
        self.send_json({"error": "проект не найден среди обнаруженных"}, 400)
        return False


# Идущие маршруты кнопки «Пройти»: ведёт их процесс панели, страница только смотрит.
ROUTES: dict = {}
ROUTES_LOCK = threading.Lock()


def _prune_routes() -> None:
    """Законченные маршруты держим, пока страница может их дочитать; старые — прочь.
    Вызывать под `ROUTES_LOCK`."""
    done = sorted((r for r in ROUTES.values() if r["run"].done_flag), key=lambda r: r["started"])
    for r in done[:-10]:
        ROUTES.pop(r["id"], None)


def task_acquire(task_id: str, project: str, resources: tuple = ("kb-write",),
                 kind: str = "route", on_queue=None, should_stop=None) -> bool:
    """Зарегистрировать маршрут как задачу и дождаться ресурсов.

    Маршрут держит `kb-write` всю длину, его шаги наследуют этот ресурс. Поэтому
    клон кода идёт параллельно, а второй писатель в базу встаёт в очередь.
    """
    task = TS.Task(id=task_id, project=os.path.realpath(project), resources=tuple(resources),
                   kind=kind, spec={"project": os.path.realpath(project), "cmd": "",
                                    "args": [], "kind": kind, "parent": ""})
    conflict = TASKS.preview(task)
    if conflict and on_queue:
        try:
            on_queue(conflict)
        except Exception:  # noqa: BLE001 — журнал не должен мешать ожиданию
            pass
    return TASKS.acquire(task, should_stop=should_stop)


def task_release(task_id: str) -> None:
    TASKS.release(task_id)


def route_start(project: str, sc_id: str, write: bool, resume: dict | None = None,
                lang: str = DEFAULT_LANG, net: str = "") -> dict:
    """Начать маршрут в процессе панели. → {route: id} или {error}.

    Закрытая вкладка маршрут больше не останавливает: он идёт здесь, а журнал прогона —
    тот же, что видно в консоли, — пишется в `.aurora/runs/<id>/`.
    """
    sc = RR.scenario(sys.modules[__name__], sc_id)
    if not sc:
        return {"error": f"маршрута «{sc_id}» нет в cockpit/scenarios.txt"}
    resources = RR.route_resources(sys.modules[__name__], sc, write)
    with ROUTES_LOCK:
        for r in ROUTES.values():
            if r["project"] != project or r["run"].done_flag:
                continue
            if r["run"].sc.get("id") == sc_id:
                return {"error": "этот маршрут уже идёт", "route": r["id"],
                        "scId": r["run"].sc.get("id"), "write": r["run"].write}
            hit = TS.resources_conflict(resources, getattr(r["run"], "resources", ("kb-write",)))
            if hit:
                return {"error": "маршрут не начат: %s уже держит %s"
                                 % (r["run"].sc.get("title") or r["run"].sc.get("id") or "маршрут", hit),
                        "conflict": {"run": r["id"], "conflict": hit}}
    for row in RR.route_live(project):
        if row.get("route") == sc_id:
            return {"error": "этот маршрут уже идёт вне этой панели: %s (pid %s, с %s)"
                             % (row.get("title") or sc_id, row.get("pid") or "?", row.get("since") or "?"),
                    "foreign": True, "scId": sc_id}
    held = RR.route_conflict(project, resources)
    if held:
        local = {r["id"] for r in ROUTES.values()
                 if r["project"] == project and not r["run"].done_flag}
        where = "" if held.get("run") in local else " вне этой панели"
        title = held.get("title") or held.get("route") or "маршрут"
        conflict = held.get("conflict") or "ресурс"
        if where:
            return {"error": "маршрут не начат: %s уже держит %s вне этой панели" % (title, conflict),
                    "foreign": True, "conflict": held}
        return {"error": "маршрут не начат: %s уже держит %s" % (title, conflict),
                "foreign": True, "conflict": held}
    run = RR.RouteRun(sys.modules[__name__], project, sc, write, lang=lang, resume=resume,
                      trigger="button", net=net)
    rid = run.run_id
    mark = "route-" + rid

    def worker():
        mark_running(mark, sc["title"], project, True)
        try:
            run.safe_run()          # исключение закрывает прогон записью, а не тишиной
        finally:
            mark_running(mark, "", project, False)
    with ROUTES_LOCK:
        ROUTES[rid] = {"id": rid, "project": project, "run": run, "started": time.time()}
        _prune_routes()
    threading.Thread(target=worker, daemon=True, name="aurora-route").start()
    return {"route": rid}


def route_register(run, project: str) -> None:
    """Маршрут, который ведёт не кнопка (расписание), — в тот же реестр: консоль проекта,
    открытая во время ночного прогона, подключается к его журналу, как к маршруту кнопки."""
    with ROUTES_LOCK:
        ROUTES[run.run_id] = {"id": run.run_id, "project": project, "run": run,
                              "started": time.time()}
        _prune_routes()         # маршруты расписания копились до перезапуска панели


# Пульс шага для Консоли (1.170.0). Ответ модели приходит целиком, и между ответами шаг
# молчит десятки минут; «выполняется» без изменений не отличало «ждёт модель» от «завис».
# Пульс собирает то, что известно наверняка: жив ли процесс, когда была последняя строка и
# какие запросы к моделям идут прямо сейчас (движок пишет их в папку прогона,
# `agent_core.pulse_begin`), — и выносит вердикт одним словом.
PULSE_QUIET = 60       # строка или ответ модели свежее — шаг «работает»
PULSE_LATE = 60        # запрос дольше своего срока на столько — «срок вышел»


def _pulse_files(job: dict) -> list:
    """Пульсы живых процессов шага из его папки прогона: `pulse-<pid>.json`."""
    from aurora_common import pid_alive
    folder = os.path.join(runs_dir(job["project"]), job.get("run_id") or "")
    try:
        names = os.listdir(folder)
    except OSError:
        return []
    out = []
    for name in names:
        if not (name.startswith("pulse-") and name.endswith(".json")):
            continue
        try:
            with open(os.path.join(folder, name), encoding="utf-8") as f:
                data = json.load(f)
        except (OSError, ValueError):
            continue
        pid = data.get("pid") if isinstance(data, dict) else None
        if isinstance(pid, int) and pid_alive(pid):
            out.append(data)
    return out


def job_pulse(job: dict, now: float = 0.0) -> dict:
    """Жив ли шаг и чего он ждёт. → {state, alive, running, quiet, calls, oldest, limit,
    where, answered, failed, answer_ago, watchdog, watchdog_in}.

    state: ok — работает (свежая строка или ответ модели); wait — ждёт ответа модели, и
    срок запроса не вышел; late — запрос идёт дольше своего срока; quiet — молчит, запросов
    к моделям нет; gone — процесса шага нет.
    """
    now = now or time.time()
    if job.get("paused"):
        started = job.get("started") or now
        return {"alive": True, "running": int(now - started),
                "quiet": int(now - (job.get("last_out") or started)),
                "calls": 0, "answered": 0, "failed": 0, "answer_ago": None,
                "rings": 0, "watchdog": True, "state": "paused",
                "pause_why": job.get("pause_why") or "",
                "paused_at": job.get("paused_at") or 0}
    if job.get("state") == "queued":
        started = job.get("queued_at") or job.get("started") or now
        return {"alive": False, "running": int(now - started),
                "quiet": int(now - (job.get("last_out") or started)),
                "calls": 0, "answered": 0, "failed": 0, "answer_ago": None,
                "rings": 0, "watchdog": False, "state": "queued",
                "queue_reason": job.get("queue_reason") or ""}
    proc = job.get("proc")
    alive = (proc is not None and proc.poll() is None) or (proc is None and bool(job.get("waiting")))
    started = job.get("started") or now
    quiet = max(0.0, now - (job.get("last_out") or started))
    calls, answered, failed, last_answer, rings = [], 0, 0, 0.0, 0
    for data in _pulse_files(job):
        calls += [c for c in data.get("inflight") or [] if isinstance(c, dict)]
        rings += int(data.get("rings") or 0)
        answered += int(data.get("answered") or 0)
        failed += int(data.get("failed") or 0)
        last_answer = max(last_answer, float(data.get("last_answer") or 0))
    out = {"alive": alive, "running": int(now - started), "quiet": int(quiet),
           "calls": len(calls), "answered": answered, "failed": failed,
           "answer_ago": int(now - last_answer) if last_answer else None,
           "rings": max(0, rings - len(calls)), "watchdog": bool(job.get("parent"))}
    oldest = min(calls, key=lambda c: float(c.get("since") or now)) if calls else None
    if oldest:
        name = oldest.get("name") or (f"№{oldest['n']}" if oldest.get("n") else "")
        out.update(oldest=int(now - float(oldest.get("since") or now)),
                   limit=int(float(oldest.get("limit") or 0)),
                   where=" · ".join(x for x in (str(oldest.get("subject") or ""), name,
                                                str(oldest.get("model") or "")) if x))
    if not alive:
        state = "gone"
    elif proc is None and job.get("waiting"):
        state = "wait"         # задание стоит в очереди за связью (диалог «встать в очередь»): процесса ещё нет
    elif quiet < PULSE_QUIET or (last_answer and now - last_answer < PULSE_QUIET):
        state = "ok"
    elif oldest:
        state = "wait" if not out["limit"] or out["oldest"] <= out["limit"] + PULSE_LATE \
            else "late"
    elif rings:
        state = "wait"         # вызов ждёт слот шлюза, паузу круга или конец карантина
    elif quiet < WD.QUIET:
        state = "ok"           # считает без моделей и молчит недолго
    else:
        state = "quiet"
        out["watchdog_in"] = int(max(0, WD.HARD - quiet))
    out["state"] = state
    return out


def pulse_of(job_id: str) -> dict | None:
    """Пульс идущего задания по id; нет задания или оно кончилось — None."""
    with JOBS_LOCK:
        job = JOBS.get(job_id or "")
    if not job or job.get("done"):
        return None
    return job_pulse(job)


def threads_all(lang: str = "", now: float = 0.0, *, projects=None) -> dict:
    """Потоки параллельной работы всех живых шагов — для кнопки в шапке: {slots, now, inflight, rows}.

    Каждый процесс шага кладёт в свой пульс слоты шага и выпавшие потоки с причиной
    (`agent_core.threads_now`); здесь они складываются. Запросы к моделям считаются у любого
    живого шага: Momus и одиночные ответы не объявляют пул потоков, но их вызовы видны.
    Карантин, срок которого вышел после записи пульса, уже не вычитается. Причина карантина —
    названием из таблицы причин движка на языке страницы."""
    import agent_core as AG
    now = now or time.time()
    with JOBS_LOCK:
        jobs = [j for j in JOBS.values() if not j.get("done")]
    if projects is not None:
        allowed = set(projects)
        jobs = [j for j in jobs if j.get("project") in allowed]
    out = {"slots": 0, "now": 0, "inflight": 0, "rows": []}
    # Разбор бота идёт в самом процессе панели, без папки прогона и пульса: его
    # активная реплика тоже запрос к модели, и её видно в шапке.
    with COACH_LOCK:
        out["inflight"] += len(COACH_BUSY)
    for job in jobs:
        for data in _pulse_files(job):
            # Запросы к моделям считаются у любого живого шага, даже если он не объявил
            # пул потоков: Momus, одиночный ответ Ask и другие вызовы идут без слотов,
            # но панель должна показать, что модель сейчас работает.
            out["inflight"] += len(data.get("inflight") or [])
            th = data.get("threads")
            if not isinstance(th, dict) or not th.get("slots"):
                continue
            rows = [r for r in th.get("rows") or [] if isinstance(r, dict)
                    and not (r.get("kind") == "down" and float(r.get("until") or 0) <= now)]
            for r in rows:
                cause = AG.CAUSES.get(str(r.get("why") or "")) or {}
                r["label"] = cause.get("label_en" if lang == "en" else "label", "")
            out["slots"] += int(th["slots"])
            out["now"] += int(th["slots"]) - sum(int(r.get("cut") or 0) for r in rows)
            out["rows"] += rows
    return out


def cron_pulse() -> dict | None:
    """Пульс шага, который сейчас идёт в цепочке расписания: его задание — у пункта цепочки."""
    sch = scheduler()
    cur = sch.current
    if not cur:
        return None
    now_item = next((it for it in cur.get("items") or [] if it.get("status") == "running"), None)
    return pulse_of((now_item or {}).get("job", ""))


def live_now() -> dict:
    """Что идёт на машине прямо сейчас — для Консоли: маршруты и команды всех проектов и
    цепочка расписания. Консоль показывала только задания выбранного проекта, и во время
    цепочки, идущей по другим, была пустой (1.167.0). Шаг маршрута приходит с родителем и
    рисуется внутри маршрута (1.231.3), а не отдельной равной карточкой."""
    def name(path: str) -> str:
        return config_value(read_text(os.path.join(path, "aurora.config.yaml")), "name") \
            or os.path.basename(path)
    with ROUTES_LOCK:
        routes = [r for r in ROUTES.values() if not r["run"].done_flag]
    out_routes = [{"id": r["id"], "project": r["project"], "name": name(r["project"]),
                   "title": r["run"].sc.get("title", ""), "scId": r["run"].sc.get("id", ""),
                   "write": r["run"].write, "trigger": r["run"].trigger,
                   "parent": getattr(r["run"], "parent", "") or "",
                   "started": r["started"], "bar": r["run"].bar}
                  for r in sorted(routes, key=lambda r: r["started"])]
    with JOBS_LOCK:
        jobs = [{"id": j["id"], "project": j["project"], "cmd": j["cmd"], "args": j["args"],
                 "started": j["started"], "lines": j.get("base", 0) + len(j["out"]),
                 "state": j.get("state", "running"), "parent": j.get("parent", ""),
                 "queue_reason": j.get("queue_reason", ""),
                 "paused": bool(j.get("paused")), "pause_why": j.get("pause_why", ""),
                 "paused_at": j.get("paused_at") or 0,
                 "resources": j.get("resources") or []}
                for j in JOBS.values() if not j["done"]]
    for j in jobs:
        j["name"] = name(j["project"])
    sch = scheduler()
    cron = None
    if sch.current:
        cur = CRON.brief(sch.current)
        items = cur.get("items") or []
        now = next((it for it in items if it.get("status") == "running"), None)
        cron = {"id": cur.get("id"), "name": cur.get("name"), "started": cur.get("started"),
                "done": sum(1 for it in items if it.get("status") not in ("pending", "running")),
                "total": len(items), "now": sch.item_label(now) if now else ""}
    return {"routes": out_routes, "jobs": sorted(jobs, key=lambda j: j["started"]), "cron": cron,
            "tasks": TASKS.snapshot()}


def route_live(rid: str, since: int) -> dict:
    """Что нового в маршруте с записи `since`: строки журнала, полоса хода, ожидание, итог."""
    with ROUTES_LOCK:
        r = ROUTES.get(rid)
    if not r:
        return {"error": "маршрут не найден — панель перезапускали, пока он шёл"}
    run = r["run"]
    entries, nxt = run.journal.since(since)
    out = {"id": rid, "entries": entries, "next": nxt, "done": run.done_flag,
           "bar": run.bar, "wait": run.wait, "job": run.job,
           "scId": run.sc.get("id"), "write": run.write,
           "pulse": None if run.done_flag else pulse_of(run.job)}
    if run.done_flag:
        out["result"] = {k: run.result.get(k) for k in
                         ("ok", "reason", "failed", "note", "steps", "found", "run_id")}
    return out


def route_action(rid: str, what: str) -> dict:
    with ROUTES_LOCK:
        r = ROUTES.get(rid)
    if not r or r["run"].done_flag:
        return {"error": "маршрут уже закончился"}
    if what == "stop":
        r["run"].stop.set()
    elif what == "wake":
        r["run"].wake.set()
    return {"ok": True}


def routes_live(project: str) -> list:
    with ROUTES_LOCK:
        return [{"id": r["id"], "scId": r["run"].sc.get("id"), "title": r["run"].sc.get("title", ""),
                 "write": r["run"].write, "started": r["started"],
                 "resources": list(getattr(r["run"], "resources", ()))}
                for r in ROUTES.values()
                if r["project"] == project and not r["run"].done_flag]


SCHED = None      # планировщик раздела «Cron»; поднимает его main(), тесты — scheduler()


def scheduler():
    """Планировщик расписания. Без main() (тесты, модуль из командной строки) — не запущенный:
    им можно сохранять задания и смотреть историю, но тикать он не будет."""
    global SCHED
    if SCHED is None:
        SCHED = CRON.Scheduler(sys.modules[__name__], lambda: find_projects(load_roots()))
    return SCHED


def cron_action(action: str, payload: dict, projects: list) -> dict:
    """Правка расписания из раздела «Cron». Ошибка — код для каталога строк раздела."""
    if not isinstance(payload, dict):
        return {"ok": False, "error": "bad_task"}
    tasks = CRON.load_tasks()
    tid = str(payload.get("id") or "")
    if action == "save":
        task, err = CRON.clean_task(sys.modules[__name__], payload.get("task") or {}, projects)
        if err:
            return {"ok": False, "error": err}
        tasks = [t for t in tasks if t["id"] != task["id"]] + [task]
        CRON.save_tasks(sorted(tasks, key=lambda t: (t["time"], t["name"].lower())))
        CRON.mark_past(task)
        return {"ok": True, "task": task}
    if action == "stop":
        # Останавливают идущую цепочку, а не задание: номер задания тут не нужен.
        return scheduler().stop()
    if tid.startswith("bot-"):
        # Бот — задание расписания, но живёт в файле проекта: включение пишется туда, а
        # правка и удаление — в разделе «Боты».
        bt = next((t for t in CRON.bot_tasks(projects) if t["id"] == tid), None)
        if not bt:
            return {"ok": False, "error": "no_task"}
        if action == "start":
            return scheduler().enqueue(tid, "manual")
        if action == "toggle":
            bot = BOTS.read(bt["project"], bt["bot"])
            on = bool(payload.get("enabled"))
            BOTS.write(bt["project"], bt["bot"], {**bot["meta"], "enabled": on}, bot["body"])
            if on:
                CRON.mark_bot_past({**bt, "enabled": True})
            return {"ok": True}
        return {"ok": False, "error": "bad_action"}
    if not any(t["id"] == tid for t in tasks):
        return {"ok": False, "error": "no_task"}
    if action == "delete":
        CRON.save_tasks([t for t in tasks if t["id"] != tid])
        return {"ok": True}
    if action == "toggle":
        for t in tasks:
            if t["id"] == tid:
                t["enabled"] = bool(payload.get("enabled"))
                if t["enabled"]:
                    CRON.mark_past(t)
        CRON.save_tasks(tasks)
        return {"ok": True}
    if action == "start":
        return scheduler().enqueue(tid, "manual")
    return {"ok": False, "error": "bad_action"}


REAPED: list = []                 # брошенные процессы прежних панелей, снятые на старте


def reap_orphans_on_start() -> None:
    """Снять брошенные процессы движка прежних панелей. Их вывод шёл в панель, которой
    больше нет: ответа никто не прочтёт, а место на шлюзе модели и замок базы они держат
    (07.10.2026 адаптер модели прожил так 3 ч 23 мин). Узнаются по метке панели в окружении
    (`watchdog.PANEL_MARK`): чужие процессы, прогоны из терминала и сама панель — не тронуты."""
    try:
        got = WD.reap_orphans(KIT)
    except Exception as e:  # noqa: BLE001 — уборка не роняет панель
        print(f"уборка брошенных процессов не прошла: {type(e).__name__}: {e}", flush=True)
        return
    REAPED.extend(got)
    for r in got:
        print(f"снят брошенный процесс прежней панели {r['panel']}: {r['what']} (pid {r['pid']})",
              flush=True)


def stop_jobs_on_exit() -> int:
    """Панель уходит — её задания уходят с ней, вместе с потомками (адаптер модели, git).

    Вывод задания идёт в трубу панели: без неё оно замолкает навсегда и умирает на первой
    же печати — но до этого, ожидая ответа модели, держит замок базы часами. 07.10.2026 так
    сирота `agent:extract` из прежней панели держал проект PRJ-A, а продолженная цепочка
    стояла «идёт» и ждала его. Снятый шаг продолженная цепочка повторяет с места остановки.
    → сколько заданий снято."""
    with JOBS_LOCK:
        procs = [j.get("proc") for j in JOBS.values() if not j.get("done") and j.get("proc")]
    live = []
    for proc in procs:
        try:
            if proc.poll() is None:
                live.append(proc.pid)
        except Exception:  # noqa: BLE001 — уходящая панель не падает на чужом процессе
            pass

    def one(pid):
        try:
            WD.stop_tree(pid)
        except Exception:  # noqa: BLE001
            pass

    # Каждому заданию — свои STOP_GRACE секунд на коммит; снимаем их одновременно, иначе время
    # выхода панели растёт с числом заданий, а новая панель при `--restart` ждёт старую ограниченно.
    workers = [threading.Thread(target=one, args=(pid,), daemon=True, name="aurora-stop")
               for pid in live]
    for t in workers:
        t.start()
    for t in workers:
        t.join()
    return len(live)


def finish_panel(srv) -> int:
    """Панель уходит: сперва отпустить порт, потом снять задания.

    Снятие заданий занимает до `STOP_GRACE` секунд (раннер фиксирует сделанное). Пока слушающий
    сокет не закрыт, порт занят, и новая панель из `--restart` получала бы «порт занят другой
    программой», а старая после этого уходила — человек оставался без панели.
    → сколько заданий снято."""
    try:
        srv.server_close()
    except Exception:  # noqa: BLE001 — выход не должен падать на сокете
        pass
    return stop_jobs_on_exit()


def wait_panel_exit(pid: int, timeout: float, step: float = 0.25) -> bool:
    """Ждать, пока прежняя панель (`--restart`) не умрёт. Её окно выхода — до `STOP_GRACE`
    секунд на задание, а не мгновение; опрос по адресу (`alive`) этого не видит: панель отвечает
    ещё до конца выхода, а потом перестаёт отвечать, пока держит порт. → умерла ли за срок."""
    from aurora_common import pid_alive
    end = time.time() + timeout
    while pid_alive(pid):
        if time.time() >= end:
            return False
        time.sleep(step)
    return True


# Сколько секунд раннер получает на фиксацию сделанного после SIGTERM, прежде чем снимут дерево.
STOP_GRACE = WD.STOP_GRACE
# Строка раннера о состоявшемся коммите агента: «Результат агента: … (abcd1234)».
AGENT_COMMIT_LINE = re.compile(r"^Результат агента:.*\([0-9a-f]{7,40}\)\s*$")


def stop_job(job_id: str, lang: str = "") -> dict:
    """Прервать прогон. Мягко, потом жёстко.

    Запрет на перезапуск панели при работающем прогоне без кнопки «прервать» — это
    тупик: человек не может ни перезапустить, ни остановить, и остаётся ждать часами.
    Прогон при этом устроен так, что прерывание безопасно: каждая карточка записывается
    отдельно, а раннер агента, получив SIGTERM, сам фиксирует сделанное коммитом агента
    (`agent_runner._on_stop`) — на это ему отведено `STOP_GRACE` секунд, потом снимается
    всё дерево процессов.
    """
    with JOBS_LOCK:
        job = JOBS.get(job_id)
    if not job:
        return {"error": "такого задания нет — возможно, оно уже закончилось"}
    strings = i18n_catalogue(lang or DEFAULT_LANG).get("strings") or {}

    def t(key):                    # ключи пишутся целиком: проверка каталога (kit_i18n) ищет их как t("…")
        return strings.get(key, key)
    if not job.get("done") and job.get("state") == "queued" and TASKS.cancel(job_id):
        with JOBS_LOCK:
            job["done"] = True
            job["state"] = "stopped"
            job["rc"] = -15
            job["finished"] = time.time()
            job_push(job, t("job.stopped"))
        return {"ok": True, "queued": True}
    with JOBS_LOCK:
        proc, cancel = job.get("proc"), job.get("cancel")
        if job.get("done") or (not proc and cancel is None):
            return {"error": "задание уже закончилось"}
        if not proc:
            # В ожидании запуска остановка отменяет и появление процесса.
            cancel.set()
            return {"ok": True}
    if job.get("paused"):
        # Приостановленному SIGTERM не дойдёт, пока его не разбудить. Снимаем паузу — и
        # только потом просим уйти, чтобы раннер успел зафиксировать сделанное.
        try:
            WD.resume_tree(proc.pid)
        except Exception:  # noqa: BLE001 — пауза не должна мешать остановке
            pass
        job["paused"] = False
    try:
        with JOBS_LOCK:
            if job.get("done") or proc.poll() is not None:
                return {"error": "задание уже закончилось"}
            proc.terminate()
            # Опрос может получить итог до ответа POST. Сигнал и отметка
            # остановки предшествуют публикации done под тем же замком.
            if cancel is not None:
                cancel.set()
        for _ in range(int(STOP_GRACE / 0.05)):
            if proc.poll() is not None:
                break
            time.sleep(0.05)
        if proc.poll() is None:
            WD.kill_tree(proc.pid)          # не ушёл сам: снимаем и потомков (адаптер модели, git)
            if proc.poll() is None:
                proc.kill()
    except OSError as e:
        return {"error": f"не удалось остановить: {e}"}
    with JOBS_LOCK:
        # Обещать коммит агента можно, только если он назвал его хеш: строку «Результат агента:»
        # раннер печатает и когда писать было нечего («прогон ещё ничего не писал»), и когда коммит
        # не удался. На Windows сигнал не доставляется, раннер старого проекта обработчика не имеет,
        # а sync и kb:* — не агент.
        said = any(AGENT_COMMIT_LINE.match(str(x)) for x in job["out"])
    with JOBS_LOCK:
        job_push(job, t("job.stopped_agent") if said else t("job.stopped"))
    return {"ok": True}


def restart_self(port: int) -> dict:
    """Поднять панель заново и умереть. Токен передаём новому процессу.

    Иначе открытая вкладка после перезапуска перестала бы работать: адрес тот же, токен
    другой. Токен от этого не становится слабее — его знает тот, кто и просит перезапуск,
    и наружу он по-прежнему не выходит.
    """
    entry = os.path.join(KIT, "aurora.py")
    if not os.path.isfile(entry):
        return {"error": "не найден aurora.py — перезапустите панель вручную"}
    # Новая версия должна стартовать на ЭТОМ интерпретаторе: иначе она умрёт на защите версии
    # Python, а старая панель умрёт следом, и человек останется без панели. Не стартует — ничего
    # не перезапускаем и не обещаем.
    try:
        probe = subprocess.run(
            [python_executable(), "-c", "import sys; sys.path.insert(0, sys.argv[1]); import aurora_common",
             os.path.join(KIT, "scripts")],
            cwd=KIT, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=20,
            stdin=subprocess.DEVNULL)
    except (OSError, subprocess.SubprocessError):
        probe = None                     # проба не вышла — не мешаем перезапуску
    # Любой ненулевой код значит, что новая aurora_common не импортируется: 2 — защита версии
    # Python, 1 — синтаксис, 3 — падение при импорте.
    if probe is not None and probe.returncode != 0:
        tail = failure_tail(probe.stderr or probe.stdout)
        return {"error": restart_probe_failure(tail, probe.returncode)}
    env = dict(os.environ, AURORA_COCKPIT_TOKEN=TOKEN)
    try:
        subprocess.Popen([python_executable(), entry, "cockpit", "--port", str(port),
                          "--restart", "--force", "--no-browser"],
                         cwd=KIT, env=env, start_new_session=True,
                         stdin=subprocess.DEVNULL,
                         stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    except OSError as e:
        return {"error": f"не удалось запустить новую панель: {e}"}
    return {"ok": True, "wait": "панель поднимется через пару секунд"}


SESSION = os.path.join(KIT, "cockpit", ".session.json")
# Что панель запустила и что ещё не кончилось. На диске, а не только в памяти: перед
# перезапуском об этом надо знать ДРУГОМУ процессу — тому, который собирается убить
# работающий. Вывод прогона идёт в трубу панели, и когда панель умирает, прогон умирает
# следом: ночной разбор базы теряется от одного обновления кита.
RUNNING = os.path.join(KIT, "cockpit", ".running.json")


def _running_lock():
    """Замок записей «что идёт»: читать-менять-писать из потоков панели, Cron и второй панели не теряет отметки
    друг друга (BL-SEC-25). Файл замка — рядом с `.running.json`, в `.gitignore` кита."""
    import aurora_fs
    return aurora_fs.FileLock(RUNNING + ".lock", timeout=10, optional=True)


def _update_running(change) -> None:
    """Прочитать записи «что идёт», изменить (`change(rows)` → новые записи или `None` — файл больше не нужен) и записать
    целиком, под замком. Замок не дался за 10 с (держит зависший процесс) — запись идёт без него, со строкой в stderr:
    потерять отметку «идёт» хуже, чем рискнуть гонкой, как было до замка."""
    import aurora_fs

    def work():
        rows = change(aurora_fs.read_state(RUNNING, {}, strict=True))     # не прочиталось — не затирать чужие отметки
        if rows is None:
            os.remove(RUNNING)
        else:
            aurora_fs.write_json(RUNNING, rows, indent=None)
    try:
        try:
            with _running_lock():
                work()
        except aurora_fs.LockTimeout as e:
            print(f"записи «что идёт»: {e} — пишу без замка", file=sys.stderr)
            work()
    except OSError:
        pass


def mark_running(job_id: str, name: str, project: str, on: bool) -> None:
    def change(rows):
        if on:
            # `panel` — процесс панели, что ведёт работу: новая панель снимает только записи
            # мёртвых панелей (`drop_dead_running`), а не чужие живые.
            rows[job_id] = {"cmd": name, "project": os.path.basename(project or ""),
                            "since": utc_stamp(), "panel": os.getpid()}
        else:
            rows.pop(job_id, None)
        return rows
    _update_running(change)


def drop_dead_running() -> None:
    """Снять записи «идёт», чья панель умерла; записи живых панелей — оставить.

    Записи без `panel` (до 1.162.0) и записи мёртвых процессов — следы падения: без
    уборки они навсегда запретили бы перезапуск («идёт работа»). Запись живой панели —
    не след: её работа действительно идёт, и стирать её значит ослепить ту панель.
    """
    from aurora_common import pid_alive

    def change(rows):
        live = {k: v for k, v in rows.items() if isinstance(v, dict) and v.get("panel")
                and v["panel"] != os.getpid() and pid_alive(int(v["panel"]))}
        return live or None
    _update_running(change)


def sweep_state_tmp() -> list:
    """Убрать осиротевшие временные файлы записи в папках состояния панели (кит `cockpit/` и `~/.aurora`): след
    убитого посреди записи процесса. Старше часа и только по маскам своих временных имён; свежие не трогаются."""
    import aurora_fs
    gone = []
    for folder in (os.path.dirname(RUNNING), CRON.home(), os.path.join(CRON.home(), "cron-runs"),
                   os.path.join(KIT, "local")):
        gone += aurora_fs.sweep_tmp(folder, patterns=("*.aurora-tmp", "*.json.tmp"))
    return gone


def running_now() -> dict:
    import aurora_fs
    return aurora_fs.read_state(RUNNING, {})


def write_session(port: int, url: str = "") -> None:
    """Куда стучаться, если панель уже работает.

    Второй процесс сам токена не придумает: без этого файла «открой уже запущенную панель»
    невозможно — только убить и поднять заново, потеряв то, что человек в ней открыл. Токен
    в файле, а не в адресе: адрес с кодом одноразовый, а файл читает только владелец. Файл
    создаётся сразу с правами 0600 и подменяется целиком — окна, когда он уже записан, но
    ещё открыт всем, нет (на Windows права POSIX не действуют, там защищает профиль).
    """
    base = f"http://127.0.0.1:{port}/"
    row = {"port": port, "url": url or base, "pid": os.getpid(), "kit": kit_version(),
           "auth": "code", "token": TOKEN}
    try:
        import aurora_fs
        aurora_fs.write_json(SESSION, row, indent=None, mode=0o600)        # файл рождается с правами 0600
    except OSError:
        pass


def read_session() -> dict:
    try:
        with open(SESSION, encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return {}


def session_token(sess: dict) -> str:
    """Токен работающей панели: из файла или, у панели до 1.171, из прежнего адреса `?t=`."""
    return str(sess.get("token") or "") or str(sess.get("url") or "").partition("?t=")[2]


def panel_request(sess: dict, path: str, method: str = "GET", timeout: float = 2):
    """Запрос к работающей панели с её токеном заголовком; None — не ответила."""
    port = int(sess.get("port") or 0)
    if not port:
        return None
    req = urllib.request.Request(
        f"http://127.0.0.1:{port}{path}", method=method,
        data=b"{}" if method == "POST" else None,
        headers={"X-Aurora-Token": session_token(sess), "Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return json.load(r)
    except Exception:  # noqa: BLE001
        return None


def alive(url: str, token: str = "") -> bool:
    """Отвечает ли по этому адресу именно панель, а не чужая программа на том же порту."""
    base, _, legacy = url.partition("?t=")      # адрес прежних панелей нёс токен в строке
    # Токен уходит только на петлю: хост из файла сессии не берём, нужен лишь порт.
    try:
        port = urlparse(base).port
    except ValueError:
        port = None
    if not port:
        return False
    req = urllib.request.Request(f"http://127.0.0.1:{port}/api/ping",
                                 headers={"X-Aurora-Token": token or legacy})
    try:
        with urllib.request.urlopen(req, timeout=2) as r:
            return json.load(r).get("app") == "aurora-cockpit"
    except Exception:  # noqa: BLE001
        return False


OPEN_PREFIX = "aurora-open-"
OPEN_FILE_TTL = LAUNCH_TTL + 30      # файл-переход живёт чуть дольше кода в нём


def direct_open() -> bool:
    """Открывать адрес браузеру напрямую, без файла-перехода.

    Явный выбор: `AURORA_COCKPIT_OPEN=direct` или `=file`. Без него — прямое открытие на macOS и
    Windows (личные машины) и в WSL: файл-переход там открывается программой, назначенной на
    `.html` (нередко редактором), а не браузером. Файл-переход — на Linux."""
    choice = (os.environ.get("AURORA_COCKPIT_OPEN") or "").strip().lower()
    if choice in ("direct", "file"):
        return choice == "direct"
    if sys.platform in ("darwin", "win32"):
        return True
    try:
        return "microsoft" in platform.release().lower()
    except Exception:  # noqa: BLE001
        return False


def open_in_browser(url: str) -> bool:
    """Открыть адрес с кодом входа так, чтобы код не попал в аргументы процесса браузера.

    Прямой вызов `webbrowser.open` с адресом кладёт его в `argv` программы «открыть», а его
    видит любой пользователь общей машины (`ps`) — и забирает код раньше браузера. Поэтому
    браузеру передаётся путь к файлу: папка 0700 (создаёт `mkdtemp`), файл 0600, в нём переход
    на адрес панели. Код после обмена бесполезен; файл убирается по таймеру и при следующем
    открытии (запуск, после которого процесс сразу завершается, таймера не дождётся).

    Файл-переход там, где браузер не видит локальный путь панели, не открывается: Firefox и
    Chromium из snap (свой /tmp) и браузер Windows при панели в WSL. Для них адрес открывается
    напрямую (код одноразовый и живёт две минуты; в `argv` он виден — на личной машине это
    приемлемо): на macOS, Windows и в WSL выбор автоматический, на Linux — `AURORA_COCKPIT_OPEN=direct`;
    `AURORA_COCKPIT_OPEN=file` возвращает файл-переход. Если вкладка не показала панель, откройте
    адрес из консоли."""
    from html import escape
    if direct_open():
        return bool(webbrowser.open(url))
    root = tempfile.gettempdir()
    try:
        for name in os.listdir(root):               # прежние файлы: код в них давно истёк
            old = os.path.join(root, name)
            if name.startswith(OPEN_PREFIX) and time.time() - os.path.getmtime(old) > 600:
                shutil.rmtree(old, ignore_errors=True)
    except OSError:
        pass
    try:
        folder = tempfile.mkdtemp(prefix=OPEN_PREFIX)
        page = os.path.join(folder, "open.html")
        fd = os.open(page, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write('<!doctype html><meta charset="utf-8">'
                    f'<meta http-equiv="refresh" content="0;url={escape(url, quote=True)}">'
                    f'<script>location.replace({json.dumps(url)})</script>'
                    f'<a href="{escape(url, quote=True)}">Aurora</a>')
    except OSError:
        return False                                # адрес и так напечатан в консоли
    cleaner = threading.Timer(OPEN_FILE_TTL, shutil.rmtree, args=(folder,),
                              kwargs={"ignore_errors": True})
    cleaner.daemon = True
    cleaner.start()
    return bool(webbrowser.open(Path(page).as_uri()))


def reopen_url(sess: dict) -> str:
    """Адрес для входа в уже работающую панель. Новая панель выдаёт код заново; панель до
    1.171 кода не знает — её адрес с токеном прежний, как и был."""
    if sess.get("auth") != "code":
        return str(sess.get("url") or "")
    got = panel_request(sess, "/api/launch", "POST") or {}
    code = got.get("code")
    return f"http://127.0.0.1:{int(sess['port'])}/?c={code}" if code else ""


def main() -> int:
    # Адрес панели одноразовый: без кода из него её не открыть. Когда вывод перенаправлен —
    # запуск из IDE, из скрипта, из ассистента — буфер stdout держит адрес у себя, и
    # человек видит молчащую команду вместо ссылки.
    try:
        sys.stdout.reconfigure(line_buffering=True)
    except (AttributeError, ValueError):
        pass
    ap = argparse.ArgumentParser(description="Панель управления Aurora")
    ap.add_argument("--port", type=int, default=8787)
    ap.add_argument("--roots", nargs="*", default=None,
                    help="где искать проекты на этот запуск; без него — сохранённый список "
                         f"({ROOTS_FILE}), а при первом старте папка рядом с kit'ом")
    ap.add_argument("--add-root", metavar="PATH", action="append",
                    help="добавить папку в сохранённый список поиска и запуститься")
    ap.add_argument("--no-browser", action="store_true")
    ap.add_argument("--restart", action="store_true",
                    help="остановить уже работающую панель и поднять заново")
    ap.add_argument("--force", action="store_true",
                    help="перезапустить, даже если идёт прогон (он будет прерван)")
    a = ap.parse_args()

    prev = read_session()
    if a.restart and prev.get("pid") and alive(prev.get("url", ""), session_token(prev)):
        # Вывод прогона идёт в трубу панели: убьём панель — прогон умрёт следом, когда
        # в следующий раз что-нибудь напечатает. Ночной разбор базы теряется от одного
        # обновления кита, и человек узнаёт об этом по «задание шага потеряно».
        busy = running_now()
        if busy and not a.force:
            print("Панель не перезапущена: сейчас идёт работа.\n", file=sys.stderr)
            for row in busy.values():
                print(f"  {row.get('cmd')} · проект {row.get('project') or '—'} · "
                      f"с {local_view(row.get('since'))}", file=sys.stderr)
            print("\nПерезапуск убьёт эти прогоны: их вывод идёт в панель, и без неё они\n"
                  "останавливаются на первой же строке. Дождитесь конца или, если это\n"
                  "осознанное решение: aurora.py cockpit --restart --force",
                  file=sys.stderr)
            return 2
        try:
            os.kill(prev["pid"], signal.SIGTERM)
            # Уходя, панель до STOP_GRACE секунд ждёт коммитов заданий: ждём смерти процесса,
            # а не молчания по адресу — иначе порт ещё занят, и новая панель в него не встанет.
            if wait_panel_exit(prev["pid"], STOP_GRACE + 10):
                print(f"Прежняя панель остановлена (pid {prev['pid']}).")
            else:
                print(f"Прежняя панель (pid {prev['pid']}) не ушла за {int(STOP_GRACE + 10)} с.",
                      file=sys.stderr)
        except OSError as e:
            print(f"Не удалось остановить прежнюю панель: {e}", file=sys.stderr)

    # Метка панели — в окружении: её наследуют задания и их потомки (адаптер модели, git).
    # По ней следующая панель узнаёт процессы, брошенные этой, если она упадёт.
    os.environ[WD.PANEL_MARK] = str(os.getpid())
    threading.Thread(target=reap_orphans_on_start, daemon=True, name="aurora-reap").start()

    # После падения в списке остаются мёртвые записи — новая панель начинает с чистого.
    # Но только с записей мёртвых панелей: 7.10.2026 вторая панель (проверка разработчика
    # с другим HOME) стёрла файл целиком посреди ночной цепочки — работающая панель
    # потеряла отметки «что идёт», и цепочка выглядела законченной.
    drop_dead_running()
    sweep_state_tmp()
    try:
        srv = ThreadingHTTPServer(("127.0.0.1", a.port), Handler)
    except OSError as e:
        if e.errno not in (48, 98, 10048):        # EADDRINUSE на macOS, Linux, Windows
            raise
        url = (reopen_url(prev)
               if prev.get("url") and alive(prev["url"], session_token(prev)) else "")
        if url:
            print(f"Панель уже работает на порту {prev.get('port', a.port)} — открываю её.")
            print(f"\n  {url}\n")
            if prev.get("auth") == "code":
                print("Адрес одноразовый: код в нём живёт две минуты и работает один раз.")
            print("Перезапустить (например, после обновления kit): "
                  "aurora.py cockpit --restart")
            if not a.no_browser:
                open_in_browser(url)
            return 0
        print(f"Порт {a.port} занят другой программой.\n"
              f"  Свободный порт:  aurora.py cockpit --port {a.port + 1}\n"
              f"  Или перезапуск:  aurora.py cockpit --restart", file=sys.stderr)
        return 1
    roots = load_roots(a.roots)
    # Лаунчер проекта зовёт панель со своей папкой: она должна пополнять список, а не
    # подменять его — иначе панель, запущенная из проекта, перестаёт видеть остальные.
    for extra in (a.add_root or []):
        extra = norm(extra)
        if os.path.isdir(extra) and extra not in roots:
            roots.append(extra)
            if not a.roots:
                save_roots(roots)
    srv.roots = roots
    url = f"http://127.0.0.1:{a.port}/?c={issue_launch_code()}"
    print(f"Aurora Cockpit · kit {kit_version()}")
    print(f"Проекты ищу в: {', '.join(srv.roots)}")
    print(f"\n  {url}\n")
    print("Адрес одноразовый: код в нём живёт две минуты и работает один раз; токен сессии")
    print("страница получает в обмен и держит в памяти. Новая ссылка — `aurora.py cockpit`.")
    print("Остановить — Ctrl+C.")
    write_session(a.port)
    # Реестр собираем сразу, в фоне: после обновления кита его кэш недействителен, и без
    # этого первый же запрос страницы висел, пока `--help` обходил все скрипты.
    threading.Thread(target=registry, daemon=True).start()
    # Расписание тикает в этом процессе: панель не запущена — цепочки не идут.
    global SCHED
    SCHED = CRON.Scheduler(sys.modules[__name__], lambda: find_projects(srv.roots))
    SCHED.start()
    restored = restore_queued_jobs()
    if restored:
        print(f"Восстановлено задач из очереди: {len(restored)}")
    # Автоматика Git проектов — тоже в этом процессе, как и расписание.
    global GITAUTO
    GITAUTO = GITA.GitAuto(sys.modules[__name__], lambda: find_projects(srv.roots))
    GITAUTO.start()
    # Сторож: шаг маршрута или цепочки, зависший после обрыва связи, снимается и
    # перезапускается — ночью «Прервать» нажать некому.
    WD.Watchdog(sys.modules[__name__]).start()
    # Фоновая проверка соединений — ведёт панель: пока она работает, состояние в файле на машине свежее
    # интервала проверки. Проверка выключена (по умолчанию) — ход ничего не делает.
    try:
        net_service().start_monitor()
    except Exception:  # noqa: BLE001 — связь — подсказка, панель из-за неё не падает
        pass
    # Здоровье всех проектов — один раз на старте; дальше страница берёт его из памяти.
    threading.Thread(target=warm_health, args=(lambda: find_projects(srv.roots),),
                     daemon=True, name="aurora-health").start()
    if not a.no_browser:
        threading.Timer(0.5, open_in_browser, args=(url,)).start()
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))
    try:
        srv.serve_forever()
    except (KeyboardInterrupt, SystemExit):
        print("\nОстановлено.")
    finally:
        stopped = finish_panel(srv)
        if stopped:
            print(f"Сняты задания панели: {stopped} — продолженная цепочка повторит их шаги.")
        if read_session().get("pid") == os.getpid():
            try:
                os.remove(SESSION)
            except OSError:
                pass
    return 0


if __name__ == "__main__":
    sys.exit(main())

#!/usr/bin/env python3
"""path_budget.py — хватит ли путей проекта на Windows, macOS и Linux (фреймворк «Аврора»).

Проект — git-репозиторий, и его открывают на разных компьютерах. Путь файла, который
на одном создаётся, на другом не создаётся совсем:

  Windows  — весь путь до 259 знаков (MAX_PATH 260 вместе с завершающим нулём), папка — до 247,
             имя — до 255 знаков UTF-16; это, пока в системе не включены длинные пути;
  macOS    — путь до 1023 байт (PATH_MAX 1024 с нулём), имя — до 255 знаков UTF-16, как у Windows
             (проверено на APFS: имя из 255 «я» создаётся, из 256 — нет);
  Linux    — путь до 4095 байт, имя — до 255 БАЙТ UTF-8: кириллица занимает два байта на букву,
             то есть около 127 букв. Имя, которое macOS создал, а Linux не примет, ломает
             `git clone` на Linux, поэтому байтовый предел проверяется тоже, и назван Linux.

Корень проекта у людей разный: на Windows у коллеги он обычно `C:\\Users\\<имя>\\Documents\\…`,
длиннее, чем на Mac владельца. Поэтому проверка считает не только эту машину, но и
консервативную модель каждой системы: корень Windows, если ОС не Windows, —
`C:\\Users\\username\\Documents\\Projects\\<имя папки проекта>` (константа `WIN_ASSUMED_ROOT`,
не настройка файла; она показана в каждом сообщении).

Проверка ничего не меняет и никого не останавливает: путь, который владелец записал в свой
конфиг, не ограничивается и не «исправляется» — о нём только сообщается, строкой конфига,
длиной, пределом, системой и тем, что из-за этого не загрузится. Без сети, чтение папок —
`os.scandir`, потолок числа файлов `SCAN_FILES_MAX`; упёрлись — результат помечен «проверено частично».

  python3 .aurora/scripts/path_budget.py            # проверка и список строк
  python3 .aurora/scripts/path_budget.py --json

Полный обход web-дерева — отдельный явный вход (ADR-073 п. 9 и п. 12, RFC 0020 §4.1):

  python3 scripts/path_budget.py --full-site        # из каталога проверяемого проекта

Единственный вход полного прохода — прямой локальный запуск этого скрипта с флагом.
Панель (`GET /api/paths`, `POST /api/setup`), командный диспетчер и запуск команды,
доступный с `remote:write`, полного обхода не получают: они входят с отметкой входа
и сохраняют интерактивные потолки. Предикат `full_site_admitted` истинен тогда и
только тогда, когда режим запрошен флагом на этом CLI; ни локальный адрес запроса,
ни право записи, ни переданный аргумент не заменяют прямой запуск. Допущенный полный
режим снимает интерактивные потолки для обхода web-дерева — счётчик файлов, срок и
глубину; для прочих папок интерактивные границы остаются. Полный проход
только читает: он не мигрирует зеркало, не восстанавливает публикацию и не трогает
состояние или блокировки. При идущем прогоне web-зеркала или незавершённой публикации
он отказывает, а не выдаёт частичный обход за полный.

Панель: `kit:paths`
В отчётах и рекомендациях называйте эту команду так, как она называется в панели
и в реестре, — а не путём к скрипту: человек нажимает кнопку, а не набирает python3.
"""
from __future__ import annotations
import aurora_common  # noqa: F401 — защита версии Python: на старом — понятный текст, а не traceback

import ast
import os
import re
import sys
import time
import types
import unicodedata
from collections import Counter
from dataclasses import asdict, dataclass, field

# ------------------------------------------------------------------ пределы систем

SYSTEMS = ("windows", "macos", "linux")
LABEL = {"windows": "Windows", "macos": "macOS", "linux": "Linux"}
WIN_PATH = 259          # путь файла: MAX_PATH 260 включает завершающий нуль
WIN_DIR = 247           # папку без длинных путей создают, пока путь ≤ MAX_PATH − 12 (место под имя 8.3)
WIN_NAME = 255          # одно имя, знаки UTF-16
MAC_PATH = 1023         # PATH_MAX 1024 включает завершающий нуль
LIN_PATH = 4095
NAME_BYTES = 255        # одно имя Linux, байты UTF-8
# Имя: Windows и macOS считают знаки UTF-16 (`name_units`), Linux — байты UTF-8 (`name_bytes`).
LIMITS = {"windows": {"path": WIN_PATH, "dir": WIN_DIR, "name": WIN_NAME},
          "macos": {"path": MAC_PATH, "dir": MAC_PATH, "name": WIN_NAME},
          "linux": {"path": LIN_PATH, "dir": LIN_PATH, "name": NAME_BYTES}}

# Корень проекта, каким его считает проверка, когда система — не эта машина. Константа кода,
# а не настройка: у коллеги корень другой, и «правильного» значения нет — есть разумное допущение.
WIN_ASSUMED_ROOT = "C:\\Users\\username\\Documents\\Projects"
MAC_ASSUMED_ROOT = "/Users/username/Documents/Projects"
LIN_ASSUMED_ROOT = "/home/username/Projects"
ASSUMED_BASE = {"windows": WIN_ASSUMED_ROOT, "macos": MAC_ASSUMED_ROOT, "linux": LIN_ASSUMED_ROOT}

try:
    from sources_core import SERVICE_RE         # служебные файлы зеркала — тот же список, что у синка и аудита
except Exception:  # noqa: BLE001 — нет общей части синка: хотя бы состояние синка
    SERVICE_RE = re.compile(r"(sync_state|update_log)")
SCAN_FILES_MAX = 60000  # файлов за одну проверку, все папки вместе; дальше — «проверено частично»
SCAN_SECONDS = 8.0      # и срок обхода: подвисший диск или бесконечное дерево не задерживают запуск; дальше — то же
SCAN_MAX_DEPTH = 64     # глубина от корня папки за одну интерактивную проверку; дальше — «проверено частично»

# ------------------------------------------------------------- полный обход web-дерева
# Полный режим (ADR-073 п. 12, RFC 0020 §4.1, карточка 0020 AC-3/AC-5) снимает интерактивные
# потолки только для обхода web-дерева: счётчик файлов, срок обхода и предел глубины. Потолки
# выше остаются границами интерактивной проверки и в полном режиме для всех прочих папок.
# Бюджеты приёмки (≤60 с и ≤200 МиБ RSS на 100k) — измерение карточки AC-3, а не предел кода:
# здесь нет второго комплекта чисел, который можно разойтись с интерактивным.
WEB_KINDS = ("site", "pages")   # web-дерево: выгрузка сайта; `tree` — зеркало вики, не web
# Отметка входа: панель и её прогоны ставят в окружение дочернего процесса эти переменные.
# Прямой запуск из терминала их не имеет — только он и даёт допуск. Читаются у входа в `main()`,
# а не внутри обхода: подменить их данными запроса или аргументом команды нельзя.
PANEL_ENTRY_ENVS = ("AURORA_PANEL_PID", "AURORA_RUN_DIR")
# Локальное состояние прогона web-зеркала: по нему полному проходу отказывает busy или recovery.
STATE_DIR = os.path.join(".aurora", "state")
LOCK_NAME = "web-sync.lock"
try:
    from aurora_common import WEB_RECOVERY_REQUIRED, WEB_PUBLICATION_PENDING
except Exception:  # noqa: BLE001 — нет общей части: формулировки свои, смысл тот же
    WEB_RECOVERY_REQUIRED = "требуется восстановление резерва веб-зеркала"
    WEB_PUBLICATION_PENDING = ".web-publication-pending"


def current_system() -> str:
    return "windows" if os.name == "nt" else "macos" if sys.platform == "darwin" else "linux"


def measure(system: str, text: str) -> int:
    """Длина строки в единицах системы: знаки UTF-16 у Windows, байты UTF-8 у macOS и Linux.

    Это единицы ПУТИ. Имя считается иначе: знаки UTF-16 у Windows и macOS, байты — только у Linux."""
    if text.isascii():
        return len(text)
    if system == "windows":
        return len(text.encode("utf-16-le", "surrogatepass")) // 2
    return len(text.encode("utf-8", "surrogateescape"))


def nfc(text: str) -> str:
    return unicodedata.normalize("NFC", text)


def root_models(root: str, current: str | None = None, roots: dict | None = None) -> dict:
    """{система: корень проекта}: у системы этой машины — настоящий путь, у остальных — допущение.

    `roots` задаёт корни целиком (проверки и разбор чужого случая); остальное достраивается."""
    current = current or current_system()
    real = os.path.abspath(root)
    name = os.path.basename(real.rstrip("/\\")) or "project"
    out = {}
    for system in SYSTEMS:
        sep = "\\" if system == "windows" else "/"
        out[system] = (real if system == current
                       else ASSUMED_BASE[system] + sep + name)
    out.update(roots or {})
    return out


# ------------------------------------------------------------------ что нашли

@dataclass(repr=False)
class Finding:
    """Одна строка конфига, у которой на какой-то системе не хватает места.

    `level`: `fail` — это уже есть на диске или заведомо не поместится; `risk` — худший случай
    по правилам именования выгрузки, на диске его может ещё не быть. `kind`: `path` — путь
    файла, `dir` — путь папки (Windows создаёт папку по более строгому пределу), `name` — одно
    имя, `prefix` — папка источника настолько длинна, что в неё не поместится даже самый короткий файл.
    `system`: Windows | macOS | Linux | «Windows, macOS и Linux» (имя в знаках UTF-16: не поместится нигде);
    `system_id`: windows | macos | linux | all.
    """
    key: str                # строка для формы: `root:<page_id>`, `web:<адрес>`, `sources:<id>`, `path:<ключ>`…
    line: str               # понятное название строки конфига
    source: str             # источник: Confluence, Web, Jira, База знаний, Папка…
    system: str             # Windows | macOS | Linux | Windows, macOS и Linux
    kind: str               # path | dir | name | prefix
    level: str              # fail | risk
    length: int             # посчитанная длина
    limit: int              # предел системы
    count: int = 0          # сколько файлов затронуто (для fail)
    sample: str = ""        # самый длинный путь или имя, укороченное
    root: str = ""          # корень проекта, от которого считали
    root_len: int = 0
    cfg_line: int = 0       # строка aurora.config.yaml; 0 — не нашлась
    extra: dict = field(default_factory=dict)
    where: list = field(default_factory=list)   # та же строка частями без слов: ключи конфига и номера пунктов с нуля
    system_id: str = ""     # windows | macos | linux | all (имя в знаках UTF-16: везде) — для страницы, без слов

    def __repr__(self) -> str:      # коротко: корень в сотни знаков не должен забивать вывод ошибок
        return (f"Finding({self.key}, {self.system_id}, {self.kind}, {self.level}, "
                f"{self.length}/{self.limit}, n={self.count})")

    def as_dict(self) -> dict:
        return asdict(self)

    def api(self) -> dict:
        """Для страницы: без русских подписей (`line`, `source`) — слова она берёт из каталога языка."""
        out = asdict(self)
        out.pop("line", None)
        out.pop("source", None)
        out["system"] = out.pop("system_id")
        return out


class Tally:
    """Длины путей в папке: гистограммы по файлам и папкам и самые длинные имена.

    Пути считаются внутри папки (от неё, с «/»), а длина целого пути получается прибавлением
    корня и самой папки — так одну папку можно мерить для корней разных систем, не обходя заново.
    """

    def __init__(self):
        self.files = 0
        self.pages = 0                  # файлы-страницы (`.md`, кроме служебных): есть ли в зеркале что мерить
        self.w: Counter = Counter()     # длина файла внутри папки, знаки UTF-16
        self.b: Counter = Counter()     # то же, байты UTF-8
        self.dw: Counter = Counter()    # длина вложенных папок, знаки UTF-16
        self.name_w = (0, "")
        self.name_b = (0, "")
        self.long_w = (0, "")
        self.long_b = (0, "")

    def add(self, rel: str, name: str, is_dir: bool) -> None:
        w, b = measure("windows", rel), measure("macos", rel)
        nw, nb = measure("windows", name), measure("macos", name)
        if nw > self.name_w[0]:
            self.name_w = (nw, name)
        if nb > self.name_b[0]:
            self.name_b = (nb, name)
        if is_dir:
            self.dw[w] += 1
            return
        self.files += 1
        self.pages += 1 if name.endswith(".md") and not name.startswith(".") and not SERVICE_RE.search(name) else 0
        self.w[w] += 1
        self.b[b] += 1
        if w > self.long_w[0]:
            self.long_w = (w, rel)
        if b > self.long_b[0]:
            self.long_b = (b, rel)

    def merge(self, other: "Tally") -> None:
        """Прибавить сводку другой папки (того же корня): так считается «всё, кроме корней Confluence»."""
        self.files += other.files
        self.pages += other.pages
        for mine, theirs in ((self.w, other.w), (self.b, other.b), (self.dw, other.dw)):
            mine.update(theirs)
        for attr in ("name_w", "name_b", "long_w", "long_b"):
            if getattr(other, attr)[0] > getattr(self, attr)[0]:
                setattr(self, attr, getattr(other, attr))

    @staticmethod
    def over(hist: Counter, limit: int) -> int:
        return sum(n for length, n in hist.items() if length > limit)


class Scan:
    """Итог обхода папки: общая сводка, сводки по верхним уровням, обрыв по потолку."""

    def __init__(self):
        self.exists = False
        self.total = Tally()
        self.tops: dict = {}
        self.partial = False
        self.unreadable = 0


def owner_top(name: str) -> str:
    """Верхний уровень зеркала вики: папка страницы, её файл и её `_assets` — одна страница."""
    if name.endswith(".md"):
        name = name[:-3]
    return name[:-7] if name.endswith("_assets") else name


def scan(folder: str, tops: bool = False, left: list | None = None, deadline: float | None = None,
         max_depth: int | None = None) -> Scan:
    """Обойти папку и посчитать длины. Ссылки не раскрываются; обход детерминирован (имена по порядку).

    `left` — общий счётчик оставшихся файлов (`[число]`) на все папки одной проверки: кончился —
    обход останавливается, результат помечен `partial`; так же — когда вышел срок `deadline` (`time.monotonic()`).
    `left = [None]` — счётчика нет: обход идёт до конца папки (полный проход web-дерева).
    `tops` — отдельно по первому уровню.
    `max_depth` — глубина от корня папки: глубже не заходим, и обход помечен `partial`.
    Все три границы задаёт вызывающий: интерактивная проверка передаёт `SCAN_FILES_MAX`,
    `SCAN_SECONDS` и `SCAN_MAX_DEPTH`, а допущенный полный проход web-дерева (ADR-073 п. 12)
    передаёт счётчик без предела, `deadline=None` и `max_depth=None`. Обход без `max_depth`
    в глубину не ограничен; `partial` при этом ставится только на реальном обрыве."""
    res = Scan()
    if left is None:
        left = [SCAN_FILES_MAX]
    if not os.path.isdir(folder):
        return res
    res.exists = True
    stack = [(folder, "", "", 0)]
    while stack:
        if deadline is not None and time.monotonic() > deadline:
            res.partial = True
            return res
        here, inner, top, depth = stack.pop()
        try:
            with os.scandir(here) as it:
                entries = sorted(it, key=lambda e: e.name)
        except OSError:
            res.unreadable += 1
            continue
        for e in entries:
            try:
                if e.is_symlink() or getattr(e, "is_junction", lambda: False)():
                    continue            # ссылки и junction Windows не раскрываются
                is_dir = e.is_dir(follow_symlinks=False)
                if not is_dir and not e.is_file(follow_symlinks=False):
                    continue
            except OSError:
                res.unreadable += 1
                continue
            if not is_dir and left[0] is not None and left[0] <= 0:
                res.partial = True
                return res
            name = nfc(e.name)
            if is_dir and name.startswith("."):
                continue            # `.git`, `.obsidian`: не содержимое проекта
            rel = f"{inner}/{name}" if inner else name
            mine = top or (owner_top(name) if tops else "")
            res.total.add(rel, name, is_dir)
            if tops and mine:
                res.tops.setdefault(mine, Tally()).add(rel, name, is_dir)
            if is_dir:
                if max_depth is not None and depth + 1 >= max_depth:
                    # Дальше интерактивная проверка не идёт: обход помечен частичным,
                    # и «всё помещается» по непройденной глубине не говорится.
                    res.partial = True
                    continue
                stack.append((e.path, rel, mine, depth + 1))
            else:
                if left[0] is not None:
                    left[0] -= 1
    return res


# ------------------------------------------------------------------ строки конфига

def _scalar(value: str) -> str:
    """Значение скаляра YAML: кавычки снимаются, комментарий в конце строки отбрасывается."""
    value = value.strip()
    if value[:1] in ("\"", "'"):
        end = value.find(value[0], 1)
        return value[1:end] if end > 0 else value[1:]
    return re.sub(r"\s+#.*$", "", value).strip()


def _inline_items(text: str) -> list:
    """Пункты `[a, "b, c", d]` в строку."""
    out, cur, quote = [], "", ""
    for ch in text:
        if quote:
            if ch == quote:
                quote = ""
            else:
                cur += ch
        elif ch == "]":
            break               # список кончился: всё дальше (комментарий) не пункты
        elif ch in "\"'":
            quote = ch
        elif ch == ",":
            out.append(cur.strip())
            cur = ""
        else:
            cur += ch
    out.append(cur.strip())
    return [x for x in out if x]


def config_items(text: str) -> dict:
    """{путь: (значение, номер строки)} — скаляры и пункты списков `aurora.config.yaml`.

    Путь — кортеж ключей и номеров пунктов: `("paths", "knowledge_db")`, `("web", "pages", 1, "url")`.
    Разбор нужен, чтобы назвать строку конфига с её номером; значения, от которых зависит работа
    движка, он читает своими читателями, а здесь они только сверяются по номеру. Подмножество
    YAML, на котором стоит конфиг: отображения, списки в столбик и в скобках, пункты-отображения."""
    out: dict = {}
    stack: list = []            # (отступ, ключ или номер пункта, "key" | "item")
    seq: dict = {}              # путь родителя -> номер последнего пункта
    block = -1                  # отступ ключа с блочным скаляром («|», «>»): его строки не читаем
    for no, raw in enumerate(re.split(r"\r\n|\r|\n", text.replace("\t", "  ")), 1):
        body = raw.strip()
        if not body or body.startswith("#"):
            continue
        indent = len(raw) - len(raw.lstrip(" "))
        if block >= 0:
            if indent > block:
                continue
            block = -1
        if body == "-" or body.startswith("- "):
            while stack and (stack[-1][0] > indent or (stack[-1][0] == indent and stack[-1][2] != "key")):
                stack.pop()
            parent = tuple(k for _i, k, _t in stack)
            idx = seq.get(parent, -1) + 1
            seq[parent] = idx
            stack.append((indent, idx, "item"))
            rest = body[1:].lstrip(" ")
            if not rest:
                continue
            indent += len(body) - len(rest)
            body = rest
            if not re.match(r"""[\w.\-/]+\s*:(\s|$)""", body):
                out[tuple(k for _i, k, _t in stack)] = (_scalar(body), no)
                continue
        else:
            while stack and stack[-1][0] >= indent:
                stack.pop()
        m = re.match(r"""([\w.\-/]+)\s*:(?:\s+(.*))?$""", body)
        if not m:
            continue
        key, value = m.group(1), (m.group(2) or "").strip()
        stack.append((indent, key, "key"))
        path = tuple(k for _i, k, _t in stack)
        if value[:1] in ("|", ">"):
            block = indent
        elif value.startswith("["):
            for n, item in enumerate(_inline_items(value[1:])):
                out[path + (n,)] = (_scalar(item), no)
        elif value and not value.startswith("#"):
            out[path] = (_scalar(value), no)
    return out


# ------------------------------------------------------------------ что и как ложится на диск

# Сколько места нужно под самый короткий файл источника: меньше — не поместится ничего.
MIN_TAIL = {"site": 19, "tree": 14, "wiki": 14, "pages": 14, "issues": 8, "board": 8, "kb": 12, "free": 12}
JIRA_KEY_MAX = 10 + 1 + 7       # ключ проекта до 10 знаков, номер задачи до 7 цифр
WEB_STEM = 60                   # основа имени вложения сайта (`web_export.asset_name`)
SITE_SLUG = 80                  # имя папки страницы сайта (RFC §3.3), 80 знаков
SITE_PAGE = "index.md"
WEB_FILES = "_files"            # `web_export.ASSET_DIR`


def exporter(script: str):
    """(правила выгрузчика, его `PATH_MODEL`: tree | pages | issues) по имени скрипта из манифеста.

    Выгрузчик объявляет `PATH_MODEL` и `DEFAULT_OUT` литералами верхнего уровня; здесь они читаются из файла
    рядом с этим модулем разбором `ast`, а сам скрипт НЕ исполняется и не импортируется: имя берётся из манифеста
    модуля, а проверка работает без действий человека. Нет файла или модели — (None, "")."""
    name = os.path.basename(script or "")
    if not name.endswith(".py") or name != script:
        return None, ""
    try:
        with open(os.path.join(os.path.dirname(os.path.abspath(__file__)), name), encoding="utf-8") as f:
            tree = ast.parse(f.read())
    except (OSError, SyntaxError, ValueError):
        return None, ""
    found: dict = {}
    for node in tree.body:
        if isinstance(node, ast.Assign) and len(node.targets) == 1 and isinstance(node.targets[0], ast.Name) \
                and node.targets[0].id in ("PATH_MODEL", "DEFAULT_OUT") and isinstance(node.value, ast.Constant) \
                and isinstance(node.value.value, str):
            found[node.targets[0].id] = node.value.value
    if not found.get("PATH_MODEL"):
        return None, ""
    return types.SimpleNamespace(**found), found["PATH_MODEL"]


@dataclass
class Res:
    """Строка конфига, которая называет место на диске: папку источника, папку или файл проекта."""
    key: str
    line: str
    source: str
    kind: str               # tree | pages | issues (модель выгрузки) | wiki | board | kb | free | file
    path: str
    cfg_line: int = 0
    rows: list = field(default_factory=list)    # строки внутри источника: корни дерева страниц, адреса сайта
    where: tuple = ()
    module: object = None                       # модуль выгрузки: его `DEFAULT_OUT` и правила имён
    extra: dict = field(default_factory=dict)       # особенности источника: вложения сайтов включены ли


def abs_prefix(system: str, root: str, rel: str):
    """Путь `rel` из конфига на системе `system` при корне проекта `root`; None — к системе не относится.

    Путь с диском Windows (`D:\\…`) относится только к Windows, абсолютный POSIX — только к macOS и
    Linux: чужой системе он ничего не значит и в её модель не входит. `..` — переход в родительскую
    папку корня, `.` пропускается."""
    rel = re.sub(r"(?<!^)/{2,}", "/", (rel or "").strip().replace("\\", "/"))     # повторные разделители — один
    win_abs = bool(re.match(r"^[A-Za-z]:(/|$)|^//", rel))
    if win_abs or rel.startswith("/"):
        if win_abs != (system == "windows"):
            return None
        rel = rel.rstrip("/") or "/"
        return rel.replace("/", "\\") if system == "windows" else rel
    parts = [p for p in re.split(r"[\\/]+", root) if p]
    lead = ""
    if system == "windows":
        lead = "\\\\" if root.startswith("\\\\") else ""
        if parts and re.match(r"^[A-Za-z]:$", parts[0]):
            lead, parts = parts[0] + "\\", parts[1:]
    else:
        lead = "/"
    for part in rel.split("/"):
        if part in ("", "."):
            continue
        if part == "..":
            if parts:
                parts.pop()
            continue
        parts.append(part)
    return lead + ("\\" if system == "windows" else "/").join(parts)


def short(path: str, width: int = 96) -> str:
    """Путь для сообщения: начало и хвост, середина — многоточие."""
    path = "".join("?" if ord(ch) < 32 or ord(ch) == 127 else ch for ch in path)     # имя из зеркала — не команда терминалу
    return path if len(path) <= width else path[:width // 2 - 1] + "…" + path[-(width // 2):]


def web_names(url: str) -> list:
    """Самые длинные имена файлов страницы сайта по правилу `web_export.slug`: с заголовком в 60
    букв и без заголовка (имя берётся от хоста). Правило — в самом экспортёре, не копия."""
    try:
        import web_export as W
        return [W.slug(url, "я" * W.NAME_CHARS), W.slug(url, "")]
    except Exception:  # noqa: BLE001 — нет экспортёра или он не импортируется: имена не проверяем
        return []


def resources(root: str, text: str, cfg: dict) -> list:
    """Строки конфига, которые называют место на диске → [Res]. Порядок — как в конфиге."""
    out: list = []

    def get(*path):
        return cfg.get(tuple(path), ("", 0))

    try:
        import sources_registry as R
        inst, declared = R.instances(root), R.has_section(text)
        order = [k for k, (m, _i, _p, _r) in enumerate(R.declared_chunks(text)) if m]
    except Exception:  # noqa: BLE001 — нет реестра или он не разобрал конфиг: остальные строки проверяются
        inst, declared, order = [], False, []
    seen: dict = {}
    for n, it in enumerate(inst):
        module, model = exporter(it.get("script") or "")
        kind = model or it.get("kind") or "free"
        if not it.get("path"):
            continue
        if declared and n < len(order):
            line, label, where = get("sources", order[n], "path")[1], f"sources: {it['id']} → path", ("sources", it["id"], "path")
        else:
            legacy = ((it.get("manifest") or {}).get("mirror") or {}).get("legacy_path_key") or "sources_confluence"
            line, label, where = get("paths", legacy)[1], f"paths → {legacy}", ("paths", legacy)
        res = Res(f"sources:{it['id']}", label, it["id"], kind, it["path"], line, where=where, module=module)
        out.append(res)
        seen.setdefault((kind, it["path"].strip("/").casefold()), res)
    # Пути, которые читают сами выгрузчики (`paths`), могут расходиться с реестром `sources:`.
    try:
        modules = R.installed(root).values()
    except Exception:  # noqa: BLE001
        modules = []
    for m in modules:
        key = (m.get("mirror") or {}).get("legacy_path_key")
        module, model = exporter((m.get("run") or {}).get("script") or "")
        value, line = get("paths", key) if key else ("", 0)
        if value and model and (model, value.strip("/").casefold()) not in seen:
            out.append(Res(f"path:{key}", f"paths → {key}", str(m.get("id") or key), model, value, line,
                           where=("paths", key), module=module))
    mirrors: dict = {}
    for r in out:
        if r.kind in ("tree", "pages", "site"):
            mirrors.setdefault(r.kind, r)           # строки внутри источника — первому зеркалу вида
    if "tree" in mirrors:
        for path, (page_id, line) in cfg.items():
            if (len(path) >= 3 and path[-1] == "page_id" and path[-3] == "sync_roots" and page_id.isdigit()
                    and isinstance(path[-2], int)):
                title = cfg.get(path[:-1] + ("title",), ("", 0))[0]
                mirrors["tree"].rows.append({
                    "key": f"root:{page_id}", "id": page_id, "title": title, "cfg_line": line,
                    "where": ["atlassian", "confluence", "sync_roots", path[-2]],
                    "line": f"atlassian → confluence → sync_roots → строка {path[-2] + 1}"})
    web_mirror = mirrors.get("site") or mirrors.get("pages")
    if web_mirror:
        flag = get("web", "assets")[0]                  # как у выгрузчика: включено, пока ключа нет; иное слово — выключено
        web_mirror.extra["assets"] = not flag or aurora_common.truthy(flag)
        try:
            legacy_depth = max(0, int(get("web", "depth")[0] or 0) - 1)
        except (TypeError, ValueError):
            legacy_depth = 0                    # старое `depth` включало seed; новый — уровни ниже seed
        for path, (url, line) in cfg.items():
            if path[:2] == ("web", "pages") and path[-1] == "url" and len(path) == 4 and isinstance(path[2], int):
                raw = cfg.get(path[:-1] + ("depth",), ("", 0))[0]
                try:
                    depth = int(str(raw).strip()) if str(raw).strip() else legacy_depth
                except (TypeError, ValueError):
                    depth = legacy_depth
                web_mirror.rows.append({
                    "key": f"web:{url}", "id": url, "title": "", "cfg_line": line,
                    "depth": min(999, max(0, depth)),
                    "where": ["web", "pages", path[2]], "line": f"web → pages → строка {path[2] + 1}"})
    value, line = get("paths", "knowledge_db")
    out.append(Res("path:knowledge_db", "paths → knowledge_db", "База знаний", "kb",
                   value or "AuroraKnowledgeDB", line, where=("paths", "knowledge_db")))
    # `{project}` в пути отчёта движок подставляет именем проекта без пробелов (`reports/analyst/paths.py`)
    slug = "_".join((get("project", "slug")[0] or get("project", "name")[0] or "project").split())
    for path, (value, line) in cfg.items():
        if not value:
            continue
        if path[:2] == ("paths", "extra_structure_dirs") and len(path) == 3 and isinstance(path[2], int):
            out.append(Res(f"extra:{value}", f"paths → extra_structure_dirs → строка {path[2] + 1}",
                           "Папка проекта", "free", value, line, where=("paths", "extra_structure_dirs", path[2])))
        elif len(path) == 3 and path[0] == "artifacts" and path[2] == "out":
            out.append(Res(f"artifacts:{path[1]}", f"artifacts → {path[1]} → out", "Артефакты", "free", value, line,
                           where=("artifacts", path[1], "out")))
        elif len(path) == 3 and path[0] == "reports" and path[2] == "output":
            out.append(Res(f"reports:{path[1]}:{path[2]}", f"reports → {path[1]} → {path[2]}", "Отчёты",
                           "file", value.replace("{project}", slug), line, where=("reports", path[1], path[2])))
    return out


# ------------------------------------------------------------------ проверка

@dataclass
class Report:
    findings: list
    models: dict            # система -> корень проекта, от которого считали
    resources: int = 0      # сколько строк конфига проверено
    files: int = 0          # сколько файлов просмотрено в зеркалах и папках
    partial: bool = False   # обход упёрся в потолок или папку не открыли: проверено частично
    current: str = ""       # система этой машины: её корень настоящий, остальные — допущения
    unreadable: bool = False  # конфиг или хотя бы одна папка не открылись: обход не полный
    # Полный обход web-дерева (ADR-073 п. 12): допуск и подтверждение завершения. Допуск сам
    # по себе успеха не доказывает, а завершённый обход не означает отсутствия находок.
    full_site_admitted: bool = False
    walk_completed: bool = False
    refused: str = ""         # почему полный проход не выполнен (busy, recovery, ошибка): отказ, а не «находок нет»
    # Что именно не было обойдено: путь вне проекта, `.`/`..`, отсутствующая папка, файл вместо
    # папки, нечитаемая папка или строка, давшая ошибку. Пусто — обход подтверждён целиком.
    incomplete: list = field(default_factory=list)

    def keys(self) -> list:
        """Строки конфига с находками — без повторов, в порядке находок."""
        return list(dict.fromkeys(f.key for f in self.findings))

    def as_dict(self) -> dict:
        # `unreadable` в ответе панели есть: страница показывает «не проверено» только
        # при этом признаке, и молчание поля она приняла бы за «всё открылось».
        return {"findings": [f.as_dict() for f in self.findings], "lines": len(self.keys()),
                "models": self.models, "resources": self.resources, "files": self.files,
                "partial": self.partial, "unreadable": self.unreadable, "current": self.current,
                "full_site_admitted": self.full_site_admitted, "walk_completed": self.walk_completed,
                "refused": self.refused, "incomplete": list(self.incomplete)}

    def api(self) -> dict:
        """Ответ панели: те же находки без русских подписей.

        `interactive_paths_complete` — предикат RFC 0020 §4.1: обход завершён штатно
        (`partial` не выставлен, ни одна папка не осталась нечитаемой) и конфиг проекта
        прочитан. Пока он ложен, панель не имеет права говорить «находок нет»: показываются
        «проверено частично» или «не проверено».
        """
        out = dict(self.as_dict(), findings=[f.api() for f in self.findings],
                   interactive_paths_complete=not (self.partial or self.unreadable) and self.resources > 0)
        # Полный обход панель не запрашивает и не получает (ADR-073 п. 12): предикат остаётся
        # в ответе ложным — «подтвердить full_site_admitted=false в точке допуска» видно
        # на самом ответе, а не выводится из отсутствия поля.
        out["full_site_admitted"] = self.full_site_admitted
        out["full_site_complete"] = bool(self.full_site_admitted and self.walk_completed)
        return out


class _Owner:
    """Чья находка: строка конфига (или строка внутри источника) — ключ, подпись, номер строки."""

    def __init__(self, res: Res, row: dict | None = None):
        self.key = row["key"] if row else res.key
        self.line = row["line"] if row else res.line
        self.where = row["where"] if row else res.where
        self.source = res.source
        self.cfg_line = row["cfg_line"] if row else res.cfg_line


def _find(owner, system: str, models: dict, **kw) -> Finding:
    extra = kw.pop("extra", {})
    return Finding(key=owner.key, line=owner.line, source=owner.source, system=LABEL[system],
                   root=models[system], root_len=measure(system, models[system]),
                   cfg_line=owner.cfg_line, extra=extra, where=list(owner.where), system_id=system, **kw)


def _facts(owner, tally: Tally, system: str, models: dict, base: int, rel: str, partial: bool) -> list:
    """Файлы и папки, которые уже лежат в зеркале и не поместятся на этой системе при этом корне."""
    out = []
    lim = LIMITS[system]
    hist, longest = (tally.w, tally.long_w) if system == "windows" else (tally.b, tally.long_b)
    over = Tally.over(hist, lim["path"] - base - 1)
    if over:
        out.append(_find(owner, system, models, kind="path", level="fail", count=over,
                         length=base + 1 + longest[0], limit=lim["path"],
                         sample=short(f"{rel}/{longest[1]}" if rel else longest[1]),
                         extra={"effect": "files", "partial": partial}))
    if system == "windows" and tally.dw and not over:      # папка глубже предела при файлах в пределе — редкость
        deep = Tally.over(tally.dw, lim["dir"] - base - 1)
        if deep:
            out.append(_find(owner, system, models, kind="dir", level="fail", count=deep,
                             length=base + 1 + max(tally.dw), limit=lim["dir"],
                             extra={"effect": "files", "partial": partial}))
    return out


def _names(owner, name_w: tuple, name_b: tuple, models: dict, level: str = "fail", effect: str = "files") -> list:
    """Имя длиннее предела: знаки UTF-16 — Windows и macOS (а значит и Linux), байты UTF-8 — только Linux."""
    out = []
    size, name = name_w
    if size > WIN_NAME:
        f = _find(owner, "windows", models, kind="name", level=level, length=size, limit=WIN_NAME,
                  sample=short(name, 60), extra={"effect": effect})
        f.system, f.system_id = "Windows, macOS и Linux", "all"
        return [f]
    size, name = name_b
    if size > NAME_BYTES:
        out.append(_find(owner, "linux", models, kind="name", level=level, length=size, limit=NAME_BYTES,
                         sample=short(name, 60), extra={"effect": effect}))
    return out


def _state_tops(folder: str) -> dict:
    """{номер страницы: верхний уровень зеркала} по состоянию синка: к какому корню относятся файлы."""
    try:
        from sources_core import WikiMirror
        cells = WikiMirror(folder).state_cells()
    except Exception:  # noqa: BLE001 — нет состояния: корни без отдельных находок
        return {}
    return {c[1]: owner_top(nfc(c[3]).split("/")[0]) for c in cells if len(c) >= 4 and c[1].isdigit() and c[3]}


def _check_folder(root: str, res: Res, models: dict, scans: dict, left: list, report: Report,
                  deadline: float | None = None, max_depth: int | None = None, full: bool = False) -> list:
    rel = res.path.strip().replace("\\", "/")
    out: list = []
    folder = os.path.normpath(os.path.join(root, rel)) if rel else ""
    real, here = os.path.realpath(folder), os.path.realpath(root)
    scannable = (res.kind != "file" and rel and here != real and not here.startswith(real.rstrip(os.sep) + os.sep))
    tree = res.kind in ("tree", "wiki")
    # Граница глубины читается в момент вызова, а не в момент определения функции: проверка
    # потолка подменяет `SCAN_MAX_DEPTH` в модуле. У допущенного полного прохода её нет вовсе.
    depth_limit = None if full else (SCAN_MAX_DEPTH if max_depth is None else max_depth)
    cache_key = (folder, tree, full)
    if scannable and cache_key not in scans:
        # `full` — допущенный полный проход web-дерева: для него счётчик, срок и глубина свои
        # (ADR-073 п. 12); прочие папки одной проверки идут под общими интерактивными границами.
        scans[cache_key] = scan(folder, tops=tree, left=left, deadline=deadline, max_depth=depth_limit)
        report.files += scans[cache_key].total.files
        report.partial = report.partial or scans[cache_key].partial
    sc = scans.get(cache_key) if scannable else None
    if full and not scannable:
        # Полный проход обязан подтвердить обход КАЖДОГО web-ресурса (ADR-073 п. 12).
        # Путь вне проверяемого проекта, `.` или `..` не обходятся: это не «находок нет»
        # и не завершённый обход, а явно неполный результат.
        report.incomplete.append(f"{res.line}: папка не обходится (путь вне проверяемого проекта)")
        report.partial = True
    elif full and not (sc and sc.exists):
        report.incomplete.append(f"{res.line}: папка не найдена или это не папка")
        report.partial = True
    if sc and sc.unreadable:
        report.partial = True       # папку не открыли (права): «всё помещается» по такой папке не говорится
        report.unreadable = True    # и предикат полноты (`interactive_paths_complete`) ложен
    owner = _Owner(res)
    # Тали: строка внутри источника и её доля зеркала. Корни Confluence — по состоянию синка.
    tallies = []
    if sc and sc.exists and tree and res.rows:
        tops, mapped = _state_tops(folder), set()
        for row in res.rows:
            top = tops.get(row["id"])
            if top and top in sc.tops:
                tallies.append((_Owner(res, row), sc.tops[top]))
                mapped.add(top)
        rest = Tally()
        for top, t in sc.tops.items():
            if top not in mapped:
                rest.merge(t)
        tallies.append((owner, rest if mapped else sc.total))
    elif sc and sc.exists:
        tallies.append((owner, sc.total))
    for who, tally in tallies:
        out += _names(who, tally.name_w, tally.name_b, models)
    parts = [p for p in re.split(r"[\\/]+", rel) if p not in ("", ".", "..")]
    longest = {s: max(parts, key=lambda p: measure(s, p), default="") for s in ("windows", "macos")}
    out += _names(owner, *[(measure(s, longest[s]), longest[s]) for s in ("windows", "macos")], models)
    for system in SYSTEMS:
        pre = abs_prefix(system, models[system], rel)
        if pre is None:
            continue
        base, lim = measure(system, pre), LIMITS[system]
        if res.kind == "file":
            if base > lim["path"]:
                out.append(_find(owner, system, models, kind="path", level="fail", length=base,
                                 limit=lim["path"], sample=short(pre), extra={"effect": "file"}))
            continue
        if system == "windows" and base > lim["dir"]:
            out.append(_find(owner, system, models, kind="dir", level="fail", length=base, limit=lim["dir"],
                             sample=short(pre), extra={"effect": "none_fits"}))
            continue
        if base + 1 + MIN_TAIL[res.kind] > lim["path"]:
            out.append(_find(owner, system, models, kind="prefix", level="fail", length=base,
                             limit=lim["path"], extra={"effect": "none_fits", "need": MIN_TAIL[res.kind]}))
            continue
        for who, tally in tallies:
            out += _facts(who, tally, system, models, base, rel, bool(sc and sc.partial))
        if not (sc and (sc.partial or sc.unreadable)):      # по неполной сводке худший случай не считаем
            out += _risks(res, system, models, base, tallies, rel)
    return out


def _risks(res: Res, system: str, models: dict, base: int, tallies: list, rel: str = "") -> list:
    """Худший случай по правилам именования выгрузки — там, где на диске ещё нечего измерить."""
    lim = LIMITS[system]
    owner = _Owner(res)
    if any(t.pages for _w, t in tallies):
        return []                           # есть файлы — слово за ними, а не за моделью
    if res.kind == "tree" and res.rows:
        # Движок держит путь страницы от корня проекта в `PATH_CHARS`; зеркало вне проекта он считает
        # от стандартной папки (`confluence_export.Exporter.prefix_len`). Корень длиннее — запас кончается.
        parts = [p for p in re.split(r"[\\/]+", rel) if p not in ("", ".")]
        inside = bool(parts) and ".." not in parts and not re.match(r"^([A-Za-z]:|[\\/])", rel.strip())
        default = len(getattr(res.module, "DEFAULT_OUT", "") or "")      # вне проекта выгрузка считает от стандартной папки
        room = aurora_common.PATH_CHARS - (len("/".join(parts)) + 1 if inside else default + 1)
        worst = base + 1 + room
        if worst > lim["path"]:
            return [_find(owner, system, models, kind="path", level="risk", length=worst, limit=lim["path"],
                          extra={"effect": "tree", "engine": aurora_common.PATH_CHARS})]
    if res.kind == "issues":
        worst = base + 1 + measure(system, "K" * JIRA_KEY_MAX + ".md")
        if worst > lim["path"]:
            return [_find(owner, system, models, kind="path", level="risk", length=worst, limit=lim["path"],
                          extra={"effect": "issue"})]
    if res.kind in ("pages", "site") and res.rows:
        out = []
        for row in res.rows:
            if res.kind == "site":
                # Дерево site: depth N — N+1 папок по 80 знаков и index.md. Плоский pages и
                # старый конфиг без depth получают один уровень — сам seed.
                levels = int(row.get("depth") or 0) + 1
                worst = base + 1 + measure(system, "/".join(["я" * SITE_SLUG] * levels + [SITE_PAGE]))
            else:
                worst = max([base + 1 + measure(system, n) for n in web_names(row["id"])] or [0])
            if worst > lim["path"]:
                out.append(_find(_Owner(res, row), system, models, kind="path", level="risk", length=worst,
                                 limit=lim["path"], extra={"effect": "page"}))
        if out and res.kind != "site":
            return out
        if res.extra.get("assets", True):
            depth = max([int(r.get("depth") or 0) for r in res.rows] or [0])
            asset = "я" * WEB_STEM + "-" + "0" * 8 + ".docx"
            if res.kind == "site":
                # Вложения дерева лежат внутри папки страницы: `<page>/_files/<stem>-<hash8>.<ext>`.
                folder = "/".join(["я" * SITE_SLUG] * (depth + 1))
                worst = base + 1 + measure(system, folder + "/" + WEB_FILES + "/" + asset)
            else:
                folders = "".join("/" + "я" * WEB_STEM for _ in range(depth))
                worst = base + measure(system, folders) + 1 + len(WEB_FILES) + 1 + measure(system, asset)
            if worst > lim["path"]:
                out.append(_find(owner, system, models, kind="path", level="risk", length=worst,
                                 limit=lim["path"], extra={"effect": "assets"}))
        if out:
            return out
    return []


def is_assumed(f: Finding, current: str) -> bool:
    """Находка про систему, которая не эта машина: корень там — допущение. Имя в знаках UTF-16 (`all`) — везде, значит и здесь."""
    return f.system_id not in (current, "all")


def full_site_refusal(root: str) -> str:
    """Почему полный проход web-дерева нельзя выполнять сейчас; пусто — можно (ADR-073 п. 12).

    Проверяются только локальные признаки прогона web-зеркала: блокировка `busy` и барьер
    незавершённой публикации `recovery`. Проверка ничего не создаёт и не снимает: право
    трогать блокировку даёт её владелец, а проверка только читает. Сам сбой проверки —
    тоже отказ: неполный обход не выдаётся за завершённый."""
    lock = os.path.join(root, STATE_DIR, LOCK_NAME)
    if os.path.lexists(lock):
        return f"busy: идёт прогон web-зеркала ({STATE_DIR}{os.sep}{LOCK_NAME})"
    try:
        from aurora_common import project_web_recovery
        blocked = project_web_recovery(root)
    except Exception as e:  # noqa: BLE001 — состояние не прочитано: полный обход не подтверждён
        return f"recovery: состояние публикации не прочитано ({type(e).__name__})"
    return f"recovery: незавершённая публикация ({blocked})" if blocked else ""


def assess(root: str, roots: dict | None = None, current: str | None = None,
           full_site: bool = False) -> Report:
    """Проверка проекта `root`: каждая строка конфига, которая называет место на диске.

    Ничего не пишет и не ходит в сеть. `roots` и `current` — для проверок: корни систем и система
    «этой машины». Потолок обхода — `SCAN_FILES_MAX` файлов на всё сразу.

    `full_site` — допущенный полный проход web-дерева: его даёт только прямой локальный CLI
    с флагом (см. `main`), а не этот аргумент. Для web-папок интерактивные потолки сняты,
    для прочих граница остаётся общей. При `busy` или `recovery` проверка отказывает."""
    current = current or current_system()
    models = root_models(root, current, roots)
    try:
        with open(os.path.join(root, "aurora.config.yaml"), encoding="utf-8", errors="ignore") as f:
            text = f.read()
    except OSError:
        # Конфиг не открылся: обход не завершён, и «находок нет» по нему не говорится.
        return Report([], models, current=current, unreadable=True, full_site_admitted=full_site,
                      refused="конфиг проекта не открылся" if full_site else "",
                      partial=full_site,
                      incomplete=["aurora.config.yaml: конфиг не открылся"] if full_site else [])
    if full_site:
        refused = full_site_refusal(root)
        if refused:
            # Допуск есть, успеха нет: обход не выполнялся, и «находок нет» по нему не говорится.
            return Report([], models, current=current, full_site_admitted=True,
                          partial=True, refused=refused, incomplete=[f"обход не выполнялся: {refused}"])
    res = resources(root, text, config_items(text))
    report = Report([], models, resources=len(res), current=current, full_site_admitted=full_site)
    left, scans = [SCAN_FILES_MAX], {}
    deadline = time.monotonic() + SCAN_SECONDS
    # Полный проход web-дерева (ADR-073 п. 12): у web-папок свой счётчик без предела, без срока
    # и без предела глубины. Счётчик и срок интерактивной проверки при этом общие на все прочие
    # папки — не заново на каждый корень (тот же пункт).
    left_full = [None]
    web_rows = 0
    for r in res:
        try:
            if full_site and r.kind in WEB_KINDS:
                web_rows += 1
                report.findings += _check_folder(root, r, models, scans, left_full, report, None, full=True)
            else:
                was_partial = report.partial
                report.findings += _check_folder(root, r, models, scans, left, report, deadline)
                # Вне web-дерева интерактивный потолок остался (тот же пункт ADR-073): если он
                # обрезал обход, это незавершённый полный проход и он назван по имени строки.
                if full_site and not was_partial and report.partial:
                    report.incomplete.append(f"{r.line}: вне web-дерева проверено частично "
                                             "(общий потолок числа файлов или срок обхода)")
        except (ValueError, OSError) as e:
            # Одна строка конфига с недопустимым путём не гасит проверку остальных. Но в полном
            # проходе непроверенная строка — незавершённый обход, а не «находок нет» (п. 12):
            # молчаливый пропуск здесь и дал бы `walk_completed` при непроверенном конфиге.
            if full_site:
                report.incomplete.append(f"{r.line}: строка конфига не проверена ({type(e).__name__})")
                report.partial = True
            continue
    if full_site and not web_rows:
        # Web-дерева в конфиге нет: обходить нечего, и подтверждать завершённость нечем.
        report.incomplete.append("web-дерево в конфиге не задано: полный обход нечего подтверждать")
        report.partial = True
    if full_site and report.partial and not report.incomplete:
        # Инвариант: в полном проходе `partial` не бывает без названной причины.
        report.incomplete.append("обход прерван по границе: какая строка — не определено")
    for f in report.findings:
        # корень чужой системы — допущение, и в сообщении это сказано; имя в знаках UTF-16 от корня не зависит
        f.extra["assumed"] = is_assumed(f, current)
    # Завершённость подтверждается только штатным обходом всего ожидаемого: без обрыва по
    # границе, без нечитаемой папки, без пропущенного или не обойдённого ресурса и без отказа.
    # Полнота не означает отсутствия находок.
    report.walk_completed = bool(full_site) and not (report.partial or report.unreadable
                                                     or report.refused or report.incomplete)
    return report


# ------------------------------------------------------------------ слова

def _plural(n: int, forms: tuple) -> str:
    n = abs(n)
    if n % 10 == 1 and n % 100 != 11:
        return forms[0]
    return forms[1] if 2 <= n % 10 <= 4 and not 12 <= n % 100 <= 14 else forms[2]


EFFECT = {
    "files": "эти файлы не создадутся при клонировании репозитория (git сообщит «Filename too long»), "
             "а синк не сможет их обновить",
    "tree": "страницы глубже запаса не будут записаны: синк назовёт их строкой в итоге, а при клонировании "
            "такие файлы не создадутся",
    "page": "страница сайта не будет сохранена",
    "assets": "вложения сайта (`_files/`) не будут сохранены",
    "issue": "задача не будет записана",
    "none_fits": "в эту папку не поместится ни один файл",
    "file": "файл не создастся",
}
HINT_WINDOWS = ("сократите имя папки проекта или перенесите проект ближе к корню диска; либо включите длинные "
                "пути Windows (LongPathsEnabled) и `git config core.longpaths true`")


def describe(f: Finding) -> str:
    """Находка одной строкой по-русски: строка конфига, что и насколько превышено, что из-за этого будет."""
    win = f.system_id == "windows"
    u = "знаков" if f.system_id in ("windows", "all") else "байт"
    where = f"корень проекта {f.root}, {f.root_len} {'знаков' if win else 'байт'}" \
        + (" — допущение" if f.extra.get("assumed") else "")
    if f.kind == "name":
        what = f"имя «{f.sample}» — {f.length} {u} при пределе {f.limit} на {f.system}"
    elif f.kind == "prefix":
        what = (f"путь папки занимает {f.length} из {f.limit} {u} на {f.system}, а самому короткому файлу нужно "
                f"ещё {f.extra.get('need', 0) + 1} ({where})")
    elif f.kind == "dir":
        what = f"путь папки — {f.length} {u} при пределе {f.limit} на {f.system} ({where})"
    elif f.level == "risk":
        what = f"в худшем случае путь достигнет {f.length} {u} при пределе {f.limit} на {f.system} ({where})"
    elif f.count:
        what = (f"не поместится {f.count} {_plural(f.count, ('файл', 'файла', 'файлов'))}: самый длинный путь — "
                f"{f.length} {u} при пределе {f.limit} на {f.system} ({where})")
    else:
        what = f"путь — {f.length} {u} при пределе {f.limit} на {f.system} ({where})"
    if win and f.kind != "name":
        what += ", если длинные пути Windows не включены"
    effect = EFFECT.get(f.extra.get("effect", ""), "")
    advice = ("Сократите имя." if f.kind == "name"
              else HINT_WINDOWS[0].upper() + HINT_WINDOWS[1:] + "." if win and f.kind == "path"
              else "Сократите путь папки в конфиге или перенесите проект ближе к корню диска.")
    where_line = f"{f.line} (aurora.config.yaml, строка {f.cfg_line})" if f.cfg_line else f"{f.line} (значение по умолчанию)"
    out = f"{where_line}: {what}" + (f" — {effect}" if effect else "") + "."
    if f.sample and f.kind != "name":
        out += f" Пример: {f.sample}."
    return f"{out} {advice}" + (" Проверено частично." if f.extra.get("partial") else "")


def neutral(f: Finding) -> str:
    """Строка конфига без слов естественного языка: `atlassian → confluence → sync_roots → #2` (для doctor и логов)."""
    return " → ".join(str(p) if isinstance(p, str) else f"#{p + 1}" for p in f.where) or f.line


def hint(report: Report, width: int = 3) -> str:
    """Подсказка для старта прогона и итога: что не загрузится и какие строки тому виной. Пусто — всё в порядке."""
    names = []
    for f in report.findings:
        if f.line not in names:
            names.append(f.line)
    if not names:
        return ""
    shown = "; ".join(names[:width]) + (f"; ещё {len(names) - width}" if len(names) > width else "")
    return f"длинные пути: не всё будет загружено — {shown}"


def render(report: Report) -> str:
    """Отчёт для терминала: корни по системам, находки по строкам, подсказка."""
    if report.refused:
        # Отказ — отдельный исход: ни «всё помещается», ни «находок нет» по невыполненному обходу.
        return ("Полный обход web-дерева не выполнен: " + report.refused +
                ("" if report.full_site_admitted else " Допуск `full_site_admitted` ложен."))
    tail = (" Не обойдено: " + "; ".join(report.incomplete[:3])
            + (f"; ещё {len(report.incomplete) - 3}" if len(report.incomplete) > 3 else "")
            if report.incomplete else "")
    lines = [f"Длинные пути: проверено строк конфига {report.resources}, файлов просмотрено {report.files}"
             + (" — проверено частично (потолок обхода)" if report.partial else "")]
    for system in SYSTEMS:
        mark = " (допущение)" if system != (report.current or current_system()) else ""
        lines.append(f"  {LABEL[system]}: корень проекта {report.models[system]}{mark}")
    if not report.resources:
        return "\n".join(lines + ["Конфига проекта нет (aurora.config.yaml): проверять нечего."])
    if not report.findings and report.partial:
        return "\n".join(lines + ["В просмотренной части всё помещается; проверено частично (потолок числа файлов, срок "
                                  "обхода или закрытая папка) — остальное не проверено." + tail])
    if not report.findings:
        return "\n".join(lines + ["Всё помещается: ни одна строка конфига не даст ошибки длины пути."])
    lines.append("")
    lines += [f"✗ {describe(f)}" for f in report.findings]
    lines.append("")
    lines.append("Запуск возможен, но не всё будет загружено: " + hint(report).split(" — ", 1)[1] + "." + tail)
    return "\n".join(lines)


def entry_admitted(full_site: bool) -> tuple:
    """Допуск полного прохода и причина отказа: `(full_site_admitted, refused)` (ADR-073 п. 12).

    Истинен только при явном флаге на прямом локальном запуске этого скрипта. Панель и её
    прогоны ставят в окружение дочернего процесса отметку входа (`PANEL_ENTRY_ENVS`): она есть —
    допуска нет, даже если флаг передан. Ни адрес запроса, ни право `remote:write`, ни аргумент
    команды не заменяют прямой запуск; панель и диспетчер не проксируют этот вход."""
    if not full_site:
        return False, ""
    if any(os.environ.get(k) for k in PANEL_ENTRY_ENVS):
        return False, ("полный обход не открывается панелью, диспетчером или запуском команды: "
                       "он доступен только прямым локальным запуском этого скрипта")
    return True, ""


def main() -> int:
    import argparse
    import json
    ap = argparse.ArgumentParser(description="Длина путей проекта на Windows, macOS и Linux (только чтение)")
    ap.add_argument("--json", action="store_true", help="машиночитаемый вывод")
    # Флаг скрыт из `--help`: справочник `kit:list` и `docs/commands.md` строятся из него, а полный
    # проход — не модификатор команды панели. Реестр его не выдаёт, поэтому и диспетчер, и вход,
    # доступный с `remote:write`, не могут его передать (ADR-073 п. 12).
    ap.add_argument("--full-site", action="store_true", help=argparse.SUPPRESS)
    a = ap.parse_args()
    admitted, refused = entry_admitted(a.full_site)
    report = None
    if refused:
        # Запрошен полный обход, а входа нет: отказ без обхода — не ограниченный результат
        # под видом полного, и не трата срока на проверку, которую в этом виде не просили.
        report = Report([], root_models(os.getcwd()), current=current_system(), partial=True,
                        refused=refused)
    else:
        try:
            report = assess(os.getcwd(), full_site=admitted)
        except Exception as e:  # noqa: BLE001 — проверка справочная: причина строкой, а не трейсбек
            print(f"path_budget: проверка не сработала — {type(e).__name__}: {e}", file=sys.stderr)
            return 2
    if a.json:
        print(json.dumps(report.as_dict(), ensure_ascii=False, indent=2))
    else:
        print(render(report))
    if report.refused:
        return 2            # отказ: не успех полного режима и не «находок нет»
    if admitted and not report.walk_completed:
        return 2            # незавершённый обход: частичный результат назван, но не принят как полный
    return 1 if report.findings else 0


if __name__ == "__main__":
    for _s in (sys.stdout, sys.stderr):
        try:
            _s.reconfigure(encoding="utf-8", errors="replace")
        except (AttributeError, ValueError, OSError):
            pass
    sys.exit(main())

#!/usr/bin/env python3
"""aurora_setup.py — интерактивная настройка проекта Aurora (перезапускаемая).

Читает и перезаписывает `aurora.config.yaml` в целевом проекте. Запускается:
  • автоматически из `aurora.py new <target>` при первичной установке;
  • вручную из корня проекта в любой момент, чтобы изменить/дополнить настройки:
        python3 .aurora/scripts/aurora_setup.py

Если `aurora.config.yaml` уже есть — режим редактирования: текущие значения показываются
в [квадратных скобках], пустой ввод оставляет как есть.

Без зависимостей (только стандартная библиотека). Схема конфига фиксирована — файл
перезаписывается целиком из собранных ответов.

Форма вместо диалога: `--json файл` (или `--json -` для stdin) принимает те же ответы
структурой — так настройку запускает панель, не дублируя логику записи конфига.

Неинтерактивно (CI/тесты): `--non-interactive` берёт значения по умолчанию/из --set,
либо ответы подаются в stdin построчно.
"""
from __future__ import annotations
import argparse, hashlib, hmac, json, os, re, secrets, sys, tempfile
from contextlib import ExitStack, contextmanager
from functools import lru_cache
from pathlib import Path
from urllib.parse import urlsplit


# ---------- лёгкий разбор нашего фиксированного YAML (без PyYAML) ----------

# Разбор и запись скаляра — общим правилом движка: настройка, панель, синки и отчёт
# читают конфиг одной функцией, иначе формы записи разъезжаются (так и пропадал JQL
# с датой в двойных кавычках).
from aurora_common import (ATTACH_MAX_MB, ATTACH_MODES, attachment_answers_problem,  # noqa: E402,F401
                           config_hosts, confluence_block, yaml_scalar, yaml_str, yaml_word)


# ---------- веб-настройки: схема 2, редакция URL, ключ query и кэш seed ----------

# Схема блока `web:` (RFC 0019 §4.1). Глубина и ширина — свойства ссылки, поэтому
# живут в записи страницы; лимиты прогона остаются на блоке. Старый плоский конфиг
# (`depth`, `max_pages` без схемы) читается с приведением к этим значениям, а не
# угадывается: `depth: 3` означал «два уровня ниже seed», `max_pages: 60` — ширину
# и потолок источника.
WEB_SCHEMA = 2
WEB_RUN_LIMITS = {"max_pages": 1000, "max_assets": 5000, "max_total_mb": 2048,
                  "max_minutes": 120, "max_requests": 5000, "max_disk_mb": 16384,
                  "max_convert_files": 500, "max_convert_minutes": 30,
                  "max_unpacked_mb": 200, "max_memory_mb": 512, "max_crawl_delay": 5}
WEB_SOURCE_LIMITS = {"max_pages": 200, "max_assets": 2000, "max_total_mb": 512,
                     "max_minutes": 60, "max_disk_mb": 16384}
WEB_PAGE_DEFAULTS = {"depth": 2, "width": 3}
WEB_LEGACY_SOURCE_LIMITS = {"max_pages": 60, "max_assets": 500, "max_total_mb": 512,
                            "max_minutes": 60, "max_disk_mb": 16384}
WEB_FIXED_LIMITS = {"max_unpacked_mb": 200, "max_memory_mb": 512, "max_crawl_delay": 5}
WEB_MAX_REQUESTS_CAP = 1_000_000
WEB_PAGE_KEYS = ("depth", "width", "domain", "feed", "max_pages", "max_assets",
                 "max_total_mb", "max_disk_mb", "max_minutes")
WEB_GLOBAL_KEYS = ("assets", "max_pages", "max_assets", "max_total_mb", "max_minutes",
                   "max_requests", "max_disk_mb", "max_convert_files", "max_convert_minutes",
                   "max_unpacked_mb", "max_memory_mb", "max_crawl_delay", "allow_proxy")
WEB_DOMAINS = ("same_origin", "registrable", "any")
WEB_BAD_URL = "адрес должен быть http(s), без логина и пароля"
# Слова в пути, по которым старый выгрузчик узнавал ленту новостей. Схема 2
# хранит `feed` явно, но при чтении старого конфига без ключа догадка должна
# остаться той же: иначе первое сохранение формы превратит ленту в раздел.
WEB_FEED_WORDS = ("/news", "/novosti", "/press", "/pressa", "/blog", "/smi", "/anons",
                  "/sobytiya", "/events")


class WebConfigError(Exception):
    """Отказ веб-настройки с кодом из RFC §4.11 (form/setup)."""

    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code
        self.message = message


def _url_parts(url: str):
    """`urlsplit` для http(s) без userinfo или None. Ошибка разбора — тоже None."""
    try:
        parts = urlsplit(str(url or "").strip())
        if parts.scheme.lower() not in ("http", "https") or not parts.hostname:
            return None
        if parts.username is not None or parts.password is not None:
            return None
        parts.port                       # нечисловой порт бросает ValueError
    except ValueError:
        return None
    return parts


def url_problem(url: str) -> str:
    """Причина отказа адреса или пустая строка. Полный URL сюда приходит только на входе."""
    text = str(url or "").strip()
    if not text or any(ch.isspace() or ord(ch) < 32 for ch in text):
        return WEB_BAD_URL
    parts = _url_parts(text)
    if parts is None:
        return WEB_BAD_URL
    return ""


def redact_url(url: str) -> str:
    """`scheme://host/path`: query отбрасывается целиком, userinfo и fragment не попадают."""
    try:
        parts = urlsplit(str(url or "").strip())
        if not parts.scheme or not parts.hostname:
            return ""
        if parts.username is not None or parts.password is not None:
            return ""
        parts.port                       # нечисловой порт — не URL
    except ValueError:
        return ""
    host = (parts.hostname or "").rstrip(".").lower()
    try:
        # Синк (`web_export.py`) канонизирует хост в IDNA и без точки в конце;
        # ключ кэша seed должен совпасть с его `redact_url`.
        host = host.encode("idna").decode("ascii")
    except (UnicodeError, UnicodeDecodeError):
        pass
    if ":" in host:
        host = f"[{host}]"
    port = parts.port
    if port is not None and not ((parts.scheme.lower() == "http" and port == 80)
                                 or (parts.scheme.lower() == "https" and port == 443)):
        host = f"{host}:{port}"
    path = parts.path or "/"
    return f"{parts.scheme.lower()}://{host}{path}"


def _redacted_url(url: str) -> str:
    """Редактированный URL; у неразбираемого адреса userinfo не остаётся наружу."""
    redacted = redact_url(url)
    if redacted:
        return redacted
    # Даже неразбираемый адрес не должен отдавать query или fragment: в них
    # чаще всего и лежит секрет. Остаётся только то, что стоит до `?`/`#`.
    raw = str(url or "").strip().split("?", 1)[0].split("#", 1)[0]
    return "" if "@" in raw else raw


def _web_query_key_path(project) -> Path:
    return Path(project) / ".aurora" / "state" / "web_query.key"


@lru_cache(maxsize=1)
def _win_seed_fs():
    from web_winfs import WinFS, user_sid

    return WinFS(sid=user_sid)


@contextmanager
def _win_seed_directory(project, name, *, create):
    from web_winfs import (DIRECTORY_LIST, FILE_ADD_FILE, FILE_ADD_SUBDIRECTORY, FILE_DELETE_CHILD,
                           READ_CONTROL, TRAVERSE, WRITE_DAC, WRITE_OWNER)

    def open_directory(parent, component, access, *, private=False):
        try:
            return fs.open_at(parent, component, access, directory=True)
        except FileNotFoundError:
            if not create:
                raise
            return fs.open_at(parent, component, access, directory=True, create=True, private=private)

    fs = _win_seed_fs()
    access = DIRECTORY_LIST | (FILE_ADD_SUBDIRECTORY if create else 0)
    # Закрепляем и проверяем каждый компонент, включая предков корня проекта.
    drive, *parts = Path(os.path.abspath(project)).parts
    with ExitStack() as parents:
        root = parents.enter_context(fs.directory(drive, mutate=create and not parts))
        fs.require_local(root)
        for i, part in enumerate(parts):
            rights = access if i == len(parts) - 1 else DIRECTORY_LIST
            root = parents.enter_context(fs.owned(fs.open_at(root, part, rights | TRAVERSE, directory=True)))
            fs.identity(root)
        with fs.owned(open_directory(root, ".aurora", access | TRAVERSE)) as aurora:
            fs.identity(aurora)
            child_access = DIRECTORY_LIST | READ_CONTROL
            if create:
                child_access |= FILE_ADD_FILE | FILE_DELETE_CHILD
                if name == "state":
                    child_access |= WRITE_DAC | WRITE_OWNER
            with fs.owned(open_directory(aurora, name, child_access, private=name == "state")) as directory:
                fs.identity(directory)
                yield fs, directory


def _win_verify_private(fs, handle):
    from web_winfs import user_sid

    sid = user_sid()
    aliases = {"S-1-5-18": "SY", "S-1-5-19": "LS", "S-1-5-20": "NS"}
    candidates = {sid, "LA" if sid.endswith("-500") else aliases.get(sid, sid)}
    match = re.fullmatch(r"O:([^:]+)D:P(?:AI)?\(A;(?:OICI)?;FA;;;([^()]+)\)", fs.private_sddl(handle))
    if not match or not all(principal in candidates for principal in match.groups()):
        raise PermissionError("web seed DACL")


def _win_read_seed(fs, directory, name, size=-1, *, private_directory=False):
    from web_winfs import FILE_GENERIC_READ

    handle = fs.open_at(directory, name, FILE_GENERIC_READ, share=1)
    try:
        fs.identity(handle, directory=False)
        if private_directory:
            _win_verify_private(fs, directory)
        _win_verify_private(fs, handle)
        fd = fs.adopt(handle, os.O_RDONLY)
    except BaseException:
        fs.close(handle)
        raise
    with os.fdopen(fd, "rb") as f:
        return f.read(size)


def _win_write_seed(fs, directory, name, data, *, replace):
    from web_winfs import DELETE, FILE_GENERIC_WRITE

    tmp = f".{name}.{secrets.token_hex(8)}.tmp"
    handle = fs.open_at(directory, tmp, FILE_GENERIC_WRITE | DELETE, create=True, private=True, share=1)
    try:
        _win_verify_private(fs, handle)
        fd = fs.adopt(handle, os.O_WRONLY)
    except BaseException:
        with fs.owned(handle):
            fs.dispose(handle)
        raise
    with os.fdopen(fd, "wb") as f:
        try:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
            fs.rename(handle, directory, name, replace=replace)
        except BaseException:
            try:
                fs.dispose(handle)
            except OSError:
                pass
            raise


def _win_query_key(project, path, create):
    try:
        with _win_seed_directory(project, "state", create=False) as (fs, directory):
            return _win_read_seed(fs, directory, path.name, 33, private_directory=True)
    except FileNotFoundError:
        if not create:
            return None
    with _win_seed_directory(project, "state", create=True) as (fs, directory):
        try:
            return _win_read_seed(fs, directory, path.name, 33, private_directory=True)
        except FileNotFoundError:
            fs.protect_directory(directory)
            _win_verify_private(fs, directory)
            data = secrets.token_bytes(32)
            _win_write_seed(fs, directory, path.name, data, replace=False)
            return data


def load_web_query_key(project, create: bool = False):
    """32 байта ключа HMAC из `.aurora/state/web_query.key` или None.

    Ключ не пересоздаётся при чтении: потеря ключа делает прежние `query_sha256`
    нечитаемыми, и синк обязан сказать `seed-secret-missing`, а не молча начать
    с нового ключа. Создание — только явное (`create=True`) и только атомарной
    записью; на POSIX файл 0600 и каталог 0700, на Windows DACL до записи.
    """
    path = _web_query_key_path(project)
    if os.name == "nt":
        try:
            data = _win_query_key(project, path, create)
        except OSError:
            return None
        return data if data is not None and len(data) == 32 else None
    if path.is_file():
        try:
            data = path.read_bytes()
        except OSError:
            return None
        if len(data) != 32:
            return None
        # Ключ, который кто-то сделал читаемым для всех, больше не секрет.
        try:
            if (path.parent.stat().st_mode & 0o777) != 0o700:
                os.chmod(path.parent, 0o700)
        except OSError:
            return None
        return data if (path.stat().st_mode & 0o777) == 0o600 else None
    if not create:
        return None
    try:
        state = path.parent
        state.mkdir(parents=True, exist_ok=True)
        os.chmod(state, 0o700)
        data = secrets.token_bytes(32)
        fd, tmp = tempfile.mkstemp(prefix=".web_query.", dir=str(state))
        try:
            with os.fdopen(fd, "wb") as f:
                os.chmod(tmp, 0o600)
                f.write(data)
                f.flush()
                os.fsync(f.fileno())
            os.replace(tmp, path)
            os.chmod(path, 0o600)
        except Exception:
            try:
                os.unlink(tmp)
            except OSError:
                pass
            raise
        return data
    except OSError:
        return None


def query_sha256(url: str, key: bytes) -> str:
    """HMAC-SHA256 query-части URL (без `?`); пустой query — пустая строка."""
    parts = _url_parts(url)
    if parts is None or not parts.query:
        return ""
    return hmac.new(key, parts.query.encode("utf-8"), hashlib.sha256).hexdigest()


def _qhash(value) -> str:
    """`seed_query_sha256` из YAML/JSON: только 64 hex, `null`/пусто — пустая строка."""
    word = str(value if value is not None else "").strip()
    return word if re.fullmatch(r"[0-9a-f]{64}", word) else ""


def web_seed_key(redacted: str, qhash: str) -> str:
    return f"{redacted}#{qhash or '-'}"


def _web_seed_cache_path(project) -> Path:
    return Path(project) / ".aurora" / "cache" / "web_seeds.json"


def load_web_seed_cache(project) -> dict:
    """Кэш `web_seeds.json`: `{редактированный URL#hash: полный seed}`.

    Чужой или повреждённый файл не роняет настройку: известным остаётся пустой
    словарь, а новые seed пишутся поверх атомарно. Полный URL здесь — единственное
    место его хранения; наружу он не отдаётся. Синк (`web_export.py`) читает этот
    файл плоским словарём, поэтому обёртку `{"version": 3, "seeds": {...}}` из
    ранней редакции принимаем при чтении, но пишем уже плоскую форму.
    """
    path = _web_seed_cache_path(project)
    try:
        if os.name == "nt":
            with _win_seed_directory(project, "cache", create=False) as (fs, directory):
                data = json.loads(_win_read_seed(fs, directory, path.name).decode("utf-8"))
        else:
            data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        data = {}
    if not isinstance(data, dict):
        data = {}
    if isinstance(data.get("seeds"), dict):
        data = data["seeds"]
    return {str(key): str(value) for key, value in data.items()
            if isinstance(key, str) and "#" in key and isinstance(value, str)}


def save_web_seed_cache(project, cache: dict) -> bool:
    path = _web_seed_cache_path(project)
    text = json.dumps(cache, ensure_ascii=False, indent=2, sort_keys=True) + "\n"
    try:
        if os.name == "nt":
            with _win_seed_directory(project, "cache", create=True) as (fs, directory):
                _win_write_seed(fs, directory, path.name, text.encode("utf-8"), replace=True)
            return True
        path.parent.mkdir(parents=True, exist_ok=True)
        os.chmod(path.parent, 0o700)
        fd, tmp = tempfile.mkstemp(prefix=".web_seeds.", dir=str(path.parent))
        try:
            with os.fdopen(fd, "w", encoding="utf-8", newline="") as f:
                os.chmod(tmp, 0o600)
                f.write(text)
                f.flush()
                os.fsync(f.fileno())
            os.replace(tmp, path)
        except Exception:
            try:
                os.unlink(tmp)
            except OSError:
                pass
            raise
    except OSError:
        return False
    return True


def web_block(text: str) -> str:
    """Тело блока `web:` от заголовка до следующего ключа того же отступа."""
    lines = (text or "").splitlines()
    start, indent = None, 0
    for i, line in enumerate(lines):
        m = re.match(r"^([ \t]*)web\s*:\s*(?:#.*)?$", line)
        if m:
            start, indent = i, len(m.group(1).expandtabs(2))
            break
    if start is None:
        return ""
    body = [lines[start]]
    for line in lines[start + 1:]:
        if not line.strip() or line.lstrip().startswith("#"):
            body.append(line)
            continue
        cur = len(line[:len(line) - len(line.lstrip())].expandtabs(2))
        if cur <= indent:
            break
        body.append(line)
    return "\n".join(body)


def _line_value(line: str, key: str) -> str:
    """Скаляр из одной строки YAML: кавычки снимаются, комментарий справа терпится."""
    m = re.match(rf"""^\s*(?:-\s*)?{re.escape(key)}\s*:\s*(.*?)\s*$""", line)
    if not m:
        return ""
    value = re.sub(r"\s+#.*$", "", m.group(1)).strip()
    if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
        value = value[1:-1]
    return value.strip()


def _as_bool(value, default: bool = False) -> bool:
    if isinstance(value, bool):
        return value
    word = str(value if value is not None else "").strip().lower()
    if word in ("true", "yes", "да", "1", "on"):
        return True
    if word in ("false", "no", "нет", "0", "off"):
        return False
    return default


def _int_or(value, default: int = 0) -> int:
    """Целое из конфига; всё нечисловое — умолчание (старый конфиг не повод падать)."""
    word = str(value if value is not None else "").strip()
    return int(word) if re.fullmatch(r"-?\d+", word) else default


def parse_web_rows(text: str) -> list:
    """Записи `web.pages[]` с сырыми значениями и неизвестными ключами.

    `_extra` хранит строки ключей, которых схема не знает: форма обязана вернуть их
    на место, иначе первое сохранение стирает чужую настройку внутри записи.
    """
    rows, cur, row_indent = [], None, 2
    for raw in web_block(text).splitlines()[1:]:
        indent = len(raw) - len(raw.lstrip(" "))
        m = re.match(r"^(\s*)-\s*([A-Za-z_][\w-]*)\s*:\s*(.*?)\s*$", raw)
        if m and indent >= 2:
            cur = {"values": {}, "_extra": []}
            row_indent = indent
            rows.append(cur)
            cur["values"][m.group(2)] = _line_value(raw, m.group(2))
            continue
        if cur is None:
            continue
        if not raw.strip():
            continue
        if raw.lstrip().startswith("#"):
            if indent > row_indent:
                cur["_extra"].append(raw)
            continue
        # Ключ на отступе записи или выше — уже не поле страницы. Иначе чужой
        # ключ верхнего уровня (`custom_global`) уезжал внутрь последней записи
        # и при следующей записи ломал YAML.
        if indent <= row_indent:
            cur = None
            continue
        mk = re.match(r"^(\s*)([A-Za-z_][\w-]*)\s*:\s*(.*?)\s*$", raw)
        if mk:
            key = mk.group(2)
            if key in ("url", "trusted", "seed_query_sha256") or key in WEB_PAGE_KEYS:
                cur["values"][key] = _line_value(raw, key)
            else:
                cur["_extra"].append(raw)
        else:
            cur["_extra"].append(raw)
    return rows


def web_global_values(text: str) -> dict:
    """Ключи второго уровня блока `web:` (не записи страниц)."""
    block = web_block(text)
    if not block:
        return {}
    lines = block.splitlines()
    base = len(lines[0]) - len(lines[0].lstrip())
    out = {}
    for raw in lines[1:]:
        m = re.match(r"^(\s*)([A-Za-z_][\w-]*)\s*:\s*(.*?)\s*$", raw)
        if m and len(m.group(1).expandtabs(2)) == base + 2:
            out[m.group(2)] = _line_value(raw, m.group(2))
    return out


def _is_feed_url(url: str) -> bool:
    """Лента ли это по пути адреса: та же догадка, что у старого выгрузчика."""
    parts = _url_parts(url)
    path = (parts.path if parts is not None else str(url or "").split("?", 1)[0]).lower()
    return any(word in path for word in WEB_FEED_WORDS)


def read_web_settings(text: str, key: bytes | None = None) -> dict:
    """Веб-настройки в терминах схемы 2: глобальные лимиты + записи страниц.

    Старый конфиг без `schema` даёт: глубину `max(0, depth-1)`, ширину
    `min(999, max_pages)`, `domain: same_origin`, лимиты источника 60/500/512/60.
    Конфиг со `schema: 2` и без поля страницы — новые умолчания и `registrable`.
    `feed` записи не теряется; глобальный `feed` старого конфига переходит в записи.
    """
    block = web_block(text)
    globals_ = web_global_values(text)
    known_globals = set(WEB_GLOBAL_KEYS) | {"schema", "pages", "allow_private",
                                            "depth", "feed", "other_domains", "robots"}
    base = len(block.splitlines()[0]) - len(block.splitlines()[0].lstrip()) if block else 0
    global_extra = []
    block_lines = block.splitlines()[1:]
    i = 0
    while i < len(block_lines):
        raw = block_lines[i]
        if not raw.strip() or raw.lstrip().startswith("#"):
            i += 1
            continue
        m = re.match(r"^(\s*)([A-Za-z_][\w-]*)\s*:", raw)
        if not (m and len(m.group(1).expandtabs(2)) == base + 2
                and m.group(2) not in known_globals):
            i += 1
            continue
        # Чужой ключ может быть скаляром, а может — списком/словарём: переносим
        # весь блок до следующего ключа того же уровня, иначе вложенные строки
        # теряются, хотя верхний ключ форма честно вернула на место.
        global_extra.append(raw)
        i += 1
        while i < len(block_lines):
            nxt = block_lines[i]
            if not nxt.strip() or nxt.lstrip().startswith("#"):
                global_extra.append(nxt)
                i += 1
                continue
            nxt_indent = len(nxt[:len(nxt) - len(nxt.lstrip())].expandtabs(2))
            if nxt_indent <= base + 2:
                break
            global_extra.append(nxt)
            i += 1
    schema = (globals_.get("schema") or "").strip()
    legacy = schema == ""
    # Прежний движок читал отсутствующие depth/max_pages как 1 и 60. Без этих
    # умолчаний старое зеркало после сохранения формы молча перестало бы
    # ходить по ссылкам (width: 0).
    old_depth = _int_or(globals_.get("depth"), 1) if legacy else 0
    # Старый выгрузчик читал `max_pages` как `max(1, …)`: ноль означал одну
    # страницу, а не «ссылки не открывать». Переносим это же значение, иначе
    # после сохранения формы зеркало молча перестало бы брать хотя бы seed.
    old_pages = max(1, _int_or(globals_.get("max_pages"), 60)) if legacy else 0
    # `feed` и `other_domains` были глобальными в старой схеме; в схеме 2 это
    # свойства записи (`feed`) и значение `domain: any`. Оставшийся в схеме 2
    # глобальный ключ не должен менять все страницы молча.
    global_feed = "feed" in globals_
    old_feed = _as_bool(globals_.get("feed"), False) if legacy and global_feed else False
    other_domains = _as_bool(globals_.get("other_domains"), False) if legacy else False
    rows = []
    for raw in parse_web_rows(text):
        values = raw["values"]
        source_url = str(values.get("url") or "").strip()
        redacted = _redacted_url(source_url)
        qhash = query_sha256(source_url, key) if key else ""
        if not qhash:
            qhash = _qhash(values.get("seed_query_sha256"))
        domain = str(values.get("domain") or "").strip()
        if domain not in WEB_DOMAINS:
            domain = "same_origin" if legacy else "registrable"
        if other_domains:
            domain = "any"
        if "feed" in values:
            feed = _as_bool(values.get("feed"), False)
        elif legacy and not global_feed:
            feed = _is_feed_url(source_url)
        else:
            feed = old_feed
        depth = _int_or(values.get("depth"), max(0, old_depth - 1) if legacy else 0)
        width = _int_or(values.get("width"), min(999, old_pages) if legacy else 0)
        row = {
            "url": redacted,
            "trusted": _as_bool(values.get("trusted"), False),
            "depth": min(999, max(0, depth)),
            "width": min(999, max(0, width)),
            "domain": domain,
            "feed": feed,
            "seed_query_sha256": qhash,
            "_extra": list(raw["_extra"]),
        }
        source_limits = dict(WEB_LEGACY_SOURCE_LIMITS if legacy else WEB_SOURCE_LIMITS)
        if legacy:
            # Прежний потолок страниц был и шириной, и лимитом источника: явные
            # `max_pages: 10` не должны после сохранения разрешить 60 страниц.
            source_limits["max_pages"] = min(60, max(0, old_pages))
        for name, default in source_limits.items():
            row[name] = max(0, _int_or(values.get(name), default))
        rows.append(row)

    def run_limit(name: str) -> int:
        default = WEB_RUN_LIMITS[name]
        if not schema:
            return default
        value = globals_.get(name)
        got = _int_or(value, default) if value is not None else default
        return min(got, WEB_MAX_REQUESTS_CAP) if name == "max_requests" else got

    settings = {
        # Форма и API говорят схемой 2 и для старого конфига: строки уже пересчитаны
        # в её поля (`domain: same_origin`, лимиты legacy), а пустая строка читалась
        # бы как «схема не определена» и заставляла клиента угадывать.
        "web_schema": str(WEB_SCHEMA),
        "web_assets": "true" if _as_bool(globals_.get("assets"), True) else "false",
        "web_allow_proxy": _as_bool(globals_.get("allow_proxy"), False),
        "web_allow_private": ", ".join(
            h.strip().strip("\"'") for h in config_hosts(block, "allow_private")
            if h.strip().strip("\"'")),
        "web_page_rows": rows,
        "web_pages": [(row["url"], row["trusted"]) for row in rows],
        # Неизвестные ключи второго уровня: форма их не понимает, но и терять не вправе.
        "web_global_extra": global_extra,
    }
    for name in WEB_RUN_LIMITS:
        settings["web_" + name] = run_limit(name)
    for name in WEB_FIXED_LIMITS:
        if schema and _int_or(globals_.get(name), WEB_FIXED_LIMITS[name]) != WEB_FIXED_LIMITS[name]:
            settings["web_" + name] = WEB_FIXED_LIMITS[name]
        else:
            settings["web_" + name] = (run_limit(name) if schema else WEB_FIXED_LIMITS[name])
    return settings


def read_config(path: Path, key: bytes | None = None) -> dict:
    """Достаёт известные скалярные ключи и sync_roots из aurora.config.yaml."""
    path = Path(path)
    text = path.read_text(encoding="utf-8") if path.is_file() else ""
    return read_config_text(text, key=key)


def read_config_text(text: str, key: bytes | None = None) -> dict:
    cfg = {
        "name": "", "slug": "",
        "conf_url": "", "conf_space": "", "sync_roots": [], "web_pages": [],
        # Политика вложений Confluence: слово из конфига как есть, пусто — ключа нет (действует умолчание).
        "conf_attachments": "", "conf_attachment_max_mb": "",
        # Настройки обхода веб-страниц. Читаются и возвращаются на место при каждой
        # записи конфига: панель правит СПИСОК адресов, и перезапись блока целиком
        # стирала всё остальное. На живом проекте так пропала глубина обхода — человек
        # добавил два адреса, а зеркало молча перестало ходить по внутренним ссылкам.
        "jira_url": "", "jira_key": "", "jira_jql": "",
        "trust_statuses": "", "assumption_statuses": "",
        "trusted_sources": "", "trusted_branches": "",
        "threshold": "20",
        "keep_questions": "50",
    }
    if not text:
        cfg.update(read_web_settings("", key))
        return cfg

    def scalar(key, default=""):
        return yaml_scalar(text, key, default)

    cfg["name"] = scalar("name")
    cfg["slug"] = scalar("slug")
    # confluence блок
    cblock = confluence_block(text)
    cfg["conf_url"] = (re.search(r'base_url:\s*"?([^"\n]+)', cblock) or [None, ""])[1].strip() if cblock else ""
    cfg["conf_space"] = (re.search(r'space:\s*"?([^"\n]+)', cblock) or [None, ""])[1].strip() if cblock else ""
    for field, name in (("conf_attachments", "attachments"),
                        ("conf_attachment_max_mb", "attachment_max_mb")):
        word = yaml_word(cblock, name, "") if cblock else ""
        cfg[field] = word if re.fullmatch(r"[A-Za-z0-9.,]+", word) else ""
    # web: схема 2, записи страниц и лимиты. Одно чтение на настройку и панель.
    cfg.update(read_web_settings(text, key))
    # sync_roots: page_id, название и галочка «доверять» — тем же чтением, что у `kb:trust`
    from aurora_common import sync_roots
    cfg["sync_roots"] = [(r["page_id"], r["title"] or f"page {r['page_id']}", r["trusted"])
                         for r in sync_roots(cblock)]
    # jira блок
    jm = re.search(r"jira:(.*?)(?:\n  auth:|\Z)", text, re.S)
    jblock = jm.group(1) if jm else ""
    cfg["jira_url"] = (re.search(r'base_url:\s*"?([^"\n]+)', jblock) or [None, ""])[1].strip() if jblock else ""
    cfg["jira_key"] = (re.search(r'project_key:\s*"?([^"\n]+)', jblock) or [None, ""])[1].strip() if jblock else ""
    cfg["jira_jql"] = yaml_scalar(jblock, "default_jql") if jblock else ""
    for key in ("trust_statuses", "assumption_statuses"):
        # список читаем как есть, вместе с кавычками: статусы бывают с дефисом и пробелом
        m = re.search(rf'{key}:\s*\[([^\]]*)\]', jblock, re.M) if jblock else None
        cfg[key] = m.group(1).strip() if m else ""
    vm = re.search(r"\nverify:(.*?)(?:\n[a-z_]+:|\Z)", text, re.S)
    vblock = vm.group(1) if vm else ""
    for key in ("trusted_sources", "trusted_branches"):
        m = re.search(rf'{key}:\s*\[([^\]]*)\]', vblock, re.M) if vblock else None
        cfg[key] = m.group(1).strip() if m else ""
    cfg["threshold"] = scalar("verified_threshold_pct", "20")
    cfg["scrub"] = scalar("scrub", "report")
    # «Спросить» хранит план и промежуточные файлы рядом с вопросом. Лимит — часть
    # настройки проекта: без него каталог растёт вместе с числом вопросов.
    am = re.search(r"(?ms)^ask_pipeline:\s*$(.*?)(?=^\S|\Z)", text)
    ablock = am.group(1) if am else ""
    keep = yaml_scalar(ablock, "keep_questions", "50") if ablock else "50"
    cfg["keep_questions"] = keep if str(keep).isdigit() else "50"
    return cfg


def source_sections(target: Path, slug: str, old_text: str = None) -> tuple:
    """(секция sources:, строки sync-скиллов для skills.recommended).

    Читаем реестр, а не список из головы: сколько модулей подключено, столько строк
    и появится. При первой настройке реестр отдаёт исторические два зеркала.

    Записи, которые владелец уже объявил в конфиге, форма берёт СЫРЫМ текстом тем же разбором,
    что реестр и панель (`sources_registry.split_section`): лишние ключи (`exclude:`, `note:`),
    вложенные списки, комментарии и записи без `module:` переживают сохранение. Строка
    `id/module/path` генерируется только для подключённого модуля, у которого записи в конфиге
    нет (первая настройка, исторические зеркала из `paths:`). Пустой заголовок `sources:` остаётся
    пустым: это «не подключено ничего». `old_text` — прежний текст конфига;
    не передан — читается из `target`.
    """
    try:
        import sources_registry as R
    except ImportError:                       # конфиг настраивают из проекта без реестра
        return "", ""
    # путь из конфига проекта пишет сам владелец, из манифеста — проверяет реестр (`load()`):
    # запись конфига форма сохраняет как есть, иначе первое же сохранение стёрло бы зеркало
    # вроде `Sources/Wiki (old)` вместе с его sync-скиллом
    items = R.instances(str(target))
    if old_text is None:
        cfg = Path(target) / R.CONFIG
        old_text = cfg.read_text(encoding="utf-8", errors="ignore") if cfg.is_file() else ""
    head, chunks = R.split_section(old_text)
    # секция есть, а подключённого нет (пустой заголовок после «снять все модули») — пишем явный
    # пустой `sources:`: без него зеркала ожили бы из `paths:`; секции нет вовсе — прежнее поведение
    if not items and not chunks and not R.has_section(old_text):
        return "", ""
    src = ["\n# Подключённые модули источников. Манифесты — в .aurora/connectors/,",
           "# что установлено и что подключено — `python3 .aurora/scripts/sources_registry.py`."]
    body = head + "".join(raw if raw.endswith("\n") else raw + "\n" for _m, _i, _p, raw in chunks)
    have = {module for module, _i, _p, _r in chunks if module}
    skills = []
    for i in items:
        if i["module"] not in have:
            body += f'  - id: {i["id"]}\n    module: {i["module"]}\n    path: {i["path"]}\n'
        skill = ((i.get("manifest") or {}).get("run") or {}).get("skill", "")
        if skill:
            skills.append(f'    - name: "{skill}-{slug}"\n      via: repo')
    # пустые строки в хвосте последней записи — отступ перед следующим разделом, его ставит шаблон:
    # без среза они копились бы при каждом сохранении
    body = re.sub(r"(\n[ \t]*)+\Z", "", body) + "\n" if body.strip() else ""
    return "\n".join(src) + "\nsources:\n" + body, "\n".join(skills)


def top_blocks(text: str) -> list:
    """[(ключ, текст)] — разделы верхнего уровня вместе с комментариями над ними."""
    blocks, key, buf, pending = [], None, [], []
    for line in text.splitlines():
        m = re.match(r"^([A-Za-z_][\w-]*)\s*:", line)
        if m:
            if key is not None:
                blocks.append((key, "\n".join(buf).rstrip("\n")))
            key, buf, pending = m.group(1), pending + [line], []
        elif key is not None and line.startswith((" ", "\t", "-")):
            buf.extend(pending)
            pending = []
            buf.append(line)
        else:
            pending.append(line)
    if key is not None:
        blocks.append((key, "\n".join(buf).rstrip("\n")))
    return blocks


def sub_blocks(block: str) -> list:
    """[(ключ, текст)] — ключи второго уровня раздела с их вложенным содержимым."""
    subs, key, buf, pending = [], None, [], []
    for line in block.splitlines()[1:]:
        m = re.match(r"^  ([A-Za-z_][\w-]*)\s*:", line)
        if m:
            if key is not None:
                subs.append((key, "\n".join(buf).rstrip("\n")))
            key, buf, pending = m.group(1), pending + [line], []
        elif key is not None and re.match(r"^(   |\t|  -)", line):
            buf.extend(pending)
            pending = []
            buf.append(line)
        else:
            pending.append(line)
    if key is not None:
        subs.append((key, "\n".join(buf).rstrip("\n")))
    return subs


def fill_trust_defaults(text: str) -> tuple:
    """(текст, что записано) — значения доверия по умолчанию в конфиг проекта.

    Правятся только пустые списки и отсутствующие ключи доверия: всё, что проект задал сам,
    и остальной текст конфига остаются как были. Ключ `verify.trusted_sections`, который
    никто не читал, убирается. Повторный вызов ничего не меняет.
    """
    from aurora_common import TRUST_DEFAULTS, yaml_list
    lines = text.splitlines(keepends=True)
    if lines and not lines[-1].endswith("\n"):
        lines[-1] += "\n"
    done = []
    kept = [ln for ln in lines if not re.match(r"^\s+trusted_sections\s*:", ln)]
    if len(kept) != len(lines):
        lines = kept
        done.append("trusted_sections убран")

    # Прежнее умолчание справочных веток (ветки «описания системы» по названию) заменяется
    # новым: вики доверена как справочник или задачей Jira (решение 25.09.2026). Список,
    # который проект правил сам, не трогаем.
    from aurora_common import LEGACY_TRUSTED_BRANCHES
    for i, ln in enumerate(lines):
        m = re.match(r"^(\s*)trusted_branches\s*:\s*\[([^\]]*)\]", ln)
        if m:
            got = {x.strip().strip("\"'").casefold() for x in m.group(2).split(",") if x.strip()}
            if got == {k.casefold() for k in LEGACY_TRUSTED_BRANCHES}:
                lines[i] = (f"{m.group(1)}trusted_branches: "
                            f"[{yaml_list(TRUST_DEFAULTS['trusted_branches'])}]\n")
                done.append("trusted_branches: справочные ветки вместо веток по названию")

    def indent(line: str) -> int:
        return len(line) - len(line.lstrip(" "))

    def block(head: str, level: int):
        """(начало, конец) блока `head:` на отступе level; None — блока нет."""
        for i, line in enumerate(lines):
            if line.rstrip() == " " * level + head + ":":
                j = i + 1
                while j < len(lines) and (not lines[j].strip() or indent(lines[j]) > level):
                    j += 1
                while j > i + 1 and not lines[j - 1].strip():
                    j -= 1
                return i, j
        return None

    for key, parent, level in (("trust_statuses", "jira", 2), ("assumption_statuses", "jira", 2),
                               ("trusted_sources", "verify", 0), ("trusted_branches", "verify", 0)):
        value = f"{key}: [{yaml_list(TRUST_DEFAULTS[key])}]"
        at = next((i for i, ln in enumerate(lines) if re.match(rf"^\s*{key}\s*:", ln)), None)
        if at is not None:
            m = re.match(rf"^(\s*){key}\s*:\s*\[\s*\]\s*(#.*)?$", lines[at].rstrip("\n"))
            if m:
                lines[at] = f"{m.group(1)}{value}\n"
                done.append(key)
            continue
        where = block(parent, level)
        if where is None and parent == "verify":
            stop = next((i for i, ln in enumerate(lines) if ln.startswith("privacy:")), len(lines))
            if stop == len(lines):
                if lines and lines[-1].strip():
                    lines.append("\n")
                lines.append("verify:\n")
            else:
                lines[stop:stop] = ["verify:\n", "\n"]
            where = block("verify", 0)
        if where is None:
            continue          # блока jira нет — статусы задачи задавать не к чему
        lines.insert(where[1], " " * (level + 2) + value + "\n")
        done.append(key)
    return "".join(lines), done


# Ключи, которые движок больше не читает: форма их не пишет и из прежнего конфига не
# переносит. `verify.trusted_sections` форма писала, а не читал никто — доверие наследуется
# от источника, а не от раздела базы (решение 15.09.2026).
# Ключи старой схемы `web:`, которые форма прочитала и переписала в записи страниц:
# в конфиге схемы 2 их быть не должно. `robots` не пишется никогда — robots.txt
# соблюдается всегда, настройки «не соблюдать» нет.
RETIRED = {("verify", "trusted_sections"),
           ("web", "robots"), ("web", "depth"), ("web", "other_domains"), ("web", "feed")}


def carry_unmanaged(old: str, new: str) -> str:
    """Перенести из прежнего конфига всё, чего шаблон настройки не пишет.

    Настройка собирает конфиг заново по шаблону, и всё, что шаблону неизвестно, пропадало
    при первом же сохранении формы: на живом проекте так ушли реестр из десяти видов
    документов (`artifacts:`) и настройки отчёта (`reports:`), а объявленная папка проекта
    (`paths → extra_structure_dirs`) пропала бы у следующего. Шаблон знает то, что правит
    форма; остальное — чужое, и форма не вправе его стирать.

    Разделы, которых нет в шаблоне, переносятся целиком в конец файла; ключи второго
    уровня, которых нет в разделе шаблона, — в конец своего раздела. Повторная запись даёт
    тот же текст.
    """
    if not old.strip():
        return new
    new_blocks = top_blocks(new)
    have_top = {k for k, _b in new_blocks}
    old_map = dict(top_blocks(old))
    out = new
    for key, block in new_blocks:
        was = old_map.get(key)
        if not was:
            continue
        have = {k for k, _b in sub_blocks(block)}
        lost = [b for k, b in sub_blocks(was) if k not in have and (key, k) not in RETIRED]
        if lost and block in out:
            out = out.replace(block, block.rstrip("\n") + "\n" + "\n".join(lost), 1)
    extra = [b.strip("\n") for k, b in top_blocks(old) if k not in have_top]
    if extra:
        out = out.rstrip("\n") + "\n\n" + "\n\n".join(extra) + "\n"
    return out


def _strict_int(value):
    """(bool, int): значение формы — целое или диапазон; иначе отказ до записи."""
    word = str(value if value is not None else "").strip()
    return (True, int(word)) if re.fullmatch(r"-?\d+", word) else (False, 0)


def _page_url(item) -> str:
    if isinstance(item, dict):
        return str(item.get("url") or "").strip()
    if isinstance(item, str):
        return item.strip()
    if isinstance(item, (list, tuple)) and item:
        return str(item[0] or "").strip()
    return ""


def _page_trusted(item) -> bool:
    if isinstance(item, dict):
        return _as_bool(item.get("trusted"), False)
    if isinstance(item, (list, tuple)) and len(item) > 1:
        return _as_bool(item[1], False)
    return False


def validate_web_answers(project, answers: dict) -> tuple:
    """(код, текст) отказа формы или ("", ""). Код — из RFC §4.11, текст без URL.

    Проверка стоит до записи: `-1`, `1000`, `abc` и фиксированный `max_memory_mb`
    не должны ни попасть в конфиг, ни создать ключ или кэш. Полный seed при этом
    принимается: он уйдёт только в `.aurora/cache/web_seeds.json`.
    """
    pages = answers.get("web_pages")
    if pages is not None:
        if not isinstance(pages, list):
            return "url-invalid", "Веб-страницы: нужен список ссылок"
        for item in pages:
            url = _page_url(item)
            if not url:
                continue
            problem = url_problem(url)
            if problem:
                return "url-invalid", f"Веб-страница: {problem}"
            if isinstance(item, dict) and "seed_query_sha256" in item:
                value = str(item.get("seed_query_sha256") or "").strip()
                if value and not re.fullmatch(r"[0-9a-f]{64}", value):
                    return "limit-invalid", "seed_query_sha256: нужен HMAC-SHA256 (64 hex)"

    options = answers.get("web_page_options")
    if options is not None:
        if not isinstance(options, dict):
            return "limit-invalid", "Параметры веб-страниц: нужен объект по адресам"
        for row in options.values():
            if not isinstance(row, dict):
                return "limit-invalid", "Параметры веб-страницы: нужен объект"
            for name in ("depth", "width"):
                if name in row:
                    ok, value = _strict_int(row[name])
                    if not ok or not 0 <= value <= 999:
                        return f"{name}-invalid", f"{name}: целое число 0..999"
            if "domain" in row and str(row["domain"]).strip() not in WEB_DOMAINS:
                return "domain-invalid", "domain: same_origin, registrable или any"
            if "feed" in row and str(row["feed"]).strip().lower() not in (
                    "true", "false", "yes", "no", "да", "нет", "1", "0"):
                return "limit-invalid", "feed: true или false"
            for name in ("max_pages", "max_assets", "max_total_mb", "max_disk_mb", "max_minutes"):
                if name in row:
                    ok, value = _strict_int(row[name])
                    if not ok or value < 0:
                        return "limit-invalid", f"{name}: целое число от 0"

    if "web_schema" in answers and str(answers["web_schema"]).strip() not in ("2",):
        return "limit-invalid", "Схема веб-настроек: поддерживается только 2"
    if "web_assets" in answers and str(answers["web_assets"]).strip().lower() not in (
            "true", "false", "yes", "no", "да", "нет", "1", "0"):
        return "limit-invalid", "assets: true или false"
    for name in ("web_max_pages", "web_max_assets", "web_max_total_mb", "web_max_minutes",
                 "web_max_disk_mb", "web_source_max_disk_mb", "web_max_convert_files",
                 "web_max_convert_minutes", "web_max_requests"):
        if name in answers and str(answers[name] or "").strip() != "":
            ok, value = _strict_int(answers[name])
            if not ok or value < 0:
                return "limit-invalid", f"{name}: целое число от 0"
            if name == "web_max_requests" and value > WEB_MAX_REQUESTS_CAP:
                return "limit-invalid", "max_requests: жёсткий предел 1000000"
    for name, fixed in (("web_max_memory_mb", 512), ("web_max_unpacked_mb", 200),
                        ("web_max_crawl_delay", 5)):
        if name in answers and str(answers[name] or "").strip() != "":
            ok, value = _strict_int(answers[name])
            if not ok or value != fixed:
                return "limit-invalid", f"{name[4:]}: фиксировано {fixed}"
    if "web_allow_proxy" in answers and str(answers["web_allow_proxy"]).strip().lower() not in (
            "true", "false", "yes", "no", "да", "нет", "1", "0"):
        return "limit-invalid", "allow_proxy: true или false"
    if "web_allow_private" in answers:
        raw_hosts = answers["web_allow_private"]
        hosts = raw_hosts if isinstance(raw_hosts, list) else str(raw_hosts or "").split(",")
        for host in hosts:
            word = str(host or "").strip()
            if not word:
                continue          # незаполненное поле формы — не значение
            # Хосты пишутся в YAML одной строкой списка: перевод строки, `#`
            # или запятая внутри имени добавили бы новую настройку.
            if any(ch.isspace() or ch in "#," for ch in word):
                return "limit-invalid", "allow_private: имена хостов без пробелов, # и запятых"

    # Ключ нужен только полному seed с query. Создаётся после всех проверок формы:
    # опечатка в глубине не оставляет за собой файл ключа.
    if any(urlsplit(_page_url(item)).query for item in (pages or [])
           if _url_parts(_page_url(item))) and load_web_query_key(project, create=True) is None:
        return "seed-secret-missing", "Полный адрес seed не сохранён: ключ query недоступен"
    return "", ""


def _yaml_url(value: str) -> str:
    """URL в конфиг: как есть, но с `#` или пробелом — в кавычках."""
    return yaml_str(value) if re.search(r"[\s#]", value) else value


def _render_web(settings: dict, rows: list) -> str:
    """Блок `web:` схемы 2. Неизвестные ключи записей возвращаются после известных."""
    allow_raw = settings.get("web_allow_private")
    allow_private = ", ".join(str(h).strip() for h in allow_raw if str(h).strip()) \
        if isinstance(allow_raw, (list, tuple)) else str(allow_raw or "").strip()
    lines = ["web:",
             f"  schema: {WEB_SCHEMA}",
             f"  assets: {'true' if _as_bool(settings.get('web_assets'), True) else 'false'}"]
    for name in ("max_pages", "max_assets", "max_total_mb", "max_minutes", "max_requests",
                 "max_disk_mb", "max_convert_files", "max_convert_minutes",
                 "max_unpacked_mb", "max_memory_mb", "max_crawl_delay"):
        lines.append(f"  {name}: {_int_or(settings.get('web_' + name), WEB_RUN_LIMITS[name])}")
    lines.append(f"  allow_proxy: {'true' if _as_bool(settings.get('web_allow_proxy'), False) else 'false'}")
    if allow_private:
        hosts = [h.strip() for h in allow_private.split(",") if h.strip()]
        lines.append("  allow_private: [" + ", ".join(hosts) + "]")
    if not rows:
        lines.append("  pages: []")
    else:
        lines.append("  pages:")
        for row in rows:
            url = str(row.get("url") or "").strip()
            lines.append(f"    - url: {_yaml_url(url)}")
            lines.append(f"      trusted: {'true' if _as_bool(row.get('trusted'), False) else 'false'}")
            for name in WEB_PAGE_KEYS:
                default = WEB_SOURCE_LIMITS.get(name, 0)
                value = _int_or(row.get(name), default) if name not in ("domain", "feed") else row.get(name)
                if name == "domain":
                    value = value if value in WEB_DOMAINS else "registrable"
                elif name == "feed":
                    value = "true" if _as_bool(value, False) else "false"
                lines.append(f"      {name}: {value}")
            qhash = _qhash(row.get("seed_query_sha256"))
            lines.append(f"      seed_query_sha256: {qhash or 'null'}")
            lines.extend(str(raw) for raw in (row.get("_extra") or []))
    lines.extend(str(raw) for raw in (settings.get("web_global_extra") or []))
    return "\n".join(lines)


def _web_secret_urls(text: str) -> list:
    """Полные seed-URL с query из блока `web:` — только для переноса в кэш."""
    out = []
    for raw in parse_web_rows(text):
        url = str(raw["values"].get("url") or "").strip()
        parts = _url_parts(url)
        if parts is not None and parts.query:
            out.append(url)
    return out


def migrate_web_seeds(project, texts, key: bytes | None = None):
    """Перенести полные seed-URL из текстов в `.aurora/cache/web_seeds.json`.

    → (ключ, True) или (None, False). Ключ создаётся только здесь, когда полный seed
    действительно есть; без него и без кэша синк не сможет проверить seed, поэтому
    отказ fail-closed — `seed-secret-missing`.
    """
    urls = []
    for text in texts:
        raw = str(text or "").strip()
        # Сюда приходят и целые тексты конфига, и отдельные адреса записей:
        # `write_config` передаёт полный seed из формы, не заворачивая его в YAML.
        if _url_parts(raw) is not None and urlsplit(raw).query:
            urls.append(raw)
        else:
            urls.extend(_web_secret_urls(raw))
    if not urls:
        return key, True
    if key is None:
        key = load_web_query_key(project, create=True)
    if key is None:
        return None, False
    cache = load_web_seed_cache(project)
    for url in urls:
        redacted = redact_url(url)
        qhash = query_sha256(url, key)
        if redacted and qhash:
            cache[web_seed_key(redacted, qhash)] = url
    if not save_web_seed_cache(project, cache):
        return None, False
    return key, True


def _web_span(lines: list):
    """(начало, конец, отступ) блока `web:`; None — блока нет."""
    start, indent = None, 0
    for i, line in enumerate(lines):
        m = re.match(r"^([ \t]*)web\s*:\s*(?:#.*)?\r?\n?$", line)
        if m:
            start, indent = i, len(m.group(1).expandtabs(2))
            break
    if start is None:
        return None
    end = len(lines)
    for i in range(start + 1, len(lines)):
        raw = lines[i].rstrip("\r\n")
        if not raw.strip() or raw.lstrip().startswith("#"):
            continue
        cur = len(raw[:len(raw) - len(raw.lstrip())].expandtabs(2))
        if cur <= indent:
            end = i
            break
    return start, end, indent


def _rewrite_web_row(row_lines: list, key: bytes | None, add_hashes: bool,
                     hash_hints: dict | None = None) -> list:
    """Одна запись страницы: URL редактируется, `seed_query_sha256` при query дописывается."""
    url = ""
    qhash = ""
    for line in row_lines:
        raw = line.rstrip("\r\n")
        if re.match(r"^\s*-\s*url\s*:", raw):
            url = _line_value(raw, "url")
            break
    redacted = _redacted_url(url) if url else ""
    if url and add_hashes and key is not None and _url_parts(url):
        qhash = query_sha256(url, key)
    has_seed_line = any(re.match(r"^\s*(?:-\s+)?seed_query_sha256\s*:", line)
                        for line in row_lines)
    seed_value = ""
    for line in row_lines:
        if re.match(r"^\s*(?:-\s+)?seed_query_sha256\s*:", line):
            seed_value = _line_value(line.rstrip("\r\n"), "seed_query_sha256")
            break
    explicit_hash = _qhash(seed_value)
    # Подсказку из старого конфига берём только когда строки хеша нет: явный
    # `null` в тексте — это снятый query, и возвращать старый хеш нельзя.
    if not qhash and add_hashes and hash_hints is not None and not has_seed_line:
        pending = hash_hints.get(redacted) or []
        qhash = pending.pop(0) if pending else ""
    # Текст мог прийти уже редактированным, с готовым хешем, а ключа под рукой
    # может не быть: тогда сохраняем проверенный хеш, а не обнуляем его. Если
    # старый конфиг знает этот URL, хеш относится к нему; у нового URL он чужой.
    if not qhash and add_hashes and explicit_hash \
            and (hash_hints is None or redacted in hash_hints):
        qhash = explicit_hash
    out, done_hash, key_indent = [], False, 6
    for line in row_lines:
        raw, nl = line.rstrip("\r\n"), line[len(line.rstrip("\r\n")):]
        m = re.match(r"^(\s*)(?:-\s+)?([A-Za-z_][\w-]*)\s*:", raw)
        if m:
            key_indent = len(m.group(1)) + (2 if raw.lstrip().startswith("-") else 0)
        if m and m.group(2) == "url":
            out.append(f"{raw[:m.start(2)]}url: {_yaml_url(redacted)}{nl}")
            continue
        if m and m.group(2) == "seed_query_sha256":
            if qhash:
                out.append(f"{raw[:m.start(2)]}seed_query_sha256: {qhash}{nl}")
            elif add_hashes:
                # При сохранении из редактора URL мог смениться: старый хеш от
                # прежнего seed к нему не относится и только путал бы синк.
                out.append(f"{raw[:m.start(2)]}seed_query_sha256: null{nl}")
            else:
                out.append(line)
            done_hash = True
            continue
        out.append(line)
        if m and m.group(2) == "trusted" and not done_hash and qhash and not has_seed_line:
            out.append(" " * key_indent + f"seed_query_sha256: {qhash}{nl}")
            done_hash = True
    if qhash and not done_hash:
        out.append(" " * key_indent + f"seed_query_sha256: {qhash}\n")
    return out


def _rewrite_web_text(text: str, key: bytes | None = None, add_hashes: bool = False,
                      drop_robots: bool = False, hash_hints: dict | None = None) -> str:
    lines = text.splitlines(keepends=True)
    span = _web_span(lines)
    if span is None:
        return text
    start, end, indent = span
    out = lines[:start + 1]
    i = start + 1
    while i < end:
        raw = lines[i].rstrip("\r\n")
        cur = len(raw[:len(raw) - len(raw.lstrip())].expandtabs(2))
        m_robot = re.match(r"^(\s*)robots\s*:", raw)
        if drop_robots and m_robot and cur > indent:
            base = cur
            i += 1
            while i < end:
                nxt = lines[i].rstrip("\r\n")
                if not nxt.strip():
                    i += 1
                    continue
                nxt_indent = len(nxt[:len(nxt) - len(nxt.lstrip())].expandtabs(2))
                if nxt_indent <= base:
                    break
                i += 1
            continue
        m_row = re.match(r"^(\s*)-\s+[A-Za-z_][\w-]*\s*:", raw)
        if m_row and cur > indent:
            row_end = i + 1
            while row_end < end:
                nxt = lines[row_end].rstrip("\r\n")
                if not nxt.strip():
                    row_end += 1
                    continue
                nxt_indent = len(nxt[:len(nxt) - len(nxt.lstrip())].expandtabs(2))
                if nxt_indent <= cur:
                    break
                row_end += 1
            out.extend(_rewrite_web_row(lines[i:row_end], key, add_hashes, hash_hints))
            i = row_end
            continue
        out.append(lines[i])
        i += 1
    out.extend(lines[end:])
    return "".join(out)


def redact_config_text(text: str, key: bytes | None = None) -> str:
    """Текст конфига для отдачи наружу: в `web.pages[].url` остаётся `scheme://host/path`.

    Если передан ключ, у полного seed с query появляется `seed_query_sha256`: копия
    «до» остаётся пригодной для отката, но сам query в неё не возвращается.
    """
    return _rewrite_web_text(text, key=key, add_hashes=key is not None, drop_robots=False)


def prepare_config_text(project, text: str) -> str:
    """Сохраняемый текст конфига: полные seed — в кэш, в тексте — редактированный URL.

    Читает прежний файл: полный seed мог быть записан до этой версии и в присланном
    тексте его уже нет (панель показывает редактированный). Ошибка ключа/кэша —
    `WebConfigError("seed-secret-missing")`; конфиг в этом случае не пишется.
    """
    path = Path(project) / "aurora.config.yaml"
    old = path.read_text(encoding="utf-8") if path.is_file() else ""
    key, ok = migrate_web_seeds(project, [old, text])
    if not ok:
        raise WebConfigError("seed-secret-missing",
                             "Полный адрес seed не сохранён: ключ или кэш недоступны")
    # Панель присылает редактированный URL без query и без хеша. Если старый
    # конфиг знал `seed_query_sha256`, возвращаем его на место: иначе первое
    # сохранение текста конфига разорвало бы связь с уже перенесённым в кэш seed.
    # Пустой хеш тоже занимает место в очереди: у двух записей с одним путём
    # (простая и с query) он не даёт простой записи забрать чужой хеш.
    explicit = {_qhash(raw["values"].get("seed_query_sha256"))
                for raw in parse_web_rows(text)}
    explicit.discard("")
    hints = {}
    for row in read_config_text(old, key=key).get("web_page_rows", []):
        qhash = str(row.get("seed_query_sha256") or "").strip()
        if row.get("url"):
            hints.setdefault(row["url"], []).append(_qhash(qhash))
    for pending in hints.values():
        pending[:] = [qhash for qhash in pending if not qhash or qhash not in explicit]
    return _rewrite_web_text(text, key=key, add_hashes=True, drop_robots=True,
                             hash_hints=hints)


def cards_example(old: str) -> tuple:
    """(прежний конфиг без примера, пример для нового) — закомментированный пример блока `cards:` (типы карточек).

    Настоящего блока форма не пишет: его ведёт панель («Типы карточек») или человек, а при сохранении формы его
    переносит `carry_unmanaged`, как любой раздел, которого шаблон не знает. Пока блока нет, пример напоминает,
    что он бывает, и стоит в конце нового конфига; блок есть — пример не повторяется рядом с ним. Пример прежнего
    конфига снимается до переноса: иначе его комментарии прилипли бы к следующему разделу и удваивались при
    каждом сохранении. Пример живёт в `card_types.py`: тот же текст лежит в `templates/aurora.config.yaml.template`,
    и тест сверяет их.
    """
    try:
        from card_types import CARDS_CONFIG_EXAMPLE
    except Exception:  # noqa: BLE001 — подсказка в конфиге не повод ронять сохранение формы
        return old, ""
    old = old.replace(CARDS_CONFIG_EXAMPLE, "")
    if any(key == "cards" for key, _block in top_blocks(old)):
        return old, ""
    return old, "\n" + CARDS_CONFIG_EXAMPLE


def paths_value(text: str, key: str, default: str) -> str:
    """Значение ключа `paths:` из прежнего конфига для записи обратно (строка в одну строку YAML).

    Пишем так же, как читают выгрузчики (`yaml_scalar`): простой путь — как есть, с «#» или «:» —
    в кавычках. Нет ключа или он пуст — умолчание.
    """
    value = yaml_scalar(text, key, "").strip()
    if not value or any(ord(ch) < 32 for ch in value):
        return default
    return yaml_str(value) if re.search(r"[#:]|^[\"'\[\]{}&*!|>%@`]", value) else value


def write_config(path: Path, c: dict):
    # Поля доверия пустыми не пишутся: пустое поле — значения по умолчанию, и в конфиг они
    # попадают явно, чтобы настройку было видно и её правили, а не угадывали.
    from aurora_common import TRUST_DEFAULTS, yaml_list
    c = dict(c)
    for key, values in TRUST_DEFAULTS.items():
        if not str(c.get(key) or "").strip():
            c[key] = yaml_list(values)
    roots = "[]"
    if c["sync_roots"]:
        lines = []
        for pid, title, trusted in c["sync_roots"]:
            # ссылку собираем только для настоящего номера: иначе в конфиг попадал
            # адрес вида …?pageId=https://…/display/… — бессмысленный и вводящий в заблуждение
            url = (f"{c['conf_url'].rstrip('/')}/pages/viewpage.action?pageId={pid}"
                   if c["conf_url"] and str(pid).isdigit() else "")
            # Галочку пишем только поставленную: у корня Confluence «не отмечено» значит
            # «работают правила» (справочник, задача, история), а не «не доверять», как у
            # веб-ссылки, — и `trusted: false` читался бы неверно.
            lines.append(f'      - page_id: "{pid}"\n        title: "{title}"'
                         + (f'\n        url: "{url}"' if url else "")
                         + ("\n        trusted: true" if trusted else ""))
        roots = "\n" + "\n".join(lines)
    old_text = path.read_text(encoding="utf-8") if path.is_file() else ""
    key, ok = migrate_web_seeds(path.parent, [old_text])
    if not ok:
        raise WebConfigError("seed-secret-missing",
                             "Полный адрес seed не сохранён: ключ или кэш недоступны")
    old = read_config_text(old_text, key=key)
    explicit_rows = c.get("web_page_rows") is not None
    rows = c.get("web_page_rows")
    if rows is None:
        if "web_pages" in c:
            rows = []
            for item in c.get("web_pages") or []:
                if isinstance(item, dict):
                    rows.append(dict(item))
                else:
                    rows.append({"url": _page_url(item), "trusted": _page_trusted(item)})
        else:
            rows = [dict(row) for row in old["web_page_rows"]]
    else:
        rows = [dict(row) for row in rows]
    # Хеши, которые пришли в строках, уже заняты: второй записи с тем же
    # редактированным URL нельзя отдать тот же хеш, иначе два seed сольются.
    used_hashes = {_qhash(row.get("seed_query_sha256")) for row in rows
                   if _qhash(row.get("seed_query_sha256"))}
    for row in rows:
        for name, default in WEB_SOURCE_LIMITS.items():
            row.setdefault(name, default)
        for name, default in WEB_PAGE_DEFAULTS.items():
            row.setdefault(name, default)
        row.setdefault("domain", "registrable")
        row.setdefault("feed", False)
        # Панель видит только редактированный URL и присылает его без хеша. Хеш
        # прежней записи берём из уже прочитанного старого конфига (ключ найден
        # выше), иначе после первого сохранения формы seed перестал бы совпадать
        # с кэшем, хотя полный URL там остался.
        # Явно присланная строка уже решала, какой seed к ней относится: пустой
        # хеш с пометкой `_clear_hash` — это снятый query, а не забытое поле.
        # Остальные строки без хеша могут опираться на старый конфиг.
        if (not explicit_rows or not row.get("_clear_hash")) \
                and not _qhash(row.get("seed_query_sha256")):
            same = next((old_row for old_row in old["web_page_rows"]
                         if old_row.get("url") == row.get("url")
                         and _qhash(old_row.get("seed_query_sha256"))
                         and _qhash(old_row.get("seed_query_sha256")) not in used_hashes), None)
            if same:
                row["seed_query_sha256"] = _qhash(same.get("seed_query_sha256"))
                used_hashes.add(row["seed_query_sha256"])
    # Полный seed с query живёт только в кэше. Перенос до записи конфига: при отказе
    # ключа/кэша конфиг не меняется, а настройка называет `seed-secret-missing`.
    key, ok = migrate_web_seeds(path.parent, [old_text] + [str(row.get("url") or "") for row in rows],
                                key=key)
    if not ok:
        raise WebConfigError("seed-secret-missing",
                             "Полный адрес seed не сохранён: ключ или кэш недоступны")
    for row in rows:
        url = str(row.get("url") or "").strip()
        if key is not None and _url_parts(url) and urlsplit(url).query:
            qhash = query_sha256(url, key)
            row["url"] = redact_url(url)
            row["seed_query_sha256"] = qhash
    settings = {}
    for name in WEB_RUN_LIMITS:
        value = c.get("web_" + name, old.get("web_" + name, WEB_RUN_LIMITS[name]))
        settings["web_" + name] = value if str(value if value is not None else "").strip() != "" \
            else WEB_RUN_LIMITS[name]
    settings["web_assets"] = c.get("web_assets", old.get("web_assets", "true"))
    settings["web_allow_proxy"] = c.get("web_allow_proxy", old.get("web_allow_proxy", False))
    settings["web_allow_private"] = (c.get("web_allow_private")
                                     if c.get("web_allow_private") is not None
                                     else old.get("web_allow_private", ""))
    settings["web_global_extra"] = c.get("web_global_extra", old.get("web_global_extra", []))
    web = _render_web(settings, rows)
    sources, sync_skills = source_sections(path.parent, c["slug"], old_text)
    # Пути зеркал в `paths:` читают выгрузчики (confluence_export, jira_export), а реестр и doctor — `sources:`:
    # путь, который владелец задал сам (`Sources/Wiki (old)`), остаётся тем же в обоих разделах, иначе синк
    # пишет в одну папку, а реестр считает зеркалом другую. Умолчание — только когда ключа в конфиге нет.
    out_confluence = paths_value(old_text, "sources_confluence", "Sources/Confluence")
    out_jira = paths_value(old_text, "sources_jira", "Sources/JIRA")
    # Ключи блока confluence, которых форма не спрашивает, но движок читает (политика вложений):
    # carry_unmanaged переносит только второй уровень, а confluence лежит на третьем.
    old_conf = confluence_block(old_text)       # тот же разбор, что у read_config, синка и панели
    att_keys = ""
    for key, ckey in (("attachments", "conf_attachments"), ("attachment_max_mb", "conf_attachment_max_mb")):
        if c.get(ckey) is not None:          # значение задано (форма, диалог): пусто — ключа нет
            value = str(c[ckey]).strip()
        else:                                # словарь собран не read_config'ом — берём из прежнего конфига
            # слово справа от ключа, комментарий в конце строки отбрасывается
            value = yaml_word(old_conf, key, "") if old_conf else ""
        if value and re.fullmatch(r"[A-Za-z0-9.,]+", value):
            att_keys += f"\n    {key}: {value}"
    # Родитель публикации (`ship:publish`): форма его не спрашивает, но движок читает — без переноса сохранение формы
    # стирало бы его, как раньше стирало политику вложений.
    parent = yaml_scalar(old_conf, "publish_parent", "").strip() if old_conf else ""
    if parent and "\n" not in parent and "\r" not in parent:
        att_keys += f"\n    publish_parent: {yaml_str(parent)}"
    text = f"""# Aurora project configuration (committed). Schema version 1.
# Отредактировать в любой момент: python3 .aurora/scripts/aurora_setup.py
# Секреты (токены) сюда НЕ класть — они в .env.aurora.local (gitignored).
# Агенты и sync-скиллы читают константы проекта ТОЛЬКО отсюда.

aurora:
  version: 1

project:
  name: "{c['name']}"
  slug: "{c['slug']}"

skills:
  required:
    - name: aurora-vault
      via: repo
  recommended:
    - name: mcp-atlassian
      via: cursor-mcp
      note: "Authenticate in Cursor MCP with YOUR Atlassian account (never commit tokens)."
{sync_skills}
{sources}
atlassian:
  confluence:
    base_url: "{c['conf_url']}"
    space: "{c['conf_space']}"{att_keys}
    sync_roots: {roots}
  jira:
    base_url: "{c['jira_url']}"
    project_key: "{c['jira_key']}"
    default_jql: {yaml_str(c['jira_jql'])}
    trust_statuses: [{c['trust_statuses']}]
    assumption_statuses: [{c['assumption_statuses']}]
  auth:
    mode: mcp_user

# Веб-страницы: свой список, отдельный от корней Confluence. Страница из интернета и
# страница корпоративной вики приходят из разных мест и доверяются по разным правилам.
# Задаче доверие даёт её статус, документу — тот, кто его подключил, поэтому галочка
# `trusted` стоит у КАЖДОЙ ссылки. Она уходит в шапку сохранённого файла, и `kb:trust`
# читает её оттуда.
{web}

paths:
  knowledge_db: AuroraKnowledgeDB
  sources_confluence: {out_confluence}
  sources_jira: {out_jira}

verify:
  # Доверие по происхождению (`kb:trust`): что собрано из договора, ТЗ, материалов
  # заказчика или справочной ветки вики, пересказывает уже решённое.
  # trusted_sources — папки и файлы по пути (вики так не доверяется); trusted_branches —
  # справочные ветки вики по названию (целым словом, приставки не мешают). Вики доверена
  # как справочник или задачей Jira по её статусу — одно правило на все проекты. Значения по
  # умолчанию записаны при настройке; пустой список снова означает значения по умолчанию.
  trusted_sources: [{c['trusted_sources']}]
  trusted_branches: [{c['trusted_branches']}]

privacy:
  # Режим kb:scrub — свойство контура, а не вкуса.
  #   off    — репозиторий в закрытом git, те же тексты открыты команде: искать нечего
  #   report — искать и показывать, маскирование только руками
  #   mask   — маскирование ожидается: находки становятся ошибкой
  scrub: {c['scrub']}
  mask_contacts: false   # почта в Reporter:/Assignee: — атрибуция, не ПДн
  include_raw: false     # Raw/ и released/ — доказательства, правка ломает неизменяемость

bootstrap:
  verified_threshold_pct: {c['threshold']}

ask_pipeline:
  # Сколько вопросов «Спросить» хранить вместе с планом и шагами.
  keep_questions: {c.get('keep_questions') or "50"}
"""
    old_text, example = cards_example(old_text)
    path.write_text(carry_unmanaged(old_text, text + example), encoding="utf-8")


# ---------- интерактив ----------

def slugify(name: str) -> str:
    from aurora_common import portable_name
    parts = [p for p in re.split(r"[\s_\-]+", name) if p]
    return portable_name("".join(p[:1].upper() + p[1:] for p in parts), sep="",
                         max_chars=60) or "Project"


def skill_prefixes(target: Path) -> list:
    """Префиксы имён sync-скиллов — из манифестов модулей, а не из списка в коде."""
    try:
        import sources_registry as R
    except ImportError:
        return []
    return sorted({(m.get("run") or {}).get("skill", "")
                   for m in R.installed(str(target)).values()} - {""})


def reconcile_sync_skills(target: Path, slug: str):
    """Привести имена папок sync-скиллов к текущему slug (переименовать при расхождении).

    install мог создать их с угаданным slug; если пользователь сменил slug в setup —
    переименовываем, чтобы конфиг и папки совпадали. Работает без доступа к kit.
    """
    skdir = target / ".claude/skills"
    if not skdir.is_dir():
        return
    for kind in skill_prefixes(target):
        want = skdir / f"{kind}-{slug}"
        existing = [d for d in skdir.glob(f"{kind}-*") if d.is_dir() and d != want]
        if want.exists():
            continue
        if existing:  # переименовать первый найденный
            old = existing[0]
            old.rename(want)
            # поправить имя внутри SKILL.md / skill.json
            for f in want.rglob("*"):
                if f.is_file() and f.suffix in (".md", ".json"):
                    t = f.read_text(encoding="utf-8")
                    t = re.sub(rf"{kind}-\S+", f"{kind}-{slug}", t)
                    f.write_text(t, encoding="utf-8")
            print(f"  переименован скилл: {old.name} → {want.name}")


def run_answers(target: Path, answers: dict) -> int:
    """Настройка по готовым ответам — тем же путём, что и диалог.

    Форму задаёт панель, а записывает всё этот же скрипт: иначе у настройки появилось бы
    два разных способа собрать конфиг, и они разошлись бы на второй же правке.
    Ключи те же, что поля диалога; `sync_roots` — список {page_id, title, trusted}.
    """
    cfg_path = target / "aurora.config.yaml"
    c = read_config(cfg_path)
    code, problem = validate_web_answers(target, answers)
    if code:
        print(f"❌ {code}: {problem}", file=sys.stderr)
        return 2
    for key in ("name", "slug", "conf_url", "conf_space", "jira_url", "jira_key",
                "jira_jql", "scrub", "threshold"):
        if key in answers and str(answers[key]).strip():
            c[key] = str(answers[key]).strip()
    if "keep_questions" in answers:
        value = str(answers["keep_questions"] or "").strip()
        c["keep_questions"] = value if value.isdigit() and int(value) > 0 else "50"
    # Вложения Confluence: режим из трёх слов и предел файла в МБ (целое, 0 — без предела). Проверка
    # до записи: опечатка не должна молча дать самый разрешающий режим. Пусто — ключа нет, действует
    # умолчание; значение, равное умолчанию, ключ не заводит (прежний конфиг остаётся как был).
    # Значение, которое уже лежит в конфиге (дробное, написанное рукой), форма пропускает как есть.
    problem = attachment_answers_problem(answers.get("conf_attachments"), answers.get("conf_attachment_max_mb"),
                                         c["conf_attachment_max_mb"])
    if problem == "mode":
        print(f"❌ attachments: допустимо {', '.join(ATTACH_MODES)}, получено "
              f"«{str(answers['conf_attachments']).strip().lower()}»", file=sys.stderr)
        return 2
    if problem == "limit":
        print(f"❌ attachment_max_mb: нужно целое число от 0, получено "
              f"«{str(answers['conf_attachment_max_mb']).strip()}»", file=sys.stderr)
        return 2
    if "conf_attachments" in answers:
        mode = str(answers["conf_attachments"] or "").strip().lower()
        c["conf_attachments"] = "" if mode == "" or (mode == "all" and not c["conf_attachments"]) else mode
    if "conf_attachment_max_mb" in answers:
        mb = str(answers["conf_attachment_max_mb"] if answers["conf_attachment_max_mb"] is not None else "").strip()
        if mb.isdigit():
            mb = str(int(mb))
        c["conf_attachment_max_mb"] = ("" if mb == "" or (mb == str(ATTACH_MAX_MB) and not c["conf_attachment_max_mb"])
                                       else mb)
    # Поля доверия очищаются: пустой список — настройка по умолчанию, и человек, стерев
    # поле, возвращается к ней. Прочие поля пустой ответ не трогает, как и раньше.
    for key in ("trust_statuses", "assumption_statuses", "trusted_sources", "trusted_branches"):
        if key in answers:
            c[key] = str(answers[key] or "").strip()
    if "sync_roots" in answers:
        roots, unresolved = [], []
        for item in answers["sync_roots"] or []:
            pid = str(item.get("page_id", "")).strip()
            if not pid:
                continue
            m = re.search(r"pageId=(\d+)", pid)     # вставили ссылку целиком — берём номер
            if m:
                pid = m.group(1)
            if not pid.isdigit():
                unresolved.append(pid)
            roots.append((pid, str(item.get("title") or f"page {pid}").strip(),
                          bool(item.get("trusted"))))
        c["sync_roots"] = roots
        for raw in unresolved:
            print(f"⚠️  не номер страницы: {raw}\n"
                  "    синк такой корень использовать не сможет. Confluence показывает номер "
                  "в адресе вида …/pages/viewpage.action?pageId=NNN — либо откройте страницу "
                  "через «…» → Page Information, либо дайте панели разрешить ссылку.",
                  file=sys.stderr)
    if "web_pages" in answers:
        # Пустая строка адреса — человек добавил поле и передумал: молча выбрасываем.
        # Галочка приходит как есть: «не отмечено» — это осознанное «не доверять», а не
        # отсутствие ответа, и превращать её в доверие нельзя ни при каких условиях.
        old_text = cfg_path.read_text(encoding="utf-8") if cfg_path.is_file() else ""
        key = load_web_query_key(target, create=False)
        old_rows = read_config_text(old_text, key=key).get("web_page_rows", [])
        source_disk = WEB_SOURCE_LIMITS["max_disk_mb"]
        if str(answers.get("web_source_max_disk_mb") or "").strip() != "":
            source_disk = _int_or(answers.get("web_source_max_disk_mb"), source_disk)
        options = answers.get("web_page_options") or {}
        used, rows = set(), []
        for item in answers["web_pages"] or []:
            url = _page_url(item)
            if not url:
                continue
            redacted = redact_url(url)
            qhash = query_sha256(url, key) if (key and _url_parts(url)
                                               and urlsplit(url).query) else ""
            if not qhash and isinstance(item, dict):
                qhash = str(item.get("seed_query_sha256") or "").strip()
            def same_url(i, redacted=redacted):
                return i not in used and old_rows[i].get("url") == redacted

            # Сначала ищем запись с тем же хешем: у двух seed с одним путём
            # (один с query, другой без) пустой хеш не должен забирать чужую
            # запись и её настройки. Затем — любую с тем же путём: панель,
            # приславшая только редактированный URL, сохраняет прежнюю глубину.
            if qhash:
                found = next((i for i in range(len(old_rows))
                              if same_url(i) and old_rows[i].get("seed_query_sha256") == qhash), None)
            else:
                found = next((i for i in range(len(old_rows))
                              if same_url(i) and not _qhash(old_rows[i].get("seed_query_sha256"))), None)
            if found is None:
                found = next((i for i in range(len(old_rows)) if same_url(i)), None)
            if found is not None:
                used.add(found)
                row = dict(old_rows[found])
            else:
                row = {"url": redacted, "trusted": False, **WEB_PAGE_DEFAULTS,
                       "domain": "registrable", "feed": False, "seed_query_sha256": "",
                       "_extra": [], **WEB_SOURCE_LIMITS}
                row["max_disk_mb"] = source_disk
            # Полный seed нужен `write_config`, чтобы перенести его в кэш; в конфиг
            # он не попадёт — там останется редактированный URL и хеш. Панель,
            # присылающая уже редактированный адрес, сюда query не добавляет.
            row["url"] = url if (_url_parts(url) and urlsplit(url).query) else redacted
            row["trusted"] = _page_trusted(item)
            if qhash:
                row["seed_query_sha256"] = qhash
                row.pop("_clear_hash", None)
            elif isinstance(item, dict) and "seed_query_sha256" in item:
                # Панель явно сказала «query нет» — старый хеш снят, а не забыт.
                row["seed_query_sha256"] = ""
                row["_clear_hash"] = True
            keys = ([f"{redacted}#{qhash[:16]}", f"{redacted}#{qhash}"] if qhash else []) + [redacted, url]
            option = next((options[k] for k in keys if isinstance(options.get(k), dict)), None)
            if option:
                for name in WEB_PAGE_KEYS:
                    if name in option:
                        row[name] = option[name]
                if "seed_query_sha256" in option:
                    row["seed_query_sha256"] = option["seed_query_sha256"]
                for extra_key, extra_value in option.items():
                    if extra_key in WEB_PAGE_KEYS or extra_key in ("url", "trusted", "seed_query_sha256"):
                        continue
                    # Ключ приходит из JSON: перевод строки или двоеточие в имени
                    # написали бы в YAML новую настройку вместо чужого ключа.
                    if not re.fullmatch(r"[A-Za-z_][\w-]*", str(extra_key)):
                        continue
                    rendered = (yaml_str(extra_value) if isinstance(extra_value, str)
                                else json.dumps(extra_value, ensure_ascii=False))
                    line = f"      {extra_key}: {rendered}"
                    extras = row.setdefault("_extra", [])
                    pattern = re.compile(rf"^\s*{re.escape(str(extra_key))}\s*:")
                    for index, old_line in enumerate(extras):
                        if pattern.match(old_line):
                            extras[index] = line
                            break
                    else:
                        extras.append(line)
            rows.append(row)
        c["web_page_rows"] = rows
        c["web_pages"] = [(redact_url(row["url"]) or row["url"], row["trusted"]) for row in rows]
        c["web_schema"] = "2"
    for name in WEB_RUN_LIMITS:
        field = "web_" + name
        if field in answers and str(answers[field] if answers[field] is not None else "").strip() != "":
            c[field] = _int_or(answers[field], WEB_RUN_LIMITS[name])
    if "web_assets" in answers:
        c["web_assets"] = "true" if _as_bool(answers["web_assets"], True) else "false"
    if "web_allow_proxy" in answers:
        c["web_allow_proxy"] = _as_bool(answers["web_allow_proxy"], False)
    if "web_allow_private" in answers:
        raw = answers["web_allow_private"]
        hosts = raw if isinstance(raw, list) else str(raw or "").split(",")
        c["web_allow_private"] = ", ".join(str(h).strip() for h in hosts if str(h).strip())
    if c["scrub"] not in ("off", "report", "mask"):
        c["scrub"] = "report"
    reconcile_sync_skills(target, c["slug"])
    try:
        write_config(cfg_path, c)
    except WebConfigError as e:
        print(f"❌ {e.code}: {e.message}", file=sys.stderr)
        return 2
    print(f"✅ Записано: {cfg_path}")
    print(f"   Confluence {c['conf_url']} · пространство {c['conf_space']} · "
          f"корней синка {len(c['sync_roots'])}")
    print(f"   Jira {c['jira_url']} · проект {c['jira_key']}")
    print(f"   Приватность: {c['scrub']} · порог bootstrap: {c['threshold']}%")
    return 0


INPUT_ENDED = False


def read_line(prompt: str) -> str:
    """Строка ответа. Конец ввода — не авария: это пустая строка, то есть «оставить как есть».

    Запущенный из скрипта, конвейера или с закрытым `stdin`, мастер падал с `EOFError` на первом
    же вопросе и показывал человеку трассировку.
    """
    global INPUT_ENDED
    try:
        return input(prompt)
    except EOFError:
        INPUT_ENDED = True
        print()
        return ""


def run(target: Path, interactive: bool):
    cfg_path = target / "aurora.config.yaml"
    c = read_config(cfg_path)
    editing = cfg_path.is_file()

    print(f"\n{'Редактирование' if editing else 'Настройка'} проекта Aurora — {target}")
    print("Пустой ввод оставляет текущее значение в [скобках].\n" if interactive else "(неинтерактивно)\n")

    def ask(prompt, cur, allow_empty=True):
        if not interactive:
            return cur
        raw = read_line(f"  {prompt} [{cur}]: ").strip()
        if not raw:
            return cur
        return raw

    # 1. проект
    c["name"] = ask("Название проекта", c["name"] or "My Project")
    default_slug = c["slug"] or slugify(c["name"])
    c["slug"] = ask("Slug (латиница, для имён скиллов)", default_slug)

    # 2. Confluence
    print("\nConfluence:")
    c["conf_url"] = ask("base URL", c["conf_url"] or "https://confluence.example.com")
    c["conf_space"] = ask("space key", c["conf_space"] or c["slug"])
    if interactive:
        # Корней синка почти всегда несколько (разделы пространства). Раньше добавление
        # пряталось за вопросом «действие [оставить/clear/add]», и на Enter не добавлялось
        # ничего — человек уходил с одним корнем или без корней вовсе.
        if c["sync_roots"]:
            print(f"\n  Корневые страницы для синка — сейчас {len(c['sync_roots'])}:")
            for pid, title, trusted in c["sync_roots"]:
                print(f"    · {pid} — {title}" + (" · доверять" if trusted else ""))
            act = ask("  Оставить как есть / добавить ещё / очистить [оставить/add/clear]",
                      "оставить").lower()
            if act.startswith("c"):
                c["sync_roots"] = []
            add_more = act.startswith(("a", "д", "c"))
        else:
            print("\n  Корневые страницы для синка. Тянется страница и всё её поддерево,"
                  "\n  поэтому обычно указывают несколько разделов пространства.")
            add_more = True
        while add_more:
            n = len(c["sync_roots"]) + 1
            pid = read_line(f"    {n}) page_id (Enter — закончить): ").strip()
            if not pid:
                break
            if not pid.isdigit():
                # человек вставил ссылку целиком — вытащим номер сами
                import re as _re
                m = _re.search(r"pageId=(\d+)", pid)
                if m:
                    pid = m.group(1)
                else:
                    print("       нужен номер страницы из URL (…viewpage.action?pageId=NNN)")
                    continue
            title = read_line("       название (Enter — по номеру): ").strip() or f"page {pid}"
            # Галочка «доверять»: раздел доверен целиком, без задач и историй. Ставят её
            # справочным разделам — логической модели, описанию форматов.
            trusted = ask("       доверять разделу целиком, без задач? [y/N]", "n").lower()
            c["sync_roots"].append((pid, title, trusted.startswith(("y", "д"))))
        if c["sync_roots"]:
            print(f"  → корней синка: {len(c['sync_roots'])}")

    # 3. Jira
    print("\nJira:")
    c["jira_url"] = ask("base URL", c["jira_url"] or "https://jira.example.com")
    c["jira_key"] = ask("project key", c["jira_key"] or c["slug"].upper())
    # если JQL пуст или это авто-шаблон для другого ключа — пересобрать под текущий ключ
    auto = re.fullmatch(r"project = \S+ ORDER BY updated DESC", c["jira_jql"] or "")
    default_jql = (f"project = {c['jira_key']} ORDER BY updated DESC"
                   if not c["jira_jql"] or auto else c["jira_jql"])
    c["jira_jql"] = ask("default JQL", default_jql)

    # 4. приватность
    print("\nПриватность (kb:scrub): off — закрытый контур, ПДн не ищем; "
          "report — показывать находки; mask — маскирование обязательно")
    while True:
        mode = ask("Режим off/report/mask", c["scrub"] or "report").strip().lower()
        if mode in ("off", "report", "mask"):
            c["scrub"] = mode
            break
        print("    Допустимо: off, report, mask")

    # 5. bootstrap
    c["threshold"] = ask("\nBootstrap: порог % verified для строгого ретрива", c["threshold"] or "20")

    reconcile_sync_skills(target, c["slug"])
    write_config(cfg_path, c)
    print(f"\n✅ Записано: {cfg_path}")
    if INPUT_ENDED:
        print("   (ввод закончился — остальные значения оставлены как были; "
              "изменить позже: запустите скрипт снова)")
    print(f"   Confluence space {c['conf_space']} · {len(c['sync_roots'])} корневых страниц · Jira {c['jira_key']}")
    print("\nДальше:")
    print("  • проверка:  в панели `kit:doctor`")
    print(f"  • синк:      /confluence-sync-{c['slug']} · /jira-export-{c['slug']}")
    print("  • сборка:    /aurora-vault build")
    print("  • изменить настройки позже — просто запустите этот скрипт снова.")
    return 0


def main():
    ap = argparse.ArgumentParser(description="Интерактивная настройка проекта Aurora")
    ap.add_argument("--target", default=".", help="Корень проекта (по умолчанию — текущая папка)")
    ap.add_argument("--non-interactive", action="store_true", help="Без вопросов (значения по умолчанию/текущие)")
    ap.add_argument("--json", metavar="FILE",
                    help="ответы из JSON-файла или '-' для stdin (режим формы: панель)")
    a = ap.parse_args()
    target = Path(a.target).expanduser().resolve()
    if not (target / "AuroraKnowledgeDB").is_dir() and not (target / "aurora.config.yaml").is_file():
        print(f"⚠️  {target} не похоже на проект Aurora (нет AuroraKnowledgeDB/ и aurora.config.yaml).", file=sys.stderr)
        print("   Разверните сначала: python3 aurora.py new <target>", file=sys.stderr)
        return 1
    if a.json:
        import json as _json
        raw = sys.stdin.read() if a.json == "-" else Path(a.json).read_text(encoding="utf-8")
        try:
            answers = _json.loads(raw or "{}")
        except Exception as e:
            print(f"aurora_setup: не разобран JSON с ответами: {e}", file=sys.stderr)
            return 2
        return run_answers(target, answers)
    try:
        return run(target, interactive=not a.non_interactive)
    except KeyboardInterrupt:
        # Конфиг пишется в самом конце, поэтому прерванный мастер не оставляет ничего.
        print("\nПрервано — ничего не записано.", file=sys.stderr)
        return 130


if __name__ == "__main__":
    sys.exit(main())

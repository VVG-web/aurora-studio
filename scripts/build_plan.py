#!/usr/bin/env python3
"""build_plan.py — план и учёт извлечения карточек (фреймворк «Аврора»).

Извлечение знаний из источника — работа модели: понять текст и выделить атомарные темы.
А вот что уже обработано, что изменилось, в каком порядке идти и сколько за раз брать —
механика. Без неё `build` на живом проекте пришлось резать руками на фазы P1–P5 и писать
отчёты вручную.

  python3 .aurora/scripts/build_plan.py                     # план: что осталось, партиции
  python3 .aurora/scripts/build_plan.py --partition 2       # только партия №2
  python3 .aurora/scripts/build_plan.py --done <файл> --cards N   # отметить обработанным
  python3 .aurora/scripts/build_plan.py --status            # прогресс по манифесту

Порядок обхода задан `build.md` (сначала терминология, потом то, что на неё ссылается):
Reference → Statuses → Raw/project → Raw/customer → Raw/brd → Raw/srs → Raw/contract → Raw/laws → Sources/Confluence → Sources/Web →
Raw/Extracted (тексты вложений страниц) → встречи. Законы, контракты и договоры, которые цитируют по статьям и пунктам, в план
не входят: их нарезает `kb:cite` (`legal_slicer`, `cited: true|false` в шапке источника). Страницы идут раньше своих вложений: карточка страницы уже есть, когда
знание из вложения дописывается в неё, а не заводит рядом документ-двойник. Внутри группы —
по возрастанию размера: мелкие источники дают карточки быстрее и наполняют глоссарий,
на который опираются крупные.

Состояние — `AuroraKnowledgeDB/meta/manifest.json` (тот же файл, что ведёт `build`):
для каждого источника хеш, дата обработки и число извлечённых карточек. Изменился
источник — он снова попадает в план; не изменился — пропускается.

Панель: `kb:build`
В отчётах и рекомендациях называйте эту команду так, как она называется в панели
и в реестре, — а не путём к скрипту: человек нажимает кнопку, а не набирает python3.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import sys
from contextlib import ExitStack
from typing import BinaryIO

from sources_core import SERVICE_RE  # noqa: E402
from aurora_common import (HEAD_BLOCK_TAIL, KB_ROOT, aliases as card_aliases, card_filename,
                           head_text,
                           card_sources, fold_hard, sources_block,
                           quote_safe, split_frontmatter, split_tail, translit_names, walk_md,
                           is_closed_card, is_meeting, is_record_mirror, meeting_turns, title_from_stem, with_meeting_mark)
from aurora_common import (WEB_RECOVERY_REQUIRED, frontmatter as _head_fields, project_web_recovery,
                           web_page_blocked)  # noqa: E402

MANIFEST = os.path.join(KB_ROOT, "meta", "manifest.json")
from aurora_common import TODAY, file_hash, replace_file  # noqa: E402 — дата в UTC, одна на движок
from aurora_common import link_escapes, safe_walk  # noqa: E402 — чтение без ссылок за пределы проекта
import legal_slicer as LS  # noqa: E402 — какие источники цитируемые (`kb:cite`), а не материал для разбора
from card_types import (UnknownCardType, fit_kind, registry_for, render_card,  # noqa: E402 — единый источник
                        section_type_table, try_write_card)  # «раздел → тип», шапка по шаблону и вход записи

# Порядок групп — из build.md: терминология раньше того, что на неё ссылается.
GROUPS = [
    # Рукописные справочники человека лежат в `Raw/reference/` (мастер) и стоят в базе зеркалом (`built: machine`): зеркало —
    # результат, `derived_card()` его отсеивает, а терминология из него в базе уже до разбора (шаг `kb:record --mirror`
    # маршрутов). `Raw/reference` в группы НЕ входит: иначе из того же файла родилась бы вторая карточка. Сама группа остаётся
    # для проектов, где рукописный справочник ещё не перенесён в `Raw/` (`kb:record --migrate`) — устаревающая.
    ("Reference", os.path.join(KB_ROOT, "Reference")),
    # `Raw/corrections` здесь НЕТ намеренно. Исправление — не источник, из которого
    # делают карточку: сделай его источником, и рядом с «Заявкой» появится карточка
    # «Исправление: Заявка» — то самое задвоение, от которого уходили. Исправление
    # накладывается на карточку-владельца командой `kb:correct --apply`, и её место —
    # ПОСЛЕ разбора, когда тела карточек уже переписаны моделью.
    ("Raw/project", os.path.join("Raw", "project")),
    ("Raw/customer", os.path.join("Raw", "customer")),
    # Требования идут сверху вниз: бизнес-требования (BRD) раньше спецификации (SRS), которая их разворачивает, — в карточку
    # сущности из SRS дописывается то, что BRD уже назвал, а не заводится рядом двойник. Оба раньше контракта: ТЗ контракта
    # ссылается на термины требований.
    ("Raw/brd", os.path.join("Raw", "brd")),
    ("Raw/srs", os.path.join("Raw", "srs")),
    ("Raw/contract", os.path.join("Raw", "contract")),
    # Законы и контракты, которые нужно цитировать, разбирает `kb:cite`, а не модель: `sources()` такие файлы пропускает
    # (`legal_slicer.is_cited_source`). Здесь остаётся закон с `cited: false` в шапке — обычный документ, который разбирается
    # как все. Без группы он не разбирался бы никем: `Raw/laws` раньше в план не входила вовсе.
    ("Raw/laws", os.path.join("Raw", "laws")),
    ("Confluence", os.path.join("Sources", "Confluence")),
    # Веб-страницы — такой же документ, как страница вики: их наливает `sync:web` по
    # списку адресов, который задал человек. Вложения лежат в `_files/` и в план не
    # идут — обход выше пропускает папки с подчёркивания: картинка и приказ не источник
    # для разбора, а то, на что ссылается разобранная страница.
    ("Web", os.path.join("Sources", "Web")),
    # Тексты вложений страниц (docx, xlsx, pdf) и схем (draw.io, BPMN), которые переводит `kb:ingest-office`:
    # после страниц, потому что знание из вложения дописывается в карточки сущностей, а страница-владелец
    # входит в `sources` карточки (`source_refs`). Черновики из `Workspaces/` сюда не идут: это рабочие
    # материалы задачи, а не источник знания. Транскрипт с `quality: low` в план не берётся, но называется.
    ("Вложения", os.path.join("Raw", "Extracted")),
    # Стенограммы встреч — последними: сказанное в разговоре чаще уточняет уже известное,
    # и дописывать его есть куда, когда документы разобраны. Каждая карточка из встречи
    # несёт пометку об этом (`with_meeting_mark`) — решение пользователя 24.09.2026.
    ("Встречи", os.path.join("Raw", "meetings")),
    # Задач Jira здесь НЕТ, и это правило заказчика, а не настройка. Задача — это
    # работа, а не сущность: карточка из неё выходит пересказом заголовка, а описание у
    # большинства пустое (на живом проекте 40 задач из 78 дали ноль карточек и только
    # засорили план вердиктами «пусто»).
    #
    # Зеркало Jira при этом остаётся полноправным источником — но не знания, а ДОВЕРИЯ:
    # `ops:trace-table` связывает задачи с артефактами по кодам, `kb:trust` считает по
    # их статусам класс доверия карточки. Оба читают зеркало напрямую, минуя план, —
    # поэтому исключение задач из разбора ничего из этого не ломает.
]
# README.md — описание папки от кита (`folder_guides.py`), а не документ проекта.
SKIP = ("sync_state.md", "update_log.md", "manifest.json", "_index.md", "index.md", "README.md")
WEB_HEAD_BYTES = 4096       # шапка страницы сайта читается только этим окном (RFC §3.10)



# Сколько знаков шапки смотрит `is_template`: раньше читался весь файл, хотя вердикт
# берётся по началу. Окно вынесено в константу, чтобы чтение и проверка не разъезжались.
TEMPLATE_HEAD_CHARS = 600
MACHINE_COPY_HEAD_CHARS = 800


def _web_digest(stream, prefix: bytes) -> str:
    """Тот же формат, что у file_hash: шапка уже считана, дочитываем остаток."""
    digest = hashlib.md5(prefix)
    if len(prefix) == WEB_HEAD_BYTES:
        while chunk := stream.read(65536):
            digest.update(chunk)
    return digest.hexdigest()[:16]


def _source_head(path: str, *, opened: ExitStack) -> tuple[str, bytes, BinaryIO | None] | None:
    """Шапка и её исходные байты с потоком до конца проверки файла; None при отказе.

    `index.md` в `Sources/Web/**` — страница сайта, её шапка `source_kind: web`; для
    разбора берём первые 4 КБ, `status: incomplete` пропускается. `index.md` Confluence и прочих
    зеркал остаётся служебным: знание там — в файлах рядом, а не в индексе. Ссылка наружу
    не читается вовсе (SEC-05/QA-06, AC-18): читатель плана не должен выдавать источник
    или доверие файлу, который лежит вне зеркала.
    """
    name = os.path.basename(path)
    if not name.endswith(".md") or name.startswith("~"):
        return None
    if link_escapes(path):
        return None                 # ссылка наружу или на секрет — не источник (AC-18)
    if name != "index.md":
        return ("", b"", None) if name not in SKIP else None
    rel = path.replace("\\", "/")
    if not (rel == "Sources/Web" or rel.startswith("Sources/Web/") or "/Sources/Web/" in rel):
        return None
    if web_page_blocked(path):
        return None
    try:
        stream = opened.enter_context(open(path, "rb"))
        raw = stream.read(WEB_HEAD_BYTES)
    except OSError:
        return None
    text = raw.decode("utf-8", "ignore")
    fields = _head_fields(text) if text.startswith("---") else {}
    kind = (fields.get("source_kind") or "").strip().strip('"').strip("'")
    status = (fields.get("status") or "").strip().strip('"').strip("'").lower()
    if kind != "web" or status == "incomplete":
        return None
    if web_page_blocked(path):
        return None
    return text, raw, stream


def is_source_file(path: str) -> bool:
    """Файл — источник знания для плана: правило вместо общего `SKIP`."""
    with ExitStack() as opened:
        return _source_head(path, opened=opened) is not None

# Раздел базы → тип карточки (тот же список, что в kb_lint и kb_fix).
# Код документа в начале имени: «AC-3.4.2 Отправка начислений», «US-4.2.19 Поиск в поле».
# Карточка знания — про объект, а не про бумагу, в которой объект описан: искать будут
# «Отправка начислений», а по коду ходит ссылка. Поэтому код уезжает в синонимы, а имя
# остаётся человеческим. Это перекодирование, а не решение о знании: тот же текст, то же
# знание, другая подпись.
DOC_CODE_RE = re.compile(
    r"^\s*((?:[A-Z]{2,4}[.\-_][A-Z]{2,6}[.\-_])?"
    # Хвост кода — только цифры, точки и дефисы. Было `[\w.\-]*`, а `\w` захватывает и
    # подчёркивание, и кириллицу: на имени «US-5.2.1_Инфраструктура_Дашборда» жадная
    # часть съедала всё название, откат находил первый подходящий разрез — и код
    # обрывался на «US-5.2», а карточке доставалось имя «1_Инфраструктура_Дашборда».
    # Подчёркивание при этом переехало в разделители: в выгрузках оно вместо пробела.
    r"(?:US|AC|BR|NFR|EPIC|TASK|BUG|SPEC|REQ)[-_. ]?\d[\d.\-]*)"
    r"[._\s:\u2014-]+(?=\S)", re.I | re.U)


def split_doc_code(title: str) -> tuple:
    """«AC-3.4.2 Отправка начислений» → («Отправка начислений», ['AC-3.4.2']).

    Ничего не нашли — имя возвращается как было. Остаток короче трёх букв кодом не
    считаем: «US-1 API» — это всё имя, и резать его значит потерять карточку.
    """
    m = DOC_CODE_RE.match(title or "")
    if not m:
        return (title or "").strip(), []
    rest = (title or "")[m.end():].strip(" .:-\u2014")
    if len(rest) < 3:
        return (title or "").strip(), []
    return rest, [m.group(1).strip(" .:-\u2014")]


# Идентификатор модели данных: ER.Сущность или ER.Сущность.Поле. Сегменты — латиница и
# цифры без дефисов: первый дефис после пути уже отделяет человеческую подпись.
ER_PATH_RE = re.compile(r"(?i:er)(?:\.[A-Za-z0-9]+)+")
ER_LABELED_RE = re.compile(r"^((?i:er)(?:\.[A-Za-z0-9]+)+)[-_ ]+(.*[А-Яа-яЁё].*)$")


def split_er_label(title: str) -> tuple:
    """«ER.AS.PDFD-Уведомление-о-статусе» → («ER.AS.PDFD», ['Уведомление о статусе']).

    Код ER — адрес сущности в модели данных, и он же её имя; подпись — синоним, по которому
    сущность находят. Это обратно правилу для кодов документов (`split_doc_code`): там код —
    номер бумаги и уходит в синонимы, здесь код — идентичность (Т-73, Т-74). Голый путь
    поля (`ER.AS.Acc.OGRN`) и всё, что не начинается с ER, возвращается как есть.
    """
    m = ER_LABELED_RE.match((title or "").strip())
    if not m:
        return (title or "").strip(), []
    label = re.sub(r"[-_\s]+", " ", m.group(2)).strip(" .:—")
    if len(label) < 3:
        return (title or "").strip(), []
    return m.group(1), [label]


def find_er_card(code: str, root: str = "") -> str:
    """Карточка с кодом ER — точно по имени, иначе точно по синониму. Пусто — нет такой."""
    base = os.path.join(root, KB_ROOT) if root else KB_ROOT
    by_alias = ""
    for path in walk_md(base, skip_service=True, skip_archive=True):
        if os.path.basename(path)[:-3] == code:
            return path
        if not by_alias and code in card_aliases(head_text(path)):
            by_alias = path
    return by_alias


def add_er_labels(path: str, labels: list) -> None:
    """Дописать подписи сущности ER в синонимы карточки; остальное не трогать."""
    if not labels:
        return
    text = open(path, encoding="utf-8", errors="ignore").read()
    new = [x for x in labels if x not in set(card_aliases(text))]
    head, rest = split_frontmatter(text)
    if not new or head is None:
        return
    items = "".join(f'\n  - "{x}"' for x in new)
    if re.search(r"(?m)^aliases:\s*\[\s*\]\s*$", head):
        head = re.sub(r"(?m)^aliases:\s*\[\s*\]\s*$", lambda _m: "aliases:" + items, head, count=1)
    elif re.search(r"(?m)^aliases:[ \t]*$", head):
        head = re.sub(r"(?m)^aliases:[ \t]*$", lambda _m: "aliases:" + items, head, count=1)
    else:
        head = head.rstrip("\n") + "\naliases:" + items
    put_card(path, "---" + head + "\n---" + rest, "header", text)


def section_type(root: str = "") -> dict:
    """{раздел: тип}, куда разбор вправе класть карточки. Таблица одна на весь движок — реестр типов
    (`card_types`); без шаблонов она прежняя. Разделы типов, которые ведёт только свой скрипт
    (цитируемые документы), сюда не входят: `--to` их отвергал и раньше. `root` — корень проекта,
    когда процесс стоит не в нём (разбор в несколько потоков)."""
    return section_type_table(root or ".", for_build=True)


def put_card(path: str, text: str, op: str, old_text: "str | None" = None) -> bool:
    """Записать карточку через единый вход шаблонов (`card_types.write_card_text`). → записана ли (или та же).

    Нарушение шаблона не роняет разбор: причина идёт в stderr, а результат — «нет»; вызывающий возвращает код 1,
    шаг агента записывает сбой, а источник остаётся в плане и берётся снова.
    """
    _done, why = try_write_card(path, text, op=op, old_text=old_text)
    if why:
        print(f"build_plan: {why}", file=sys.stderr)
        return False
    return True


BARE_CODE_RE = re.compile(r"^[A-ZА-ЯЁ][A-ZА-ЯЁ0-9]*(?:[.\-_][A-ZА-ЯЁ0-9]+)*[.\-_]\d+$")


def is_doc_code(name: str) -> bool:
    """Имя целиком — код документа: «PRJ.SYS.ERD-006», «US-3.6.14». → да/нет.

    `split_doc_code` снимает код, когда за ним идёт название: «US-3.6.14 Отправка». А
    голый код она не узнаёт — и он попадал в «понятия без карточки», где выглядел
    сущностью. Заводить под него карточку значит плодить бумагу вместо знания: по правилу
    базы код живёт в синонимах той карточки, которую он называет.
    """
    return bool(BARE_CODE_RE.match((name or "").strip()))


class ManifestBroken(RuntimeError):
    """Учёт разобранного не читается. Не `SystemExit`: функцию зовут из потоков."""


def load_manifest() -> dict:
    """Учёт разобранного. Нечитаемый манифест — отказ, а не пустой словарь.

    Прежде любая ошибка чтения возвращала `{}`, и следующая же запись затирала весь
    учёт: сто тридцать разобранных источников разом числились неразобранными, план
    вырастал вдвое, а разбор шёл по второму кругу. Поймано на живой пересборке — движок
    заметил («засчитал разобранными −131»), но не остановился.

    Пустой файл и отсутствие файла — законное «ещё ничего не разбирали». Битый файл —
    авария: молча начать с нуля значит потерять часы работы и не сказать об этом.
    """
    if not os.path.isfile(MANIFEST):
        return {}
    raw = open(MANIFEST, encoding="utf-8").read()
    if not raw.strip():
        return {}
    try:
        data = json.loads(raw)
    except ValueError as e:
        # Обычное исключение, а не `SystemExit`: эту функцию зовут и из потоков разбора.
        # `SystemExit` наследует `BaseException`, его не ловит `except Exception` вокруг
        # вызова — поток умер бы, унося с собой и отметку, и внятное сообщение.
        raise ManifestBroken(
            f"манифест разбора не читается — {MANIFEST}: {e}\n"
            "Это учёт того, что уже разобрано. Начать с пустого значит разобрать всё "
            "заново и потерять отметки.\n"
            f"Восстановите файл из git: git checkout -- {MANIFEST}") from None
    if not isinstance(data, dict):
        raise ManifestBroken(f"манифест разбора не словарь — {MANIFEST}")
    return data


def save_manifest(data: dict) -> None:
    """Запись целиком и разом: читатель не должен увидеть половину файла.

    Прямая запись в файл оставляет окно, в котором он оборван. Параллельный поток,
    прочитавший его в этот миг, получал ошибку разбора — а она стоила всего учёта.
    """
    os.makedirs(os.path.dirname(MANIFEST), exist_ok=True)
    # Временный файл — СВОЙ у каждого писателя. С общим именем два процесса пишут в один
    # и тот же файл: один усекает его, пока другой пишет, и после переименования остаётся
    # обрывок чужого содержимого за закрывающей скобкой. Ровно это и вышло на живой
    # пересборке — манифест стал нечитаемым при неделимой, казалось бы, записи.
    import tempfile
    fd, tmp = tempfile.mkstemp(dir=os.path.dirname(MANIFEST) or ".",
                               prefix=".manifest-", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=1, sort_keys=True)
            f.flush()
            os.fsync(f.fileno())
        replace_file(tmp, MANIFEST)
    except BaseException:
        # Не оставляем мусор рядом с базой: недописанный временный файл никому не нужен.
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


LOW_QUALITY: list = []         # транскрипты с `quality: low`, не вошедшие в последний `sources()`


def low_quality(path: str) -> bool:
    """Транскрипт помечен `quality: low`: текст пуст или не читается, в разбор он не идёт (поле шапки)."""
    try:
        head = open(path, encoding="utf-8", errors="ignore").read(1500)
    except OSError:
        return False
    return bool(re.search(r"(?m)^quality:\s*low\s*$", head.split("\n---\n", 1)[0]))


def sources() -> list:
    """Все файлы-источники по группам, в порядке обхода build.md."""
    return _source_rows()


def _source_rows(manifest: dict | None = None, failures: dict | None = None) -> list:
    """Без манифеста — инвентарь, с ним — готовые строки плана в том же порядке."""
    known = (manifest.get("sources") or {}) if manifest is not None else {}
    out = []
    LOW_QUALITY.clear()
    for group, root in GROUPS:
        if not os.path.isdir(root):
            continue
        for dirpath, dirs, files in safe_walk(root):
            # Папка с подчёркиванием — отложенное: `_outdated`, `_archive`, `_black`.
            # Разбирать устаревшую копию договора наравне с действующей значит заводить
            # карточки, противоречащие друг другу, и тратить на это партию целиком.
            dirs[:] = [d for d in dirs if not d.startswith((".", "_"))]
            if group == "Вложения" and os.path.abspath(dirpath) == os.path.abspath(root):
                dirs[:] = [d for d in dirs if d != "Workspaces"]       # черновики задач — не источник знания
            # В Reference источник — сам справочник (список аббревиатур, кодов, ролей),
            # а не атомарные карточки, извлечённые из него прошлым build'ом.
            if group == "Reference" and os.path.abspath(dirpath) != os.path.abspath(root):
                continue
            for f in sorted(files):
                if not f.endswith(".md"):
                    continue
                path = os.path.join(dirpath, f).replace("\\", "/")
                if root.replace("\\", "/").startswith("Sources/") and SERVICE_RE.search(f):
                    continue  # служебные правила зеркала; в Raw/ это документы заказчика
                with ExitStack() as opened:
                    source = _source_head(path, opened=opened)
                    if source is None:
                        continue
                    head, raw, stream = source
                    head = head.replace("\r\n", "\n").replace("\r", "\n")
                    at_eof = stream is not None and len(raw) < WEB_HEAD_BYTES
                    # Если декодированных знаков не хватило, фильтр сам дочитает своё окно.
                    machine = is_machine_copy(path, head if at_eof or len(head) >= MACHINE_COPY_HEAD_CHARS else None)
                    if human_twin(os.path.join(dirpath, f), machine):
                        continue
                    if machine and low_quality(path):
                        LOW_QUALITY.append(path)
                        continue
                    if retired_page(path) or (group == "Reference" and derived_card(path)):
                        continue
                    try:
                        size = os.path.getsize(path)
                    except OSError:
                        continue
                    if size < 200 or is_template(path, head if at_eof or len(head) >= TEMPLATE_HEAD_CHARS else ""):
                        continue
                    if LS.is_cited_source(path, "", "."):
                        continue
                    if manifest is None:
                        out.append((group, path, size))
                        continue
                    # Хвост нужен только для сверки принятого источника. Ошибка
                    # дочитывания такого файла не должна превращаться в пустой план.
                    digest = None
                    if stream is not None and (known.get(path) or (
                            failures and int((failures.get(path) or {}).get("count", 0)) >= DEFER_AFTER)):
                        digest = _web_digest(stream, raw)
                        if web_page_blocked(path):
                            continue
                    out.append((group, path, size, *state(manifest, path, size, failures, digest=digest)))
    return out


# Источник, из которого база узнаёт термины: глоссарий, список сокращений, справочник
# определений. Узнаём по имени файла и по пути — заголовок внутри читать дорого, а
# названия таких страниц в источниках стандартны.
TERMS_SOURCE = re.compile(
    r"(?i)глоссар|glossary|термин|определени|сокращен|аббревиатур|abbrev|"
    r"обозначени|словар|справочник|definitions|\bspr[-_ ]?\d")


# Шаблон — это форма, а не источник. Разбор честно говорил «пусто» и оставлял его в
# плане навсегда: при каждой пересборке шаблон снова уходил к модели и снова признавался
# пустым. Признак — слово в имени либо незаполненные плейсхолдеры в теле.
TEMPLATE_NAME = re.compile(r"(?i)шаблон|template|_tpl\b")


# Метка стоит в начале имени («[не_используем]ALG-029»), в скобках одним словом («… (Устаревший)»,
# «… (не используем)») или это «Удалить_или_…». Слово внутри обычного названия — «Не используемые
# поля», «Правила (устаревшие поля)», «Удалить_лишние_пробелы» — метка не отзыва, и страница живая.
RETIRED_RE = re.compile(r"(?i)(^\s*\[\s*не[_ ]?использ|\(\s*не[_ ]используем\s*\)"
                        r"|\(\s*устаревш(?:ий|ая|ое|ие)?\s*\)|^удалить[_ ]или[_ ])")


def retired_page(path: str) -> bool:
    """Страница, которую сами авторы вывели из работы: метка в имени или папка «Архив».

    «[не_используем]ALG-029. Полный ФЛК» (91 КБ), «Вариант взаимодействия… (Устаревший)»,
    «Удалить_или_переиспользовать_ALG-145», прежние версии алгоритмов в «…/Архив/» — на
    PRJ-C их разбирали как живые, и в базу шло знание, которое сами авторы отозвали.
    """
    parts = path.replace("\\", "/").split("/")
    return any(os.path.splitext(p)[0].lower() == "архив" or RETIRED_RE.search(p)
               for p in parts[1:])


def _doc_key(name: str) -> str:
    """Имя документа без расширения, пометки расшифровки и разделителей."""
    stem = name[:-3] if name.endswith(".md") else name
    stem = stem[:-len(".converted")] if stem.endswith(".converted") else stem
    return re.sub(r"[\s_\-]+", "", stem.lower())


def is_machine_copy(path: str, head: str | None = None) -> bool:
    """Машинная расшифровка документа: `X.converted.md` или `converted_from:` в шапке."""
    if path.endswith(".converted.md"):
        return True
    if head is None:
        try:
            with open(path, encoding="utf-8", errors="ignore") as f:
                head = f.read(MACHINE_COPY_HEAD_CHARS)
        except OSError:
            return False
    return "converted_from:" in head[:MACHINE_COPY_HEAD_CHARS]


def human_twin(path: str, machine: "bool | None" = None) -> str:
    """Копия того же документа, сделанная человеком, рядом с машинной. → путь или пусто.

    Правило заказчика: есть копия — машинную расшифровку не разбирать. Копию узнавали по
    имени буквально (`X.md` рядом с `X.converted.md`), а человек называет файл по-своему:
    «gf_дКН_представление.md» рядом с расшифровкой «gf_дКН представление.md». Конвертер
    не нашёл копии, положил свою как `X.md`, и одна бумага разбиралась дважды — на PRJ-C
    шесть документов, госконтракт в их числе (6 + 6 карточек), на PRJ-B четыре. Копия
    узнаётся по имени без разделителей; своя шапка у неё без `converted_from:`.

    `machine` — уже известный ответ `is_machine_copy(path)`. План спрашивает его сам,
    соседняя проверка ниже спрашивает его же, и без этого параметра шапка читалась дважды
    на каждый файл.
    """
    if machine is None:
        machine = is_machine_copy(path)
    if not machine:
        return ""
    folder, name = os.path.split(path)
    key = _doc_key(name)
    try:
        names = sorted(os.listdir(folder or "."))
    except OSError:
        return ""
    for g in names:
        other = os.path.join(folder, g)
        if g == name or not g.endswith(".md") or _doc_key(g) != key:
            continue
        try:
            if os.path.getsize(other) < 200 or is_machine_copy(other):
                continue
        except OSError:
            continue
        return other.replace("\\", "/")
    return ""


def is_template(path: str, text: str = "") -> bool:
    """Источник — незаполненная форма, а не знание."""
    if TEMPLATE_NAME.search(os.path.basename(path)):
        return True
    if not text:
        try:
            # Без уже прочитанной шапки открываем только окно фильтра.
            text = open(path, encoding="utf-8", errors="ignore").read(TEMPLATE_HEAD_CHARS)
        except OSError:
            return False
    fm = text[:TEMPLATE_HEAD_CHARS]
    # Прежде шаблоном считалась и страница с «меткой заполнения» в тексте (`XXX`,
    # `<КНД>`, `yyyy-MM-dd`) короче 4000 знаков. На трёх проектах правило сработало 13 раз
    # и все 13 — мимо: формат имени файла `ON_<КНД>_<УИД>.xml`, версия `XXX`, «Порядок
    # формирования ИНН» с форматом `XXXXXX` (PRJ-C, PRJ-B 30.09.2026). Метка в тексте —
    # это спецификация формата, а не незаполненная форма; шаблон узнаётся по имени файла
    # или по явной пометке в шапке.
    return bool(re.search(r"(?im)^\s*template:\s*(true|yes|да)\s*$", fm))


def transcript_head(path: str) -> str:
    try:
        return open(path, encoding="utf-8", errors="ignore").read(1500)
    except OSError:
        return ""


def source_refs(source: str) -> list:
    """Источники карточки, рождённой из `source`: он сам и, у транскрипта вложения, страница-владелец.

    Карточка, собранная из транскрипта вложения, ссылается и на страницу: по странице работают связи
    карточек (`kb:links`), трассировка и доверие, а транскрипт лежит в `Raw/Extracted/` и страницей не
    является. Без страницы такая карточка была бы видна только по пути транскрипта."""
    refs = [source]
    if source.replace("\\", "/").startswith("Raw/Extracted/"):
        m = re.search(r'(?m)^page:\s*"?([^"\n]+?)"?\s*$', transcript_head(source).split("\n---\n", 1)[0])
        if m and os.path.isfile(m.group(1)):
            refs.append(m.group(1))
    return refs


def page_transcripts(page: str) -> list:
    """Транскрипты вложений страницы, что лежат на диске: `Raw/Extracted/<источник>/<путь страницы>/…`."""
    page = (page or "").replace("\\", "/")
    if not page.startswith("Sources/") or not page.endswith(".md"):
        return []
    kind, _, rest = page[len("Sources/"):-len(".md")].partition("/")
    folder = f"Raw/Extracted/{kind}/{rest}"
    out = []
    if rest and os.path.isdir(folder):
        for dirpath, _dirs, files in safe_walk(folder):
            for f in sorted(files):
                full = os.path.join(dirpath, f).replace("\\", "/")
                if f.endswith(".md") and re.search(r'(?m)^page:\s*"?' + re.escape(page) + r'"?\s*$',
                                                   transcript_head(full).split("\n---\n", 1)[0]):
                    out.append(full)
    return out


# Источник, у которого всё содержание — ссылка на внешний артефакт (схема .drawio,
# картинка, файл). Знание в нём есть: сущность названа и указано, где она описана.
ARTIFACT_LINK = re.compile(r"(?i)\.(drawio|vsdx?|png|jpe?g|pdf|xlsx?|docx?|pptx?)\b")


def only_artifact_link(text: str, path: str = "") -> str:
    """Ссылка на внешний артефакт, если больше в источнике ничего нет. → ссылка или пусто.

    Транскрипт — сам текст, а не ссылка на него (в его предупреждении названо имя оригинала, и оно
    походило бы на ссылку). Страница, вложения которой уже переведены в текст (`path` — её путь), тоже не
    указатель: знание лежит в их транскриптах, и «текста в источнике нет» про неё неверно."""
    if "converted_from:" in (text or "")[:1000]:
        return ""
    body = re.sub(r"(?s)^---.*?\n---\n", "", text or "")
    body = re.sub(r"(?m)^#.*$", "", body).strip()
    if len(" ".join(body.split())) > 400:
        return ""
    m = ARTIFACT_LINK.search(body)
    if m and path and page_transcripts(path):
        return ""
    return body if m else ""


def source_title(path: str, text: str = "") -> str:
    """Имя источника для карточки: заголовок в тексте, иначе имя файла без кода.

    Имя файла страницы, чьё название в шапке потеряно, — это её номер (глубокая ветка зеркала): такое имя
    названием не служит, и результат пуст — вызывающий не заводит карточку, а говорит об этом."""
    text = text or open(path, encoding="utf-8", errors="ignore").read()
    fm = re.search(r"(?im)^title:\s*\"?([^\"\n]+)", text[:800])
    head = re.search(r"(?m)^#\s+(.+)$", re.sub(r"(?s)^---.*?\n---\n", "", text))
    stem = os.path.basename(path)[:-3]
    if not (fm or head):
        pid = re.search(r"(?m)^page_id:\s*\"?(\d{4,})", text[:800])
        if PAGE_ID_NAME_RE.fullmatch(stem) or (pid and stem == pid.group(1)):
            return ""
    raw = (fm.group(1) if fm else (head.group(1) if head else stem)).strip()
    clean, _codes = split_doc_code(raw.replace("_", " "))
    return (clean or raw).strip()


def untranscribed() -> list:
    """[путь] документов, схем и вложений, у которых нет актуального транскрипта: план их не видит.

    План берёт только markdown, а docx, pdf, xlsx и схемы читаются из транскриптов, которые пишет
    `kb:ingest-office`. Файл без транскрипта (не переведён или изменился после перевода) молча
    выпадал из разбора — теперь он называется. Сам план ничего не конвертирует: конвертация идёт
    минутами и вызывает модель для сканов, ей место в отдельном шаге маршрута, а не внутри плана.
    Файл, из которого транскрипт не вышел (логотип, пустая схема), называется тоже: отличить его
    от непереведённого можно только переводом."""
    try:
        import office_ingest as OI
        return OI.inventory()["loose"]
    except Exception:  # noqa: BLE001 — страховка, а не замок: не вышло спросить — план идёт как шёл
        return []


def card_body_of(text: str) -> str:
    """Тело источника без frontmatter и без первого заголовка."""
    body = re.sub(r"(?s)^---.*?\n---\n", "", text or "")
    return re.sub(r"(?m)^#\s+.*$", "", body, count=1).strip()


def is_terminology(path: str) -> bool:
    """Источник с терминами — он идёт в разбор раньше всех, кто на них ссылается."""
    return bool(TERMS_SOURCE.search(path.replace("\\", "/")))


# Сбои разбора по содержанию: модель раз за разом не дала разбираемого ответа на один и
# тот же текст. Такой источник оставался в плане навсегда — «осталось» не убывало, и
# маршрут вставал застоем на каждом обороте. Учёт — отдельным файлом, а не в манифесте:
# манифест пишут потоки разбора, учёт сбоев — главный поток, и гонки у них нет.
FAILURES = os.path.join(KB_ROOT, "meta", "build_failures.json")
DEFER_AFTER = 2


def load_failures() -> dict:
    try:
        with open(FAILURES, encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def record_failure(path: str, note: str, critic: bool = False) -> int:
    """Учесть сбой. → сколько раз подряд не разобран ЭТОТ текст источника.

    `critic` — отказ критика: на второй встрече с тем же текстом разбор, прошедший
    арифметику, принимается (`agent_runner.critic_disputed_before`), а не откладывается.
    """
    path = path.replace("\\", "/")
    data = load_failures()
    digest = file_hash(path)
    rec = data.get(path) or {}
    count = int(rec.get("count", 0)) + 1 if rec.get("hash") == digest else 1
    data[path] = {"hash": digest, "count": count, "note": note[:300], "at": TODAY}
    if critic:
        data[path]["critic"] = True
    os.makedirs(os.path.dirname(FAILURES), exist_ok=True)
    with open(FAILURES, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=1, sort_keys=True)
    return count


def deferred(path: str, failures: dict, *, digest: str | None = None) -> dict:
    """Запись об откладывании, если она ещё про ЭТОТ текст. Файл изменился — пробуем снова."""
    rec = failures.get(path) or {}
    if int(rec.get("count", 0)) >= DEFER_AFTER and rec.get("hash") == (digest or file_hash(path)):
        return rec
    return {}


def state(manifest: dict, path: str, size: int, failures: dict | None = None,
          *, digest: str | None = None) -> tuple:
    """→ (состояние, число карточек): новый | изменён | обработан | отложен."""
    rec = (manifest.get("sources") or {}).get(path) or {}
    if rec:
        digest = digest or file_hash(path)
        if rec.get("hash") == digest:
            return "обработан", int(rec.get("cards", 0))
    if failures and deferred(path, failures, digest=digest):
        return "отложен", int(rec.get("cards", 0))
    if not rec:
        return "новый", 0
    return "изменён", int(rec.get("cards", 0))


def task_prompt(num: int, part: list, total: int = 0) -> str:
    """Готовое задание ассистенту — то, что человек копирует в чат.

    Задание строится вокруг раскадровки: тело карточки переносит скрипт, модель решает
    только границы тем и их имена. До 1.48.0 модель переписывала текст источника своими
    токенами — на живой базе это 5,6 МБ вывода и несколько суток работы там, где
    осмысленных решений на пару часов.
    """
    files = "\n".join(f"{i}. {p}" for i, (_g, p, _s, _st, _c) in enumerate(part, 1))
    first = part[0][1] if part else "<источник>"
    return f"""
─────────────────────────────────────────────────────────────────────
ЗАДАНИЕ АССИСТЕНТУ · ПАРТИЯ {num}{f" из {total}" if total else ""} — скопируйте блок целиком в чат
─────────────────────────────────────────────────────────────────────
/aurora-vault kb:build

Работай по скиллу aurora-vault, раздел build
(.aurora/skills/aurora-vault/references/build.md и frontmatter.md).

Разбери партию {num} — {len(part)} источников, по порядку:

{files}

ПОРЯДОК РАБОТЫ. Текст карточек ты не пишешь — его переносит скрипт. Для каждого
источника по очереди:

1. Раскадровка — какие в источнике секции:
     python3 .aurora/scripts/build_plan.py --slice {first}

2. По списку секций реши, где границы тем и как они называются. На каждую карточку:
     python3 .aurora/scripts/build_plan.py --card "Имя карточки" \\
         --source {first} --sections 1,2 --to Concepts --apply

   • --sections — номера из раскадровки, подряд идущие пишутся как 3-5
   • --to — раздел: Concepts, Processes, Glossary, Systems, Roles, Statuses,
     Reference, Requirements
   • оглавления, «Историю изменений» и служебные таблицы просто не упоминай
   • если структуры нет (раскадровка пуста) — разбирай чтением и создавай карточки
     руками по правилам build.md

3. Перечитай собранную карточку и доведи её до вида знания. Правило простое: **форма
   меняется, факты — нет.**

   Оставить дословно, не трогать:
     • юридические формулировки, цитаты из договора и нормативных актов;
     • определения терминов, названия систем, ролей, статусов;
     • коды и ключи (RY, ERD, ALG-…, SPR-…, ключи задач) и всё, что на них ссылается;
     • таблицы: маппинг полей, перечни значений, форматы данных.

   Сократить и переписать своими словами:
     • служебное обрамление источника — «см. рисунок ниже», «описано в разделе 3»,
       «в рамках данной страницы», ссылки на страницы Confluence;
     • повторы и пересказ соседних секций;
     • пустые заголовки, оставшиеся от нарезки.

   Если карточка после доводки стала пересказом файла целиком — тема выбрана неверно:
   разделите её на несколько.

4. Отметь источник разобранным:
     python3 .aurora/scripts/build_plan.py --done {first}

   Отметка проверяется по базе: без карточек она не поставится. Источник, из которого
   знания не выходит, отмечай явно: --done <файл> --empty "<почему пусто>"

Правила, которые нельзя нарушать:
- одна карточка — одна атомарная тема; пересказ файла целиком карточкой не является;
- ничего не выдумывай: в карточке только то, что есть в источнике;
- имя карточки — по смыслу темы, а не по номеру секции;
- связи и синонимы не расставляй руками: после партии это делают `kb:links --cards`
  и `kb:repair --aliases`;
- термин из глоссария — отдельная карточка в Glossary (--to Glossary), а не абзац
  внутри другой.

Закончив партию, покажи: сколько карточек создано, какие источники отмечены пустыми и
что осталось неясным (кандидаты в вопросы заказчику).

В отчёте называй следующие шаги так, как они называются в панели, — `kb:dedupe`,
`kb:repair --aliases`, `kb:verify --auto`, — а не путями к скриптам: человек работает
кнопками, и «запустите kb_dedupe.py» он выполнить не сможет (такого файла нет).
─────────────────────────────────────────────────────────────────────
После партии в проекте: `kb:links --cards` (связи), `kb:lint` (механика),
`kb:queue` (что верифицировать первым)."""


# ---------------------------------------------------------------- раскадровка

HEAD_RE = re.compile(r"^(#{1,4})\s+(\S.*?)\s*$")
BOLD_RE = re.compile(r"^\*\*([^*\n]{4,120}?)[:.]?\*\*\s*$")   # псевдозаголовок из docx
MIN_SECTION = 200          # короче — подпись под картинкой, а не тема


ATOMIC_MAX = 12_000     # символов: длиннее — не атом, и режется по абзацам
WHOLE_MIN = 60          # короче — подпись, а не документ
PART_CHARS = 4_000      # часть длинного текста без заголовков


# «Вопрос 5. …» — заголовок вопроса в документе вопросов и ответов. Внутри вопроса свои
# жирные подзаголовки («Проблема», «Вопросы», «Ответ») и жирные строки ответа, и порознь
# они короче порога: склейка приклеивала их назад, к соседу, — и заголовок следующего
# вопроса уезжал в хвост предыдущего. На живом проекте так «Вопрос 5» о навигационных
# пломбах оказался в карточке о возврате обеспечительного платежа, а ответ на него — ни в
# одной карточке.
QUESTION_HEAD_RE = re.compile(r"^(?:Вопрос|Question)\s*№?\s*\d+[.):]?\s", re.I)


def group_questions(out: list) -> list:
    """Секции документа вопросов и ответов → по одной на вопрос: всё до следующего «Вопрос N.»."""
    def clean(t: str) -> str:
        return re.sub(r"<[^>]+>", "", t or "").strip()
    if sum(1 for t, _b in out if QUESTION_HEAD_RE.match(clean(t))) < 2:
        return out
    grouped: list = []
    in_question = False
    for t, b in out:
        if QUESTION_HEAD_RE.match(clean(t)):
            grouped.append([t, b])
            in_question = True
        elif in_question:
            grouped[-1][1] = (grouped[-1][1] + f"\n\n**{t}**" + (f"\n\n{b}" if b else "")).strip()
        else:
            grouped.append([t, b])
    return [(t, b) for t, b in grouped]


def sections(text: str) -> list:
    """[(заголовок, тело)] — источник, разрезанный по его собственной структуре.

    Резать текст умеет скрипт: границы тем в документе уже расставлены заголовками, а
    после конвертации из docx — строками, выделенными жирным целиком. Модели остаётся то,
    чего механика не знает: как тему назвать и стоит ли объединить соседние секции.
    """
    head, rest = split_frontmatter(text)
    body = rest if head is not None else text
    lines = body.splitlines()
    levels = [len(m.group(1)) for m in (HEAD_RE.match(l) for l in lines) if m]
    use_bold = len(levels) < 3
    top = min(levels) if levels else 0

    out, title, buf = [], None, []
    for line in lines:
        m = HEAD_RE.match(line)
        b = BOLD_RE.match(line) if use_bold else None
        if (m and len(m.group(1)) <= top + 1) or b:
            # Текст ДО первого заголовка тоже секция. Прежде он молча пропадал: при
            # первом заголовке `title` ещё пуст, и всё накопленное отбрасывалось. У
            # страниц, начинающихся с таблицы или врезки, так терялось начало.
            if title:
                out.append((title, "\n".join(buf).strip()))
            elif "\n".join(buf).strip():
                out.append(("Начало документа", "\n".join(buf).strip()))
            title, buf = (m.group(2) if m else b.group(1)), []
        else:
            buf.append(line)
    if title:
        out.append((title, "\n".join(buf).strip()))
    out = group_questions(out)
    # Короткая секция ПРИСОЕДИНЯЕТСЯ к соседней, а не выбрасывается. Порог заводился,
    # чтобы не плодить карточки из огрызков, — но он молча терял содержимое: на живом
    # источнике «Расписание запуска алгоритмов» таблица с алгоритмом, периодичностью и
    # временем запуска весила 159 знаков при пороге 200, вылетела целиком, и модели
    # досталась одна оставшаяся секция — ссылка на .drawio. Она честно ответила «только
    # ссылка, знания нет», источник ушёл из плана вместе с расписанием.
    #
    # Присоединяем назад, а первые короткие — вперёд: у секции всегда есть сосед, и
    # знание остаётся в источнике, откуда его перенесёт скрипт.
    picked: list = []
    for t, b in out:
        if len(b) >= MIN_SECTION or not picked:
            picked.append([t, b])
        else:
            picked[-1][1] = (picked[-1][1] + "\n\n" + (f"**{t}**\n\n" if t else "")
                             + b).strip()
    while len(picked) > 1 and len(picked[0][1]) < MIN_SECTION:
        picked[1][1] = (picked[0][1] + "\n\n**" + picked[1][0] + "**\n\n"
                        + picked[1][1]).strip()
        picked.pop(0)
    picked = [(t, b) for t, b in picked if b.strip()]
    if picked and sum(len(b) for _t, b in picked) >= MIN_SECTION:
        return picked

    # Заголовков внутри нет — и это не «документ без структуры», а документ про одно.
    # Справочник кодов, определение термина, описание одного дефекта: тема уже одна,
    # резать нечего. Такой документ и есть одна секция, а карточка из него — одна.
    #
    # Пока правила не было, агент откладывал такие страницы человеку («карточку пишут
    # чтением»), и на проекте, где голова плана — полторы сотни справочников, ночной
    # прогон не давал ни одной карточки. Тело по-прежнему переносит скрипт: модель его
    # не пишет, она только называет тему.
    #
    # Порог нужен: очень длинный текст без единого заголовка — это либо неудачная
    # конвертация, либо документ, который правда надо читать глазами. Его отдаём человеку.
    whole = body.strip()
    # Имя темы — первая содержательная строка, а не «---» от frontmatter
    first = next((l.strip().lstrip("# ").strip() for l in lines
                  if l.strip() and set(l.strip()) - set("-=*_")), "")
    # Короткий документ про одно — тоже секция: письмо на 339 знаков с правилом «имя
    # события берётся из столбца “Тип события”» уходило человеку («ОТЛОЖЕНО ЧЕЛОВЕКУ»,
    # PRJ-C). Порог — чтобы строка-подпись не стала карточкой.
    if WHOLE_MIN <= len(whole) <= ATOMIC_MAX:
        return [(first[:120] or "весь документ", whole)]
    # Длинный текст без единого заголовка — не «нечитанный документ для человека», а текст,
    # который режется по абзацам, как расшифровка встречи. Концепция PRJ-C на 42 КБ так
    # и не была разобрана: «без секций — человеку».
    if len(whole) > ATOMIC_MAX:
        parts, cur = [], []
        for par in re.split(r"\n\s*\n", whole):
            if cur and len("\n\n".join(cur + [par])) > PART_CHARS:
                parts.append("\n\n".join(cur))
                cur = []
            cur.append(par)
        if cur:
            parts.append("\n\n".join(cur))
        out_parts = []
        for i, part in enumerate(parts, 1):
            lead = next((l.strip().lstrip("#*> ").strip() for l in part.splitlines()
                         if l.strip() and set(l.strip()) - set("-=*_|")), "")
            out_parts.append((f"Часть {i}: {lead[:80]}", part))
        return out_parts
    return []


def derived_card(path: str) -> bool:
    """Карточка, извлечённая движком из другого источника — в плане ей не место.

    Справочники раздела `Reference` ведут руками, и они законный источник. Карточка,
    нарезанная из справочника, ложится рядом с ним — и попадала в план новым источником:
    разобрал источник, получил источник, план растёт от собственной работы.

    Отличаем по происхождению. Читаем его общим `card_sources`: проверка на голое поле
    `source:` перестала работать в тот день, когда происхождение стало списком, и разбор
    немедленно принялся скармливать себе свои же карточки — поймано на живой пересборке.
    
    Второй признак — `built: machine`. Происхождение бывает пустым: карточка написана
    движком, а список источников у неё не заполнен (потерян при переносе, стёрт ремонтом).
    Тогда её снова принимало за рукописный справочник — и на живой базе карточка
    «Варианты расписания запуска алгоритмов» встала в план источником, критик каждый
    оборот отклонял её имя («это имя файла, а не название карточки»), отметка не
    ставилась, и цикл не мог дойти до нуля НИКОГДА. Метка машины снимает вопрос: то, что
    написал движок, не может быть для него источником.
    """
    head = head_text(path)
    if re.search(r"(?im)^built:\s*machine\s*$", head):
        return True
    return bool(card_sources(head))


def slice_report(path: str, chars: int = 110) -> int:
    """Раскадровка источника: что в нём есть и какими кусками это можно взять.

    `chars` — сколько текста показывать на секцию. Человеку хватает строки-превью:
    он смотрит в сам источник. Агент источника не открывает и судит по этому тексту,
    поэтому ему нужен куда более длинный кусок — иначе он объявит пустым источник,
    у которого просто не увидел содержимого.
    """
    if not os.path.isfile(path):
        print(f"build_plan: нет файла {path}", file=sys.stderr)
        return 1
    if link_escapes(path):
        print(f"build_plan: {path} — ссылка за пределы проекта или к секретам, не читаю",
              file=sys.stderr)
        return 1
    text = open(path, encoding="utf-8", errors="ignore").read()
    secs = sections(text)
    print(f"# Раскадровка — {path}\n")
    print(f"Символов: {len(text)} · секций: {len(secs)}\n")
    if not secs:
        print("Структуры не видно: ни заголовков, ни выделенных строк. Такой источник "
              "разбирается чтением — раскадровка не поможет.")
        return 0
    # Превью — без абзацев шаблона пространства (`aurora_common.template_blocks`): по нему
    # модель решает, о чём секция и в какую карточку она ляжет. У алгоритмов PRJ-C первые
    # 900 знаков секции целиком были инструкцией авторам, и знание сорока страниц ушло в
    # одну карточку. Нумерация и переносимый текст не меняются: секции те же.
    from aurora_common import TEMPLATE_ONLY, hide_template, template_blocks
    blocks = template_blocks(".")
    for i, (title, body) in enumerate(secs, 1):
        shown = hide_template(body, path, blocks=blocks)
        flat = " ".join(shown.split())
        # Осталась одна разметка — черта, заголовок, строка жирным целиком: знания нет.
        bare = re.sub(r"(?m)^\s*(-{3,}|\*\*[^*\n]+\*\*|#.*|>\s*\*\*[^*\n]+\*\*)\s*$",
                      "", shown).strip()
        preview = flat[:chars] if (flat and bare) else TEMPLATE_ONLY
        print(f"{i:3}. {title[:80]}\n     {len(shown)} симв. · {preview}"
              + ("…" if len(flat) > chars else ""))
    print(f"""
─────────────────────────────────────────────────────────────────────
ЗАДАНИЕ АССИСТЕНТУ · РАСКАДРОВКА — скопируйте блок целиком в чат
─────────────────────────────────────────────────────────────────────
/aurora-vault kb:build

Выше — секции источника {path}. Тело карточек переносит скрипт, тебе не нужно
переписывать текст. Реши только две вещи: где границы темы и как она называется.

На каждую карточку дай одну команду:
  python3 .aurora/scripts/build_plan.py --card "Имя карточки" \\
      --source {path} --sections 1,2 --to Concepts --apply

  • --sections    номера из списка выше; подряд идущие можно писать как 3-5
  • --to          раздел базы: Concepts, Processes, Glossary, Systems, Roles,
                  Statuses, Reference, Requirements
  • секции, которые знанием не являются (оглавления, история изменений,
    служебные таблицы), просто не упоминай

Закончив, отметь источник: build_plan.py --done {path}""")
    return 0


QUOTES_MARK = "## Источник (перенесено дословно)"
FOOTER_MARK = "## История изменений"


def find_card(name: str, root: str = "", exact: bool = False) -> str:
    """Путь карточки по имени или синониму. Пусто — такой карточки нет.

    Сравниваем и «свёрнуто» — без учёта регистра и разделителей, — и прощаем опечатку в
    один символ. Модель переписывает имя из списка кандидатов или из текста источника и
    ошибается в букве: на живой пересборке она поставила латинскую букву в русском слове,
    и источник был потерян целиком при том, что нужная карточка лежала рядом. Одна буква
    в длинном имени — это опечатка, а не другое понятие.
    """
    code, _labels = split_er_label(name)
    if ER_PATH_RE.fullmatch(code):
        # Код ER сравнивается ТОЧНО. Поправка на опечатку, которая ниже прощает букву в
        # длинном имени, здесь слила бы разные сущности: в одной модели данных рядом
        # живут ER.AS.CCS и ER.AS.CCr — разные справочники. Полный путь и есть имя (Т-73).
        return find_er_card(code, root)
    base = os.path.join(root, KB_ROOT) if root else KB_ROOT
    # Одно понятие живёт под двумя написаниями: «SPR-001-Statusy-tarifa» из источника и
    # «SPR-001 Статусы тарифа» в тексте соседних карточек. Пара записана в словаре имён,
    # и искать надо по обоим — иначе разбор не найдёт существующую карточку и заведёт
    # рядом вторую о том же. Словарь читается общей функцией: своего разбора у каждого
    # места быть не должно.
    want = set()
    for n in translit_names(name, root):
        want |= {n, card_filename(n)}
    folded = {fold_hard(x) for x in want}
    fallback = ""
    for path in walk_md(base, skip_service=True, skip_archive=True):
        stem = os.path.basename(path)[:-3]
        if stem in want:
            return path
        # `exact` — без поправки на опечатку: заводя НОВУЮ карточку, дописывать в соседа
        # с похожим именем нельзя — это другое понятие, пока не доказано обратное.
        if not fallback and (fold_hard(stem) in folded
                             or (not exact and any(one_typo(fold_hard(stem), f)
                                                   for f in folded))):
            fallback = path
        if not fallback:
            text = head_text(path)
            if any(fold_hard(a) in folded for a in card_aliases(text)):
                fallback = path
    return fallback


def term_key(name: str) -> str:
    """Ключ термина: регистр, ё/е, разделители и окончания слов не различают.

    «Заявители» и «Заявитель», «Итоговые расчёты» и «Итоговый-расчёт» — одно понятие в
    разных формах слова. Окончания отрезает то же правило, что у поиска по базе
    (`ctx_pack.norm`), но короткие слова остаются: «Статус НП» и «Статус НО» — разное.
    Беглую гласную («узел» — «узлы») ключ не ловит: для этого нужна морфология.
    Замер 23.09.2026 по 3 400 карточкам четырёх проектов: семь групп, все — одно понятие.
    """
    sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
    from ctx_pack import norm
    words = re.findall(r"\w+", (name or "").lower().replace("ё", "е").replace("_", " "), re.U)
    return " ".join(norm(w) for w in words)


def find_by_term_key(name: str, root: str = "") -> str:
    """Карточка того же термина в другой форме слова (по имени или синониму). Пусто — нет."""
    want = term_key(name)
    if not want:
        return ""
    base = os.path.join(root, KB_ROOT) if root else KB_ROOT
    for path in walk_md(base, skip_service=True, skip_archive=True):
        if term_key(os.path.basename(path)[:-3]) == want:
            return path
        if any(term_key(a) == want for a in card_aliases(head_text(path))):
            return path
    return ""


def one_typo(a: str, b: str, floor: int = 8) -> bool:
    """Имена различаются ровно одним символом. Короткие не сравниваем — там это разное.

    Порог по длине обязателен: «КПП» и «КПО» — разные понятия, а длинное имя, где
    отличается одна буква, — одно понятие с опечаткой.
    """
    if len(a) != len(b) or len(a) < floor:
        return False
    return sum(1 for x, y in zip(a, b) if x != y) == 1


def legacy_own(head: str, srcs: list, source: str, root: str = "") -> bool:
    """Машинная карточка старого формата из одного-единственного этого же источника.

    До раздела «Источник (перенесено дословно)» машина клала текст страницы прямо в тело.
    Её можно обновить заменой тела — но только если источник один и он этот же (путь или
    номер страницы): карточку человека и карточку нескольких источников заменять нельзя.
    """
    if not re.search(r"^built:\s*machine\s*$", head, re.M) or len(srcs) != 1:
        return False
    return srcs[0] == source or bool(own_block({srcs[0]: ""}, source, srcs, root))


def append_card(path: str, old_text: str, body: str, source: str, apply: bool,
                root: str = "") -> int:
    """Дописать знание нового источника в существующую карточку. → код возврата.

    Это и есть накопление, ради которого карточка называется сущностью, а не пересказом
    документа. Про один объект говорят пять артефактов — все пять ложатся сюда, каждый
    своим блоком под общим разделом «Источник (перенесено дословно)». Блок подписан
    источником: разнести обратно можно механически, и видно, откуда что.

    Что происходит с шапкой: `sources` пополняется, `source_synced` обновляется,
    `distilled` и `distill_empty` снимаются. Последнее обязательно — тезис написан
    или отвергнут по прежнему тексту, а
    знания стало больше; `agent:distill` перепишет его по всему накопленному, назвав
    расхождения между источниками, если они есть.

    Повторное дополнение тем же источником **заменяет свой блок**, а не добавляет второй:
    источник правят и разбирают снова, и удвоение здесь означало бы, что карточка растёт
    от собственных прогонов. «Тот же источник» — это та же страница, а не тот же путь
    (`own_block`): страница, переехавшая в Confluence в другую папку, раньше ложилась в
    карточку вторым дословным блоком (PRJ-B 24.09.2026 — 27 карточек).

    Текст блока не изменился — карточку не трогаем: тезис написан по этому же тексту, и
    снимать с него отметку значило бы гонять модель по неизменному знанию.
    """
    if is_closed_card(_head_fields(old_text), old_text):
        name = os.path.basename(path)
        if is_record_mirror(_head_fields(old_text), old_text):
            # Зеркало записи пересоздаётся из мастера в Raw/ (`kb:record --mirror`): дописанное в него пропало бы.
            print(f"build_plan: {name} — зеркало записи из Raw/, дописывать в него нельзя: знание о теме "
                  "заведите в карточке знаний, а запись правьте в её мастер-файле", file=sys.stderr)
        else:
            print(f"build_plan: {name} — карточка закрыта: добавлять в неё нечего (единица цитируемого документа, решение "
                  "или вопрос). Знание о теме заведите в карточке знаний", file=sys.stderr)
        return 1
    head, _sep, rest = (old_text.partition("\n---\n") if old_text.startswith("---")
                        else ("", "", old_text))
    mark = f"### {source}"
    block = f"{mark}\n\n{body.strip()}\n"
    srcs = card_sources(old_text)
    was, same = "", False

    if QUOTES_MARK not in rest and legacy_own(head, srcs, source, root):
        # Машинная карточка старого формата (до раздела дословного текста, PRJ-A 21.08):
        # её тело — прежний текст этого же источника. Дописать под ним свежий значило бы
        # задвоить страницу в карточке — так и вышло 28.09.2026 на повторном разборе.
        # Тело заменяется свежим текстом в нынешнем устройстве; заголовок и хвост
        # (исправления человека, история) остаются.
        before, tail = split_tail(rest)
        m = re.match(r"\s*(# [^\n]*)\n", before)
        old_body = before[m.end():] if m else before
        if same_text(old_body, body):
            print(f"без изменений: {path} · источник {source} — текст тот же")
            return 0
        new_rest = ("\n\n" + m.group(1) + "\n\n" if m else "\n") + QUOTES_MARK + "\n\n" + block \
            + ("\n" + tail.strip() + "\n" if tail.strip() else "")
        was = source                      # свой текст заменён, а не дописан рядом
    elif QUOTES_MARK not in rest:
        # У карточки нет раздела с дословным текстом (её писал человек). Заводим раздел,
        # не трогая написанного: его текст остаётся первым, наш ложится под него.
        before, tail = split_tail(rest)
        before = before.rstrip()
        new_rest = (before + "\n\n" + QUOTES_MARK + "\n\n" + block
                    + ("\n" + tail.strip() + "\n" if tail.strip() else ""))
    else:
        before, _m, after = rest.partition(QUOTES_MARK)
        after, tail = split_tail(after)
        blocks = split_source_blocks(after)
        was = own_block(blocks, source, srcs, root)
        same = bool(was) and same_text(blocks[was], body)
        if same and was in (source, FIRST_PARSE) and source in srcs:
            print(f"без изменений: {path} · источник {source} — текст блока тот же")
            return 0
        # Свой блок меняется на месте и под именем источника: переехавшая страница
        # занимает место прежней, а не встаёт второй рядом с ней.
        blocks = {(source if k == was else k): (body.strip() if k == was else b)
                  for k, b in blocks.items()}
        blocks.setdefault(source, body.strip())
        quoted = "\n\n".join(f"### {s}\n\n{b}" for s, b in blocks.items())
        new_rest = (before.rstrip() + "\n\n" + QUOTES_MARK + "\n\n" + quoted + "\n"
                    + ("\n" + tail.strip() + "\n" if tail.strip() else ""))

    if was and was != source and was in srcs:
        srcs = [source if s == was else s for s in srcs]
    if source not in srcs:
        srcs = srcs + [r for r in source_refs(source) if r not in srcs]
    new_head = with_sources(head, srcs)
    for key, val in (("source_synced", TODAY), ("updated", TODAY)):
        new_head = (re.sub(rf"^{key}:.*$", f"{key}: {val}", new_head, flags=re.M)
                    if re.search(rf"^{key}:", new_head, re.M)
                    else new_head.rstrip("\n") + f"\n{key}: {val}")
    if not same:
        # Текст переехавшей страницы тот же — тезис по нему верен, переписывать нечего:
        # поменялся только путь. Иначе тезис устарел вместе с текстом.
        new_head = drop_thesis_mark(new_head)
        # Вместе с тезисом снимается и вердикт «знания нет»: он вынесен по
        # ПРЕЖНЕМУ тексту, а текста стало больше. Оставить его значило бы
        # закрыть карточке дорогу к тезису навсегда.
        new_head = re.sub(r"^distill_empty:.*$\n?", "", new_head, flags=re.M)

    replaced = was == source and QUOTES_MARK not in rest
    print(f"{('✅ обновлён источник' if replaced else '✅ дописано') if apply else '(dry-run) обновить'}: "
          f"{path} · источник {source} · {len(body)} симв. · источников теперь {len(srcs)}"
          + (f" · блок той же страницы заменён: {was}" if was and was != source else ""))
    if not apply:
        print("Повторите с --apply, чтобы записать.")
        return 0
    # `head` уже содержит открывающее `---`: так его отдаёт partition. Дописать своё
    # значило бы получить `------` в первой строке — шапку после этого не читает никто.
    written = with_meeting_mark((new_head + "\n---\n\n" if head else "") + new_rest.lstrip("\n"))
    return 0 if put_card(path, written, "body", old_text) else 1


FIRST_PARSE = "(первый разбор)"
# `### <путь к файлу>` или `### (первый разбор)` — и ничего больше
BLOCK_MARK_RE = re.compile(r"^### (\(первый разбор\)|[^\n]*/[^\n]*\.\w{1,5})[ \t]*$", re.M)


def page_id_of(path: str, root: str = "") -> str:
    """Номер страницы Confluence из шапки файла зеркала. Пусто — файла нет или номера нет."""
    full = path if (not root or os.path.isabs(path)) else os.path.join(root, path)
    try:
        head = head_text(full)
    except (OSError, UnicodeError):
        return ""
    m = re.search(r"^page_id:\s*\"?(\d{4,})", head, re.M)
    return m.group(1) if m else ""


# Страница без заголовка зеркало называет `page_<номер>` (`confluence_export.safe_name`).
PAGE_ID_NAME_RE = re.compile(r"(?i)page[ _\-]?\d{4,}")


def _head_of(path: str, root: str = "") -> str:
    """Шапка файла (до закрывающей черты); пусто — файла нет или он не читается."""
    full = path if (not root or os.path.isabs(path)) else os.path.join(root, path)
    try:
        return head_text(full).split("\n---\n", 1)[0]
    except (OSError, UnicodeError):
        return ""


def owner_page(source: str, root: str = "") -> str:
    """Страница Confluence, чьё знание несёт источник: он сам (в шапке `page_id`) или страница-владелец
    транскрипта вложения (`page:`). Пусто — источник не страница и не её вложение, либо страницы нет на диске."""
    if page_id_of(source, root):
        return source
    if source.replace("\\", "/").startswith("Raw/Extracted/"):
        m = re.search(r'(?m)^page:\s*"?([^"\n]+?)"?\s*$', _head_of(source, root))
        page = m.group(1) if m else ""
        if page and os.path.isfile(page if (not root or os.path.isabs(page)) else os.path.join(root, page)):
            return page
    return ""


def page_title_of(page: str, root: str = "") -> str:
    """Название страницы — `title:` из шапки её файла в зеркале. Пусто — файла нет или названия в шапке нет.

    Имя файла названием не служит: у страницы глубокой ветки оно — номер страницы (путь не помещался в
    предел длины, `confluence_export.fit_part`), а заголовок остаётся только в шапке."""
    m = re.search(r'(?m)^title:[ \t]*"?([^"\r\n]*?)"?[ \t\r]*$', _head_of(page, root))      # \r — зеркало, записанное на Windows
    return m.group(1).strip() if m else ""


def numbered_page(page: str, root: str = "") -> bool:
    """Имя файла страницы (у страницы с детьми — её папки) — её номер в Confluence, а не заголовок."""
    pid = page_id_of(page, root)
    if not pid:
        return False
    parts = page.replace("\\", "/").split("/")
    stem = os.path.splitext(parts[-1])[0]
    if stem == "index" and len(parts) > 1:
        stem = parts[-2]
    return stem == pid or stem.casefold() == f"page_{pid}"


def numbered_title(page: str, root: str = "") -> str:
    """Название страницы, у которой в имени файла вместо него номер; у прочих и без названия — пусто."""
    title = page_title_of(page, root) if numbered_page(page, root) else ""
    return title if re.search(r"\w", title) else ""


def page_note(source: str, root: str = "") -> str:
    """Строка для запроса модели: как называется страница источника. Пусто — добавлять нечего.

    Расшифровка схемы или вложения не повторяет название страницы: в пути оно — имя папки, а у страницы
    глубокой ветки дерева — номер. Модель видела `Raw/Extracted/…/123456/Схема.drawio.md` и название
    сущности брала из того, что видела. Страница с нормальным именем файла в подсказке не нуждается."""
    page = owner_page(source, root)
    title = page_title_of(page, root) if page else ""
    if not title:
        return ""
    if page != source:
        return (f"\nНазвание страницы Confluence, к которой относится вложение: «{title}»."
                + (" Имя папки страницы в пути — её номер, а не название." if numbered_page(page, root) else ""))
    if numbered_page(page, root):
        return f"\nНазвание страницы в Confluence: «{title}». Имя файла в пути — номер страницы, а не название."
    return ""


def named_by_page_id(title: str, source: str, root: str = "") -> bool:
    """Карточка названа номером страницы Confluence — `123456` или `page_123456`, — а не предметом."""
    title = (title or "").strip()
    if not title:
        return False
    if PAGE_ID_NAME_RE.fullmatch(title):
        return True
    page = owner_page(source, root)
    return bool(page) and title == page_id_of(page, root)


def drop_thesis_mark(head: str) -> str:
    """Снять отметку тезиса (`distilled`), запомнив её в `distilled_was`.

    Тезис написан по прежнему тексту — `agent:distill` перечитает карточку. Если модель,
    прочтя новый текст, скажет «по сути без изменений», прежний тезис остаётся, а с ним и
    его отметка: вынос и связывание по этому тезису уже прошли (`extracted`, `relinked`
    равны ей), и повторять их незачем (1.138.0). Первая запомненная отметка не
    затирается: карточку могут дописать дважды до того, как тезис перечитают.
    """
    m = re.search(r"^distilled:[ \t]*(\S[^\n]*?)[ \t]*$", head, re.M)
    if m and not re.search(r"^distilled_was:", head, re.M):
        head = head.rstrip("\n") + f"\ndistilled_was: {m.group(1)}"
    return re.sub(r"^distilled:.*$\n?", "", head, flags=re.M)


def same_text(a: str, b: str) -> bool:
    """Один и тот же дословный текст — с точностью до пробелов по краям строк."""
    def norm(t: str) -> str:
        return "\n".join(line.strip() for line in (t or "").strip().splitlines())
    return norm(a) == norm(b)


def own_block(blocks: dict, source: str, srcs: list, root: str = "") -> str:
    """Какой блок раздела дословного текста — этого же источника. → ключ или пусто.

    Путь источника — не его имя. Страница Confluence — это её номер: переименовали
    родительскую папку, и та же страница пришла по новому пути. Для карточки это тот же
    источник, и его блок заменяется, а не встаёт вторым рядом. Безымянный блок первого
    разбора — текст первого источника карточки: подписывать блоки начали позже, и
    карточка, родившаяся из страницы, держит её прежний текст без подписи.
    """
    if source in blocks:
        return source
    pid = page_id_of(source, root)
    if pid:
        for k in blocks:
            if k != FIRST_PARSE and page_id_of(k, root) == pid:
                return k
    if FIRST_PARSE in blocks and srcs:
        first = srcs[0]
        if first == source or (pid and page_id_of(first, root) == pid):
            return FIRST_PARSE
    return ""


def with_sources(head: str, srcs: list) -> str:
    """Шапка карточки с этим списком источников вместо прежнего."""
    block_txt = sources_block(srcs).rstrip("\n")
    if re.search(r"^sources:", head, re.M):
        return re.sub(r"^sources:[ \t]*(?:\[.*\])?[ \t]*" + HEAD_BLOCK_TAIL + "$",
                      lambda _m: block_txt, head, count=1, flags=re.M)
    if re.search(r"^source:", head, re.M):
        return re.sub(r"^source:.*$", lambda _m: block_txt, head, count=1, flags=re.M)
    return head.rstrip("\n") + "\n" + block_txt


def split_source_blocks(quoted: str) -> dict:
    """Раздел дословного текста → {источник: текст}, в порядке появления.

    Карточка, собранная до накопления, блоков не имеет — весь её текст безымянный. Такой
    достаётся ключ `(первый разбор)`: терять его нельзя, а приписать конкретному источнику
    уже не получится — тогда его никто не подписывал.

    Подпись блока — путь к файлу источника (`BLOCK_MARK_RE`). Заголовок третьего уровня
    внутри перенесённого текста подписью не является: раньше «### Основной сценарий»
    страницы делил её текст на два блока, и замена блока свежим текстом оставляла
    прежний хвост страницы в карточке.
    """
    out: dict = {}
    marks = list(BLOCK_MARK_RE.finditer(quoted))
    if not marks:
        body = quoted.strip()
        if body:
            out[FIRST_PARSE] = body
        return out
    head = quoted[:marks[0].start()].strip()
    if head:
        out[FIRST_PARSE] = head
    for i, m in enumerate(marks):
        end = marks[i + 1].start() if i + 1 < len(marks) else len(quoted)
        out[m.group(1).strip()] = quoted[m.end():end].strip()
    return out


def line_overlap(a: str, b: str) -> float:
    """Какая доля непустых строк `a` дословно есть в `b`. Ноль — пустое `a`."""
    la = [x.strip() for x in (a or "").splitlines() if x.strip()]
    lb = {x.strip() for x in (b or "").splitlines() if x.strip()}
    return sum(1 for x in la if x in lb) / len(la) if la else 0.0


# Безымянный блок первого разбора — прежний текст той же страницы, если он — версия
# подписанного блока (совпадает хотя бы эта доля его строк) и то, чего в подписанном нет,
# нет и в нынешней странице (живо не больше второй доли). Иначе он держит нынешний текст
# страницы, которого нет в свежем блоке, — это другая её часть, и она остаётся. Замер
# 24.09.2026: PRJ-B — 65 карточек с обоими блоками, 54 прежних версии и 11 частей;
# PRJ-C — 38, по 19. Совпадение ниже доли — остатки заготовки, а не страница.
STALE_FIRST_SAME = 0.3
STALE_FIRST_ALIVE = 0.2


def stale_first(first: str, fresh: str, page: str) -> bool:
    """Блок первого разбора — прежний текст страницы, у которой есть свежий блок?"""
    if line_overlap(first, fresh) < STALE_FIRST_SAME:
        return False
    fresh_lines = {x.strip() for x in fresh.splitlines() if x.strip()}
    page_lines = {x.strip() for x in (page or "").splitlines() if x.strip()}
    extra = [x.strip() for x in first.splitlines() if x.strip() and x.strip() not in fresh_lines]
    if not extra:
        return True
    if not page_lines:
        return False          # страницы не прочесть — сверить «прежнее» не с чем
    return sum(1 for x in extra if x in page_lines) / len(extra) <= STALE_FIRST_ALIVE


def retarget_card(text: str, moves: dict, root: str = "") -> tuple:
    """Перевести карточку на новые пути переехавших страниц. → (текст, что сделано).

    `moves` — {прежний путь: нынешний}. Путь в `sources` и подпись блока меняются на
    нынешний. Если у карточки под двумя подписями лежит одна и та же страница, остаётся
    один блок — свежий: страница под нынешним путём разобрана последней. Тезис снимается
    (`distilled`), только когда убранный текст отличался от оставленного: иначе знание
    карточки не изменилось.

    Безымянный блок первого разбора, у которого есть подписанный двойник той же страницы
    и который держит только её прежний текст (`stale_first`), — след повторного разбора:
    карточку разобрали снова и дописали, вместо того чтобы заменить. Он тоже уходит.
    """
    info = {"renamed": 0, "dropped": [], "redistill": False}
    head, sep, rest = (text.partition("\n---\n") if text.startswith("---")
                       else ("", "", text))
    srcs = card_sources(text)
    new_srcs = list(dict.fromkeys(moves.get(x, x) for x in srcs))

    def ident(key: str):
        cur = moves.get(key, key)
        pid = page_id_of(cur, root) or page_id_of(key, root)
        return ("page", pid) if pid else ("path", cur)

    new_rest = rest
    if QUOTES_MARK in rest:
        before, _m, after = rest.partition(QUOTES_MARK)
        quoted, tail = split_tail(after)
        blocks = split_source_blocks(quoted)
        # Кто из экземпляров одной страницы остаётся: подписанный нынешним путём, а из
        # равных — поздний (дописан последним, значит, свежее).
        order, keep = [], {}
        for i, (k, b) in enumerate(blocks.items()):
            if k == FIRST_PARSE:
                order.append(("first", None))
                continue
            idt = ident(k)
            rank = (k not in moves, i)
            if idt not in keep:
                order.append(("block", idt))
                keep[idt] = (rank, k, b, [])
            else:
                old = keep[idt]
                win, lose = ((rank, k, b), old[:3]) if rank > old[0] else (old[:3], (rank, k, b))
                keep[idt] = (*win, old[3] + [lose])
        out: dict = {}
        for kind, idt in order:
            if kind == "first":
                out[FIRST_PARSE] = blocks[FIRST_PARSE]
                continue
            _rank, k, b, losers = keep[idt]
            cur = moves.get(k, k)
            if cur != k:
                info["renamed"] += 1
            out[cur] = b
            for _r, lk, lb in losers:
                info["dropped"].append(lk)
                if not same_text(lb, b):
                    info["redistill"] = True
        twin = keep.get(ident(new_srcs[0])) if FIRST_PARSE in out and new_srcs else None
        if twin:
            cur = moves.get(twin[1], twin[1])
            full = cur if (not root or os.path.isabs(cur)) else os.path.join(root, cur)
            try:
                page = open(full, encoding="utf-8", errors="ignore").read()
            except OSError:
                page = ""
            if stale_first(out[FIRST_PARSE], twin[2], page):
                info["dropped"].append(FIRST_PARSE)
                if not same_text(out[FIRST_PARSE], twin[2]):
                    info["redistill"] = True
                del out[FIRST_PARSE]
        if info["renamed"] or info["dropped"]:
            quoted_new = "\n\n".join(f"### {k}\n\n{b}" for k, b in out.items())
            tail_txt = tail
            if info["dropped"]:
                what = ", ".join("первого разбора" if d == FIRST_PARSE else f"`{d}`"
                                 for d in info["dropped"])
                line = (f"- {TODAY}: убран второй экземпляр дословного текста той же "
                        f"страницы ({what}) — страница переехала или была разобрана "
                        "повторно")
                tail_txt = (tail_txt.rstrip() + "\n" + line) if FOOTER_MARK in tail_txt \
                    else ((tail_txt.rstrip() + "\n\n") if tail_txt.strip() else "") \
                    + FOOTER_MARK + "\n\n" + line
            new_rest = (before.rstrip() + "\n\n" + QUOTES_MARK + "\n\n" + quoted_new + "\n"
                        + ("\n" + tail_txt.strip() + "\n" if tail_txt.strip() else ""))

    new_head = head
    if new_srcs != srcs:
        new_head = with_sources(head, new_srcs)
    if info["redistill"]:
        new_head = drop_thesis_mark(new_head)
        new_head = re.sub(r"^distill_empty:.*$\n?", "", new_head, flags=re.M)
    if new_head == head and new_rest == rest:
        return text, info
    info["sources"] = new_srcs != srcs
    return (new_head + sep + new_rest) if head else new_rest, info


def refresh_card(path: str, old_text: str, body: str, source: str, apply: bool,
                 root: str = "") -> int:
    """Заменить в готовой карточке перенесённый текст на свежий. → код возврата.

    Меняется ровно одно: раздел «Источник (перенесено дословно)». Тезис, история и связи
    остаются — их писали не по этому тексту, а поверх него, и терять их при обновлении
    источника значит наказывать за то, что страницу поправили.

    Раздел заменяется целиком, только когда он весь — текст этого источника. У карточки,
    накопившей несколько источников, меняется лишь свой блок (`append_card`): прежде
    обновление одной страницы стирало дословный текст всех остальных, а `sources`
    продолжал их называть.
    """
    head, _sep, rest = old_text.partition("\n---\n") if old_text.startswith("---") else ("", "", old_text)
    if QUOTES_MARK not in rest:
        if legacy_own(head, card_sources(old_text), source, root):
            # машинная карточка старого формата: тело — прежний текст этого источника
            return append_card(path, old_text, body, source, apply, root)
        print(f"(уже собрана из этого же источника, раздела с текстом нет) {path}")
        return 0
    before, _m, after = rest.partition(QUOTES_MARK)
    quoted, tail = split_tail(after)
    blocks = split_source_blocks(quoted)
    if len(card_sources(old_text)) > 1 or set(blocks) - {FIRST_PARSE}:
        return append_card(path, old_text, body, source, apply, root)
    if same_text(blocks.get(FIRST_PARSE, ""), body):
        print(f"без изменений: {path} · источник {source} — текст тот же")
        return 0
    fresh = QUOTES_MARK + "\n\n" + body.strip() + "\n"
    new_rest = before.rstrip() + "\n\n" + fresh + ("\n" + tail.strip() + "\n" if tail.strip() else "")
    new_head = head
    for key, val in (("source_synced", TODAY), ("updated", TODAY)):
        new_head = re.sub(rf"^{key}:.*$", f"{key}: {val}", new_head, flags=re.M) \
            if re.search(rf"^{key}:", new_head, re.M) else new_head.rstrip("\n") + f"\n{key}: {val}"
    # тезис написан по прежнему тексту: снимаем отметку, `agent:distill` перепишет
    new_head = drop_thesis_mark(new_head)
    # Вместе с тезисом снимается и вердикт «знания нет»: он вынесен по
    # ПРЕЖНЕМУ тексту, а текста стало больше. Оставить его значило бы
    # закрыть карточке дорогу к тезису навсегда.
    new_head = re.sub(r"^distill_empty:.*$\n?", "", new_head, flags=re.M)
    print(f"{'✅ обновлён источник' if apply else '(dry-run) обновить источник'}: {path} · "
          f"{len(body)} симв.")
    if apply:
        return 0 if put_card(path, with_meeting_mark(new_head + "\n---\n" + new_rest), "body", old_text) else 1
    return 0


def by_line(model: str) -> str:
    """Строка `built_by:` — какая модель разбирала источник на карточки.

    Раньше это знание жило только в журнале прогона, а журналы удаляются по сроку
    хранения. Сравнить разбор на двух моделях оказалось не на чем: из полутора тысяч
    карточек сопоставить удалось двадцать три. Модель — свойство того, как карточка
    сделана, и место ему в карточке.
    """
    return f'built_by: "{model}"\n' if model else ""


def stub_text(text: str) -> bool:
    """Карточка — заготовка без знания? Определение одно на движок: `is_placeholder`."""
    from aurora_common import frontmatter as _fm, is_placeholder as _stub
    return _stub(_fm(text), text)


def unmark_placeholder(path: str) -> None:
    """Снять с наполненной карточки оба признака заготовки и служебные строки пустышки.

    Снимаем ОБА признака — статус и тег: `is_placeholder` читает и то и другое, и со
    снятым одним карточка знания по-прежнему числилась бы пустышкой.
    """
    from aurora_common import with_fields
    was = open(path, encoding="utf-8", errors="ignore").read()
    # Заготовку прежних версий завёл движок, но пометки происхождения она не несла; наполняет её тоже движок
    # (дословный текст источника), поэтому метка встаёт сейчас — без неё шаблон не отличил бы «ждёт тезиса» от
    # рукописной карточки без определения.
    fields = {"status": "draft"}
    if not re.search(r"(?m)^built:", was.split("\n---", 1)[0]):
        fields["built"] = "machine"
    text = with_fields(was, fields)
    text = re.sub(r"(?m)^tags:\s*\[\s*[\"']?заготовка[\"']?\s*\]\s*$", "tags: []", text, count=1)
    text = "\n".join(line for line in text.split("\n")
                     if not line.startswith(("_Заготовка:", "_Наполните её")))
    put_card(path, text, "body", was)


def build_card(title: str, source: str, spec: str, into: str, apply: bool,
               summary: str = "", paras: str = "", root: str = "",
               append_to: str = "", by: str = "") -> int:
    """Собрать карточку из указанных секций источника: текст переносится дословно.

    `root` — откуда читать файл, когда текущая папка процесса не корень проекта (так
    зовёт агент, разбирающий источники в несколько потоков: менять папку процесса ради
    одного чтения нельзя — она общая на все потоки). В провенанс уходит `source` КАК ЕСТЬ:
    путь в карточке относительный, и абсолютный сломал бы сверку с манифестом и отметку
    «разобрано».
    """
    read_from = source if (not root or os.path.isabs(source)) else os.path.join(root, source)
    if not os.path.isfile(read_from):
        print(f"build_plan: нет файла {source}", file=sys.stderr)
        return 1
    if link_escapes(read_from):
        print(f"build_plan: {source} — ссылка за пределы проекта или к секретам, не читаю",
              file=sys.stderr)
        return 1
    # Раздел базы — закрытый список, а не свободная строка: `--to «Модель данных»`
    # молча заводил папку вне схемы, и doctor находил её блокером уже после того,
    # как карточки туда легли. Схему расширяют релизом кита, а не опечаткой в флаге.
    table = section_type(root)
    if into not in table:
        print(f"build_plan: раздела «{into}» нет в схеме базы. Разделы: "
              + ", ".join(sorted(table)), file=sys.stderr)
        return 1
    raw = open(read_from, encoding="utf-8", errors="ignore").read()
    if paras:
        # Источник без заголовков резать не по чему, и раньше он целиком уходил человеку.
        # Границы для такого предлагает планировщик — по описи абзацев, а не по тексту, —
        # а сюда приходят номерами. Текст всё равно переносит движок: дословность не
        # зависит от того, кто выбрал границу.
        # У стенограммы встречи единица — реплика, а не абзац: запись экрана идёт строкой
        # на фразу без пустых строк. Нумерация та же, что видел планировщик (`meeting_turns`).
        blocks = (meeting_turns(raw) if is_meeting(source)
                  else [x for x in re.split(r"\n\s*\n", raw) if x.strip()])
        secs = [(title, b) for b in blocks]
        spec = paras
    else:
        secs = sections(raw)
    picked: list = []
    for part in spec.split(","):
        part = part.strip()
        if not part:
            continue
        if "-" in part:
            a, b = part.split("-", 1)
            rng = range(int(a), int(b) + 1)
        else:
            rng = [int(part)]
        for n in rng:
            if not 1 <= n <= len(secs):
                print(f"build_plan: секции {n} нет — в источнике их {len(secs)}",
                      file=sys.stderr)
                return 1
            picked.append(secs[n - 1])
    if not picked:
        print("build_plan: не указано ни одной секции (--sections 1,3-5)", file=sys.stderr)
        return 1

    # Абзацы склеиваются как есть: заголовок у них общий — имя карточки. Секции же
    # приходят каждая со своим названием, и без него текст теряет структуру источника.
    body = ("\n\n".join(b for _t, b in picked) if paras
            else "\n\n".join(f"## {t}\n\n{b}" if len(picked) > 1 else b for t, b in picked))
    # Дословный текст чужой: его служебные заголовки хвоста («Исправления человеком»,
    # «История изменений») не должны читаться как хвост самой карточки.
    body = quote_safe(body)
    # Дополнение существующей карточки: знание о сущности копится в ней, а не расходится
    # по новым именам. Карточку ищем по имени — раздел у неё уже свой.
    if append_to:
        target = find_card(append_to, root)
        if not target:
            # Карточки нет — но терять из-за этого весь источник нельзя. Модель могла
            # назвать её по памяти или ошибиться в имени сильнее, чем на букву; знание
            # при этом разобрано и годно. Заводим карточку под этим именем: лишнюю
            # человек сольёт (`kb:twins`), а потерянный источник придётся разбирать
            # заново, и он потеряется молча — в отчёте будет «сбой», а не «нет карточки».
            print(f"build_plan: карточки «{append_to}» нет — завожу новую под этим именем.",
                  file=sys.stderr)
            title, append_to = append_to, ""
        else:
            old_text = open(target, encoding="utf-8", errors="ignore").read()
            was_stub = stub_text(old_text)
            rc = append_card(target, old_text, body, source, apply, root)
            if rc == 0 and apply:
                add_er_labels(target, split_er_label(append_to)[1])
                if was_stub:
                    unmark_placeholder(target)
            return rc

    # Сущность модели данных называется кодом, подпись уходит в синонимы (Т-74). Разрез
    # делается ДО имени файла: иначе файл назывался бы полной формой, а шапка — кодом.
    # Одинаковый код — это одна сущность по определению, поэтому готовая карточка с тем же
    # кодом не повод отказать, а место, куда знание дописывается. Модель, называя сущность
    # полной формой, не может знать, что карточка уже заведена: на живой базе один код
    # приходил с двумя разными подписями, а четыре кода совпали с уже заведёнными полями.
    # Имя файла вместо заголовка: модель видит карточки по именам файлов и так их и зовёт.
    # Файл получится тем же, а заголовок — человеческим.
    title = title_from_stem(title)
    # Номер страницы Confluence именем сущности не бывает. Так называли карточки, когда видели только путь
    # файла глубокой ветки (`…/123456.md`), а название страницы лежало лишь в шапке.
    if named_by_page_id(title, source, root):
        page_title = page_title_of(owner_page(source, root), root)
        print(f"build_plan: имя «{title}» — номер страницы Confluence, а не название сущности. Назовите карточку по "
              "предмету темы" + (f" (страница называется «{page_title}»)" if page_title else "") + ".",
              file=sys.stderr)
        return 1
    title, er_labels = split_er_label(title)
    if er_labels:
        target = find_card(title, root)
        if target:
            old_text = open(target, encoding="utf-8", errors="ignore").read()
            if source in card_sources(old_text):
                rc = refresh_card(target, old_text, body, source, apply, root)
            else:
                rc = append_card(target, old_text, body, source, apply, root)
            if rc == 0 and apply:
                add_er_labels(target, er_labels)
            return rc

    # Заготовка-тень: карточка с этим именем уже есть в ДРУГОМ разделе. Путь `--card` искал
    # только в своём: рядом с пустой заготовкой в Glossary рождалось знание в Systems,
    # заготовка оставалась пустой навсегда, а знание — без входящих ссылок. На живом проекте
    # таких пар было шесть. Карточка — сущность: знание дописывается в неё, а не рядом.
    own = os.path.join(root, KB_ROOT, into, card_filename(title) + ".md") if root \
        else os.path.join(KB_ROOT, into, card_filename(title) + ".md")
    elsewhere = find_card(title, root, exact=True)
    if elsewhere and os.path.normpath(elsewhere) != os.path.normpath(own):
        old_text = open(elsewhere, encoding="utf-8", errors="ignore").read()
        was_stub = stub_text(old_text)
        if source in card_sources(old_text):
            rc = refresh_card(elsewhere, old_text, body, source, apply, root)
        else:
            rc = append_card(elsewhere, old_text, body, source, apply, root)
        if rc == 0 and apply and was_stub:
            unmark_placeholder(elsewhere)
        print(f"  ↳ «{title}» уже есть: {elsewhere} — знание дописано туда, а не рядом")
        return rc

    safe = card_filename(title)
    path = os.path.join(KB_ROOT, into, safe + ".md")
    if os.path.exists(path):
        # Та же карточка из того же источника — это повторный проход, а не конфликт:
        # источник правят и разбирают снова. Отказывать здесь значит ронять разбор на
        # каждом обновлении страницы. Чужое имя из другого источника — другое дело.
        old_text = open(path, encoding="utf-8", errors="ignore").read()
        was = card_sources(old_text)
        if source in was:
            # Тот же источник — это повторный проход. Раньше он молча ничего не делал, и
            # изменившаяся страница Confluence в базу не попадала никогда: карточка есть,
            # значит «уже собрана». Теперь заменяем перенесённый текст на свежий, а всё
            # остальное — тезис, подвал истории, связи, шапку — оставляем как есть.
            # `distilled` снимаем: тезис написан по прежнему тексту и устарел. Его
            # перепишет `agent:distill`, сохранив прежний в истории карточки.
            return refresh_card(path, old_text, body, source, apply, root)
        print(f"build_plan: карточка «{safe}» уже есть и собрана из другого источника: "
              f"{', '.join(was) or '—'}\n"
              "Если это ТА ЖЕ сущность — допишите знание в неё: "
              f"--append «{safe}» вместо --card. Знание о сущности копится в одной "
              "карточке.\nЕсли сущность другая — дайте карточке другое имя, "
              "по которому её отличат.",
              file=sys.stderr)
        return 1
    # `built: machine` — метка машинной нарезки. Текст перенесён из источника дословно,
    # но границы темы и имя выбрала модель, а вёрстка исходника осталась в теле. Пока
    # человек не довёл карточку, автоматическая приёмка её не берёт: доверенный источник
    # отвечает за факты, а не за то, что тема выделена правильно.
    # `summary` — одна фраза о сути. Она нужна не человеку (он видит заголовок), а
    # выборке: по ней модель понимает, о чём карточка, не читая её целиком, и вся база
    # умещается в оглавление на пару десятков тысяч токенов.
    # Код документа из имени — в синонимы: карточка знания называется по объекту.
    title, codes = split_doc_code(title)
    codes = er_labels + codes          # подпись сущности ER — синоним (Т-74)
    # Источники списком с самого рождения карточки. Одно поле `source:` держало ровно
    # один документ, а карточка — сущность: про один объект говорят несколько артефактов,
    # и все они в неё накапливаются. С одним полем после первого же дополнения оно начнёт
    # называть один источник из пяти.
    # Шапку строит шаблон типа (`card_types.render_card`): `template:` и `kind:` стоят с самого рождения. Вид тот же,
    # что назначит `kb:kind` следом по правилу, — но в пределах видов типа: шаблон роли не знает вида «документ».
    reg = registry_for(root or ".")
    type_id = table.get(into, "concept")
    fields = {"title": title, "aliases": codes, "kind": fresh_kind(into, body, source, type_id, reg),
              "status": "draft", "summary": summary.strip(), "sources": source_refs(source), "source_synced": TODAY,
              "created": TODAY, "updated": TODAY, "built": "machine", "built_by": by,
              # Требование, сказанное на встрече, — заявлено, но не согласовано (правило
              # базы для встреч: `req_status: stated`).
              "req_status": "stated" if into == "Requirements" and is_meeting(source) else ""}
    print(f"{'✅' if apply else '(dry-run)'} {path} · секций {len(picked)} · "
          f"{len(body)} симв.")
    if not apply:
        print("Повторите с --apply, чтобы записать.")
        return 0
    try:
        card = with_meeting_mark(render_card(type_id, fields, f"# {title}\n\n{body}\n", reg=reg, gap=1))
    except UnknownCardType as e:
        # Раздел вне реестра или выключенный тип: карточка не создаётся, «похожий» тип не подбирается.
        print(f"build_plan: {e}", file=sys.stderr)
        return 1
    return 0 if put_card(path, card, "create") else 1


def fresh_kind(into: str, body: str, source: str, type_id: str, reg) -> str:
    """Вид только что перенесённой карточки: тот, что назначит `kb:kind` (правило по источнику, разделу и форме
    текста), в пределах видов типа. Без `kb_kind` (повреждённая копия движка) — `knowledge`, как у любого знания."""
    try:
        import kb_kind
        kind = kb_kind.guess(os.path.join(KB_ROOT.rsplit(os.sep, 1)[-1] or "AuroraKnowledgeDB", into, "x.md"),
                             {}, body, [source])[0]
    except Exception:  # noqa: BLE001 — вид не должен ронять разбор: kb:kind назначит его следом
        kind = "knowledge"
    return fit_kind(type_id, kind, reg)


def sources_in_use() -> set:
    """Пути источников, на которые ссылается хоть одна карточка базы.

    Имя нарочно не `card_sources`: так зовётся чтение источников ОДНОЙ карточки в
    `aurora_common`. Два разных смысла под одним именем уже сталкивались — локальная
    функция молча перекрывала импорт, и разбор падал на живом прогоне.
    """
    out = set()
    for path in walk_md(KB_ROOT, skip_service=True):
        try:
            head = head_text(path)
        except Exception:  # noqa: BLE001
            continue
        for src in card_sources(head):
            out.add(src.split("#")[0].strip())
    return out


# Пороги «разобрано слишком тонко». Числа не из головы: на живой базе в 427 разобранных
# источников медиана — 3,6 КБ исходника на карточку, 90-й перцентиль — 7,8. Пятнадцать
# оставляют запас на пересказы и служебные страницы, но ловят «59 КБ → одна карточка».
THIN_KB_PER_CARD = 15
THIN_HEAD_RATIO = 3          # заголовков втрое больше, чем карточек, — темы остались
# Сколько тонких источников «Починить базу» возвращает в план за проход. Перечитывает их
# «Обновить базу» моделью: на PRJ-C 4.10.2026 тонких было 236, и вернуть их разом значило
# бы одну ночь на перечитку вместо обычного обновления. Крупные — первыми.
THIN_REOPEN_CAP = 25


def card_counts() -> dict:
    """{источник: сколько карточек базы на него ссылаются}."""
    out: dict = {}
    for path in walk_md(KB_ROOT, skip_service=True):
        try:
            head = head_text(path)
        except Exception:  # noqa: BLE001
            continue
        # Карточка накапливает знание из нескольких источников, и каждый из них вправе
        # считать её своей: «сколько карточек дал документ» — про вклад, а не про
        # владение. Иначе накопленная карточка исчезнет из счёта всех, кроме первого.
        for src in card_sources(head):
            key = src.split("#")[0].strip()
            out[key] = out.get(key, 0) + 1
    return out


def thin_sources(manifest: dict, group: str) -> list:
    """[(источник, КБ, заголовков, карточек)] — разобранные подозрительно тонко.

    Карточка есть, значит `--reopen` такой источник не тронет, — а разобран он мог быть
    до середины: модель прочла первые разделы и остановилась. Признаков два, и оба видны
    без модели: объём исходника на одну карточку и число структурных заголовков против
    числа карточек. Это подозрение, а не приговор: пересказ на сорок страниц законно
    даёт одну карточку.
    """
    counts = card_counts()
    rechecked = manifest.get("thin_rechecked") or {}
    out = []
    for path in sorted(manifest.get("sources") or {}):
        if group and not path.startswith(group):
            continue
        n = counts.get(path, 0)
        if n == 0 or not os.path.isfile(path):
            continue
        if ((manifest["sources"][path] or {}).get("by")) == "kb:cite":
            continue          # нарезан дословно по статьям и пунктам: «тонко» для него не бывает, перечитывать моделью нечего
        # Отозванную авторами страницу не перечитывают: её знание в базу не идёт вовсе.
        if retired_page(path):
            continue
        # Перечитан после прошлой отметки и с тех пор не менялся: второй разбор того же
        # текста дал столько же — значит, это законно короткий пересказ, а не обрыв.
        if rechecked.get(path) and rechecked[path] == file_hash(path):
            continue
        size = os.path.getsize(path)
        text = open(path, encoding="utf-8", errors="ignore").read()
        heads = len(re.findall(r"^#{2,3} ", text, re.M))
        if size / 1024 / n >= THIN_KB_PER_CARD or (heads >= 6 and n * THIN_HEAD_RATIO < heads):
            out.append((path, size // 1024, heads, n))
    return sorted(out, key=lambda r: -r[1])


def reopen(manifest: dict, group: str, apply: bool) -> int:
    """Снять отметку с источников, которые ничего не дали базе.

    Отметку «обработан» ставит ассистент (`--done`), а не сам разбор, — и она врёт в обе
    стороны: файл разобран, но не отмечен (попадёт в план второй раз), либо отмечен, но
    карточек не появилось (выпал из плана навсегда). Второе тише и опаснее: прогресс
    растёт, знание — нет.

    Ноль карточек — не всегда ошибка: задача Jira или готовый справочник в `Reference/`
    честно не порождают новых карточек. Поэтому сверяемся не со счётчиком в манифесте, а с
    базой: есть ли хоть одна карточка с таким `source`.
    """
    known = sources_in_use()
    victims, rejudge = [], 0
    for path in sorted(manifest.get("sources") or {}):
        if group and not path.startswith(group):
            continue
        if not os.path.isfile(path):
            continue
        # Источник изменился после разбора — его надо перечитать, даже если карточки
        # из него есть. Раньше `--reopen` брал только бесплодные, и правка страницы в
        # Confluence не доходила до базы никогда: «карточки есть, значит разобран».
        rec = (manifest.get("sources") or {}).get(path) or {}
        changed = bool(rec.get("hash")) and rec["hash"] != file_hash(path)
        # Стенограмма, нарезанная прежним правилом: таблица протокола рвалась посреди
        # строки, и карточки получали чужие пункты. Такую разбираем заново — один раз.
        from aurora_common import TURN_RULE, is_meeting, meeting_has_long_table
        stale_turns = (is_meeting(path) and int(rec.get("turns_rule") or 0) < TURN_RULE
                       and meeting_has_long_table(
                           open(path, encoding="utf-8", errors="ignore").read()))
        if path in known and not changed and not stale_turns:
            continue
        # Источник, ПРИЗНАННЫЙ ПУСТЫМ, — это разобранный источник, а не пропущенный.
        # Вердикт вынесен, записан в манифест (`empty_reason`) и проверен: с 1.100.41
        # движок отклоняет «пусто» там, где в тексте лежат данные. Возвращать такой в
        # план значит гонять модель по одному и тому же вечно — ровно то, из-за чего
        # маршрут «Обновить базу» никогда не заканчивался работой в ноль.
        #
        # Изменился файл — вернём: вердикт был о прежнем тексте.
        # Вердикт выносился по тому, что движок показал модели. Правило показа поменялось
        # (`EMPTY_RULE`) — вердикт вынесен о другом тексте и пересматривается один раз:
        # до 1.145.0 модели прятали как «служебные» секции «История версии заявки» и
        # «Инструкция: подписание с МЧД» и получали честное «пусто» о знании (PRJ-C).
        if (rec.get("empty_reason") and not changed and not stale_turns
                and int(rec.get("empty_rule") or 0) >= EMPTY_RULE):
            continue
        if rec.get("empty_reason") and not changed:
            rejudge += 1
        victims.append(path)

    by_group: dict = {}
    for p in victims:
        top = "/".join(p.split("/")[:2])
        by_group[top] = by_group.get(top, 0) + 1
    print(f"# Переоткрыть источники — {TODAY}\n")
    print(f"Вернуть в план: {len(victims)} — не дали ни одной карточки, изменились после "
          "разбора или разобраны по прежним правилам показа\n")
    print("Источники с вынесенным вердиктом «пусто» сюда не входят: это разобранные "
          "источники, а не пропущенные. Изменится файл — вернутся сами.\n")
    if rejudge:
        print(f"Исключение — {rejudge} вердиктов «пусто», вынесенных по прежним правилам показа "
              "(служебные секции, шаблон страницы): модель видела не тот текст, и вердикт "
              "пересматривается один раз.\n")
    for g, n in sorted(by_group.items(), key=lambda kv: -kv[1]):
        print(f"- {g}: {n}")
    print("\nЗадачи Jira и готовые справочники Reference/ часто дают ноль законно — "
          "сузьте разбор группой: --reopen --group Sources/Confluence")
    if not apply:
        print("\n(dry-run) Ничего не записано. Повторите с --apply.")
        return 0
    for p in victims:
        manifest["sources"].pop(p, None)
    save_manifest(manifest)
    print(f"\n✅ Возвращено в план: {len(victims)}. Проверьте: build_plan.py --status")
    return 0


# Версия правил, по которым модели показывают источник перед вердиктом «пусто». Меняется,
# когда меняется показ: служебные секции, шаблон страницы. Вердикты по прежней версии
# `--reopen` возвращает в план — один раз, дальше они снова стоят.
EMPTY_RULE = 2


def mark_done(manifest: dict, target: str, claimed: int, empty: str, root: str = "") -> int:
    """Отметить источник разобранным — но только если разбор виден в базе.

    Отметку ставит ассистент, и до 1.47.0 она означала «сказал, что разобрал»: скрипт
    записывал её на слово, вместе с числом карточек, которое ассистент называл сам. На
    живой базе так набралось 356 отметок с нулём карточек — источники выпали из плана,
    не дав знания.

    Теперь отметка — следствие факта: карточки с таким `source` либо есть в базе, либо
    отметки нет. Число берём из базы, а не из флага. Законный ноль (задача Jira без
    знания, служебная страница-оглавление) объявляется явно: `--empty "<причина>"`.
    """
    # `root` — откуда читать файл, когда текущая папка процесса не корень проекта. Ключ
    # в манифесте и сверка с полем `source:` карточек остаются на ОТНОСИТЕЛЬНОМ пути:
    # абсолютный ключ развалил бы и то, и другое.
    read_from = target if (not root or os.path.isabs(target)) else os.path.join(root, target)
    if not os.path.isfile(read_from):
        print(f"build_plan: нет файла {target}", file=sys.stderr)
        return 1
    path = target.replace("\\", "/")
    found = card_counts().get(path, 0)

    if found == 0 and not empty:
        print(f"build_plan: карточек с `source: {path}` в базе нет — отметка не поставлена.\n"
              "Разбор считается сделанным по факту, а не по слову: создайте карточки и "
              "повторите.\n"
              f'Если источник действительно ничего не даёт: --done {path} --empty "причина"',
              file=sys.stderr)
        return 1

    # Хеш — от содержимого, значит читаем по разрешённому пути; ключом в манифесте
    # остаётся относительный `path`.
    rec = {"hash": file_hash(read_from), "processed": TODAY, "cards": found}
    from aurora_common import TURN_RULE, is_meeting
    if is_meeting(path):
        rec["turns_rule"] = TURN_RULE
    if found == 0:
        rec["empty_reason"] = empty
        rec["empty_rule"] = EMPTY_RULE
    manifest["sources"][path] = rec
    save_manifest(manifest)

    if found == 0:
        print(f"✅ {path}: отмечен пустым — {empty}")
        return 0
    note = ""
    if claimed and claimed != found:
        note = f" (называли {claimed} — записано то, что нашлось в базе)"
    print(f"✅ {path}: обработан, карточек {found}{note}")
    kb = os.path.getsize(read_from) / 1024 / found
    heads = len(re.findall(r"^#{2,3} ",
                           open(read_from, encoding="utf-8", errors="ignore").read(), re.M))
    if kb >= THIN_KB_PER_CARD or (heads >= 6 and found * THIN_HEAD_RATIO < heads):
        print(f"⚠️  на карточку приходится {kb:.0f} КБ исходника"
              f"{f', заголовков {heads}' if heads else ''} — похоже, разобрана только часть. "
              "Проверьте, не осталось ли тем.")
    return 0


def thin_report(manifest: dict, group: str, apply: bool) -> int:
    rows = thin_sources(manifest, group)
    print(f"# Разобрано тонко — {TODAY}\n")
    print(f"Источников с подозрением на неполный разбор: {len(rows)}")
    print(f"Порог: {THIN_KB_PER_CARD} КБ исходника на карточку либо заголовков "
          f"втрое больше, чем карточек\n")
    for path, kb, heads, n in rows[:30]:
        print(f"- {path}\n    {kb} КБ · заголовков {heads} · карточек {n}")
    if len(rows) > 30:
        print(f"- … ещё {len(rows) - 30}")
    print("\nПересказ на сорок страниц законно даёт одну карточку — это подозрение, а не "
          "приговор.\nВернуть в план: --thin --reopen --apply (можно сузить --group). "
          f"За проход — не больше {THIN_REOPEN_CAP}, крупные первыми; перечитанный и "
          "оставшийся тонким источник второй раз не возвращается, пока не изменится.")
    if not apply:
        print("\n(dry-run) Ничего не записано.")
        return 0
    take = rows[:THIN_REOPEN_CAP]
    rechecked = manifest.setdefault("thin_rechecked", {})
    for path, *_ in take:
        manifest["sources"].pop(path, None)
        rechecked[path] = file_hash(path)
    save_manifest(manifest)
    left = len(rows) - len(take)
    print(f"\n✅ Возвращено в план: {len(take)}"
          + (f", остальные {left} — в следующие проходы" if left else "")
          + ". Перечитает их «Обновить базу».")
    return 0


def main() -> int:
    ap = argparse.ArgumentParser(description="План извлечения карточек из источников")
    ap.add_argument("--budget", type=int, default=250_000,
                    help="символов на партию (по умолчанию 250000 ≈ один заход модели)")
    ap.add_argument("--max-files", type=int, default=40,
                    help="сколько источников максимум в одной партии (по умолчанию 40)")
    ap.add_argument("--partition", type=int, help="показать только эту партию")
    ap.add_argument("--tasks", type=int, default=5, metavar="N",
                    help="на сколько партий печатать задание (по умолчанию 5)")
    ap.add_argument("--from", type=int, default=1, metavar="N", dest="start",
                    help="с какой партии начинать печать заданий (по умолчанию с первой)")
    ap.add_argument("--done", metavar="FILE", help="отметить источник обработанным")
    ap.add_argument("--cards", type=int, default=0,
                    help="сколько карточек извлечено — сверяется с базой (для --done)")
    ap.add_argument("--empty", metavar="ПРИЧИНА",
                    help="отметить источник, из которого знания не вышло, назвав причину")
    ap.add_argument("--status", action="store_true", help="прогресс по манифесту")
    ap.add_argument("--slice", metavar="FILE",
                    help="раскадровка источника: его секции с размерами и превью")
    ap.add_argument("--slice-chars", type=int, default=110, metavar="N",
                    help="сколько текста секции показывать (агенту нужно больше человека)")
    ap.add_argument("--by", default="", metavar="МОДЕЛЬ",
                    help="какая модель разобрала источник — уйдёт в `built_by:` карточки")
    ap.add_argument("--card", metavar="TITLE",
                    help="собрать карточку из секций источника (--from, --sections)")
    ap.add_argument("--append", metavar="КАРТОЧКА", default="",
                    help="дописать секции источника в существующую карточку: знание об "
                         "одной сущности копится в одной карточке, а не расходится по "
                         "новым именам")
    ap.add_argument("--source", metavar="FILE", dest="src", help="источник для --card")
    ap.add_argument("--summary", metavar="ФРАЗА", default="",
                    help="одна фраза о сути карточки: по ней идёт выборка и строится "
                         "оглавление базы для модели")
    ap.add_argument("--sections", metavar="N,M-K", default="",
                    help="номера секций из раскадровки (для --card)")
    ap.add_argument("--paras", metavar="N-M", default="",
                    help="номера абзацев вместо секций: для источников без заголовков, "
                         "границы которых предложил планировщик")
    ap.add_argument("--to", metavar="SECTION", default="Concepts",
                    help="раздел базы для --card (по умолчанию Concepts)")
    ap.add_argument("--thin", action="store_true",
                    help="источники, разобранные подозрительно тонко: карточка есть, но "
                         "объём и структура исходника говорят, что разбор не дошёл до конца")
    ap.add_argument("--reopen", action="store_true",
                    help="вернуть в план источники, отмеченные обработанными, но не давшие "
                         "ни одной карточки")
    ap.add_argument("--group", metavar="NAME",
                    help="ограничить --reopen группой (Confluence, JIRA, Raw/project, …)")
    ap.add_argument("--apply", action="store_true", help="записать (для --reopen)")
    ap.add_argument("--failed", metavar="FILE", help=argparse.SUPPRESS)  # агент: учесть сбой
    ap.add_argument("--critic", action="store_true", help=argparse.SUPPRESS)  # сбой — отказ критика
    ap.add_argument("--note", default="", help=argparse.SUPPRESS)
    ap.add_argument("--retry-failed", action="store_true",
                    help="вернуть в план источники, отложенные после сбоев разбора")
    a = ap.parse_args()

    target = a.done or a.failed or a.slice or (a.src if a.card or a.append else "")
    blocked = (target if web_page_blocked(target) else "") if target else project_web_recovery()
    if blocked:
        print(f"build_plan: {WEB_RECOVERY_REQUIRED}: {blocked}", file=sys.stderr)
        return 2

    if not os.path.isdir(KB_ROOT):
        print(f"build_plan: нет {KB_ROOT}/ — запускайте из корня проекта", file=sys.stderr)
        return 1

    manifest = load_manifest()
    manifest.setdefault("sources", {})

    if a.done:
        return mark_done(manifest, a.done, a.cards, a.empty)
    if a.failed:
        n = record_failure(a.failed, a.note, critic=a.critic)
        print(f"⏸ {a.failed}: разбор не удался {n} раза подряд — отложен до изменения файла"
              if n >= DEFER_AFTER else f"сбой разбора учтён: {a.failed} ({n} из {DEFER_AFTER})")
        return 0
    if a.retry_failed:
        n = len(load_failures())
        if os.path.isfile(FAILURES):
            os.remove(FAILURES)
        print(f"✅ Возвращено в план источников, отложенных после сбоев: {n}")
        return 0

    if a.slice:
        return slice_report(a.slice, a.slice_chars)
    if a.append:
        if not a.src:
            print("build_plan: для --append нужен --source <источник>", file=sys.stderr)
            return 1
        return build_card("", a.src, a.sections, a.to, a.apply, a.summary,
                          a.paras, append_to=a.append)
    if a.card:
        if not a.src:
            print("build_plan: для --card нужен --source <источник>", file=sys.stderr)
            return 1
        return build_card(a.card, a.src, a.sections, a.to, a.apply, a.summary,
                          a.paras, by=a.by)
    if a.thin or (a.reopen and a.thin):
        return thin_report(manifest, a.group or "", a.reopen and a.apply)
    if a.reopen:
        return reopen(manifest, a.group or "", a.apply)

    failures = load_failures()
    rows = _source_rows(manifest, failures)
    # Отложенный — не «осталось»: по нему маршрут мерит, двигается ли работа, и один
    # неразбираемый источник держал бы цикл вечно. Но и не «обработано» — он назван ниже.
    parked = [r for r in rows if r[3] == "отложен"]
    todo = [r for r in rows if r[3] not in ("обработан", "отложен")]
    done = [r for r in rows if r[3] == "обработан"]
    cards_total = sum(r[4] for r in done)

    print(f"# План извлечения — {TODAY}\n")
    print(f"Источников: {len(rows)} · обработано: {len(done)} "
          f"({cards_total} карточек) · осталось: {len(todo)}"
          + (f" · отложено: {len(parked)}" if parked else ""))
    for _g, path, _s, _st, _c in parked:
        rec = failures.get(path) or {}
        print(f"  ⏸ {path}: разбор не удался {rec.get('count')} раза подряд — "
              f"{str(rec.get('note', ''))[:140]}. Вернётся сам, когда изменится файл; "
              "сразу — `kb:build --retry-failed`")
    by_group = {}
    for g, _p, s, st, _c in rows:
        d = by_group.setdefault(g, {"всего": 0, "осталось": 0, "объём": 0})
        d["всего"] += 1
        if st not in ("обработан", "отложен"):
            d["осталось"] += 1
            d["объём"] += s
    print()
    print("| Группа | Всего | Осталось | Объём осталось |")
    print("|---|---|---|---|")
    for g, _ in GROUPS:
        d = by_group.get(g)
        if d:
            print(f"| {g} | {d['всего']} | {d['осталось']} | {d['объём'] // 1024} КБ |")

    loose = untranscribed()
    if loose:
        print(f"\n⚠ Не разобраны: нет транскрипта — {len(loose)} (документы, вложения, схемы). Знание из них "
              "в базу не попадёт, пока не пройдёт `kb:ingest-office` («Превратить docx/pdf/xlsx в текст»); "
              "если после него файл остался в этом списке, текста в нём слишком мало или нужного конвертера нет:")
        for p in loose[:8]:
            print(f"  - {p}")
        if len(loose) > 8:
            print(f"  … ещё {len(loose) - 8}")
    if LOW_QUALITY:
        print(f"\n⚠ Низкого качества — в план не включены: {len(LOW_QUALITY)}. Текст транскрипта пуст или не "
              "читается (скан без распознавания, битая кодировка); исправьте оригинал или включите "
              "распознавание, затем `kb:ingest-office --force`:")
        for p in LOW_QUALITY[:8]:
            print(f"  - {p}")
        if len(LOW_QUALITY) > 8:
            print(f"  … ещё {len(LOW_QUALITY) - 8}")

    if a.status:
        return 0
    if not todo:
        print("\n✅ Все источники обработаны. Изменится источник — он вернётся в план сам.")
        return 0

    # Партиции: порядок групп из build.md, внутри — сначала терминология, потом от
    # мелких к крупным.
    #
    # Терминология идёт первой не для красоты. Модель, разбирающая источник, видит в нём
    # незнакомое сокращение и **придумывает** правдоподобную расшифровку — промпт требует
    # определения, а сказать «не знаю» ей никто не разрешал. На живом проекте так родились
    # два выдуманных значения одной аббревиатуры, разошедшиеся по восьми карточкам.
    # Лечится это тем, что расшифровки подаются в промпт (`agent_runner.with_terms`), —
    # но подать можно только то, что уже разобрано. Значит словари и справочники терминов
    # обязаны попасть в базу раньше всех, кто на них ссылается.
    order = {g: i for i, (g, _) in enumerate(GROUPS)}
    todo.sort(key=lambda r: (order.get(r[0], 99), 0 if is_terminology(r[1]) else 1,
                             r[2], r[1]))
    partitions, cur, used = [], [], 0
    for r in todo:
        if cur and (used + r[2] > a.budget or len(cur) >= a.max_files):
            partitions.append(cur)
            cur, used = [], 0
        cur.append(r)
        used += r[2]
    if cur:
        partitions.append(cur)

    print(f"\nПартий: {len(partitions)} (бюджет {a.budget // 1024} КБ и не больше {a.max_files} файлов на заход)")
    big = [r for r in rows if r[2] > a.budget]
    if big:
        print(f"Из них {len(big)} — один файл на партию: он крупнее бюджета целиком "
              "(делить источник нельзя, карточки потеряют контекст)")
    print()
    print("Значки у источника: 🆕 — движок его ещё не разбирал; "
          "♻️ — разбирал, но файл с тех пор изменился и нужен повторный проход.\n")
    for i, part in enumerate(partitions, 1):
        if a.partition and i != a.partition:
            continue
        vol = sum(r[2] for r in part) // 1024
        print(f"## Партия {i} — {len(part)} источников, {vol} КБ\n")
        for g, p, s, st, _c in part:
            mark = "🆕" if st == "новый" else "♻️"
            print(f"- {mark} [{g}] {p} ({s // 1024} КБ)")
        print()
        if not a.partition and i >= 3:
            print(f"… ещё {len(partitions) - 3} партий — покажет `--partition N`\n")
            break

    print("Порядок обхода — из `build.md`: терминология раньше того, что на неё ссылается.")
    print("После обработки источника: `build_plan.py --done <файл> --cards N` —")
    print("так партия возобновляется с места остановки, а не начинается заново.")
    # Задание печатается всегда: за планом человек идёт ровно затем, чтобы отдать
    # ассистенту следующую партию. Отдельный запуск с `--partition N` ради этого — лишний
    # шаг, а в панели ещё и лишний поиск команды.
    if partitions:
        if a.partition:
            nums = [a.partition] if a.partition <= len(partitions) else []
            if not nums:
                print(f"\nПартии {a.partition} нет: всего их {len(partitions)}.")
        else:
            # Печатаем задания на несколько партий сразу: ходить за каждой отдельной
            # командой человек не обязан, а панель разложит их по кнопкам. Партий бывает
            # три десятка — `--from N` берёт следующую пятёрку, не листая предыдущие.
            start = max(1, a.start)
            nums = list(range(start, min(start + a.tasks - 1, len(partitions)) + 1))
            if not nums:
                print(f"\nПартии {start} нет: всего их {len(partitions)}.")
            else:
                print(f"\nНиже — задания на партии {nums[0]}–{nums[-1]} "
                      f"(всего партий {len(partitions)}). Каждый блок самодостаточен: "
                      "копируется целиком и отдаётся ассистенту.")
                if nums[-1] < len(partitions):
                    print(f"Следующие: `kb:build --from {nums[-1] + 1}` — "
                          f"партии {nums[-1] + 1}–{min(nums[-1] + a.tasks, len(partitions))}.")
        for num in nums:
            print(task_prompt(num, partitions[num - 1], len(partitions)))
    return 0


if __name__ == "__main__":
    sys.exit(main())

#!/usr/bin/env python3
"""ctx_pack.py — сборка context pack по правилам ретрива (фреймворк «Аврора»).

Пак собирается детерминированно: отбор карточек, фильтр по статусу и релизу, шапки
доверия, преамбула и бюджет — это правила из `references/retrieval.md`, а не понимание.
Раньше их выполняла модель «по памяти»: шапка могла потеряться, `imported` — уехать в
контекст как факт, а `usage.log` (топливо очереди верификации) не вестись вовсе.

  python3 .aurora/scripts/ctx_pack.py "Заявка"                 # пак по теме
  python3 .aurora/scripts/ctx_pack.py "Заявка" --mode ask      # + история: deprecated и отклонённые DR
  python3 .aurora/scripts/ctx_pack.py "Заявка" --budget 8000   # ограничить объём (символов)
  python3 .aurora/scripts/ctx_pack.py "Заявка" --save          # + файл в Artifacts/drafts/

Режимы (`--mode`) по таблице retrieval.md:
  generate (по умолчанию), review — knowledge (доверенный источник) и принятые DR; при
                                    bootstrap (см. ниже) — ещё и помеченные черновики
  ask                             — плюс deprecated и отклонённые/заменённые DR как история
  evaluate                        — плюс draft: знание из недоказанных источников, и DR proposed

Decision Record идёт по своему циклу (`DECISION_STATUSES`), а не по классу доверия: в пак
он входит срезом «Решение + Следствия + отклонённые варианты», с шапкой по состоянию решения.

Bootstrap: пока verified меньше порога из `aurora.config.yaml`, непроверенные
карточки допускаются с громкой шапкой — и пак об этом честно предупреждает.

Каждая включённая карточка дописывается в `AuroraKnowledgeDB/meta/usage.log`: по этому
логу `kb_queue.py` понимает, что верифицировать первым.

Панель: `ctx:context`
В отчётах и рекомендациях называйте эту команду так, как она называется в панели
и в реестре, — а не путём к скрипту: человек нажимает кнопку, а не набирает python3.
"""
from __future__ import annotations

import argparse
import functools
import json
import os
import re
import sys

from aurora_common import (TRUSTED, service_dirs, Card as BaseCard, aliases as card_aliases, body, card_sources, card_type, decision_slice, drop_footer, frontmatter,
                           is_decision_card, is_meeting, is_placeholder, link_targets, read_card_text, related_targets,
                           status_rank, trust_header, untrusted, walk_md, UNTRUSTED_RULE)

ROOT = "AuroraKnowledgeDB"
USAGE = os.path.join(ROOT, "meta", "usage.log")
RELEASES = os.path.join(ROOT, "meta", "releases.md")
from aurora_common import TODAY  # noqa: E402 — дата в UTC, одна на движок
# «US-4.7.2», «US 4.7.2», «4.7.2» в вопросе — номер истории; «PRJ-480» — ключ задачи
STORY_NUM = re.compile(r"(?i)\b(?:US|AC|ALG)?[\s._-]?(\d+(?:\.\d+){1,3})\b")
ISSUE_KEY = re.compile(r"\b([A-Z][A-Z0-9]+-\d+)\b")
JIRA_ROWS = 12            # больше — это уже не ответ на вопрос, а выгрузка бэклога
MODE_STATUSES = {
    # Шкала после перехода на вычисляемое доверие: `knowledge` — знание из доверенного
    # источника, `draft` — из недоверенного либо недоказанного. Легаси-статусы
    # (`verified`, `imported`, `canonical`) читаются как прежде, пока проект не прошёл
    # пересборку: база не должна ослепнуть на время перехода.
    "generate": {"knowledge", "verified", "canonical"},
    "review": {"knowledge", "verified", "canonical"},
    "ask": {"knowledge", "verified", "canonical", "deprecated"},
    "evaluate": {"knowledge", "draft", "verified", "canonical", "in-review", "imported", ""},
    # Встречи (решение пользователя 25.09.2026): сказанное на встрече доверия не получает,
    # но спросить о нём надо уметь — отдельно или вместе с доверенным. Какие карточки из
    # встреч, решает `MEETING_RULE`, а не статус.
    "meetings": set(),
    "trusted_meetings": {"knowledge", "verified", "canonical"},
}
MEETING_RULE = {"meetings": "only", "trusted_meetings": "also"}
# Decision Record: `status` у него — состояние решения (proposed → accepted | rejected →
# superseded), а не класс доверия, и в `MODE_STATUSES` его статусов нет. Без своей таблицы
# решение не доходило до пака ни в одном режиме, и «почему не X» отвечать было нечем.
DECISION_STATUSES = {
    "generate": {"accepted"},
    "review": {"accepted"},
    "ask": {"accepted", "rejected", "superseded"},
    "evaluate": {"accepted", "proposed"},
    "meetings": set(),
    "trusted_meetings": {"accepted"},
}


def is_decision(c) -> bool:
    """Decision Record с состоянием из его цикла (`aurora_common.is_decision_card`)."""
    return is_decision_card(c.fm, c.section)


def is_question(c) -> bool:
    """Запись-вопрос (`type: question`): вопрос не факт, и его статус `draft` — не класс доверия, а константа типа."""
    return card_type(c.fm, c.section) == "question"


def from_meeting(c) -> bool:
    """Карточка держит знание из стенограммы встречи."""
    return any(is_meeting(s) for s in card_sources(c.text))


def mode_allows(c, mode: str, bootstrap: bool = False) -> bool:
    """Берёт ли режим эту карточку в контекст. Заготовка — никогда: в ней нечего читать."""
    if is_placeholder(c.fm, c.text):
        return False
    if is_decision(c):
        return c.status in DECISION_STATUSES[mode]
    if is_question(c):
        return mode == "evaluate"         # только материал для оценки; даже при bootstrap в строгий пак не идёт
    rule = MEETING_RULE.get(mode)
    if rule and from_meeting(c) and c.status != "deprecated":
        return True
    if rule == "only":
        return False
    if c.status in MODE_STATUSES[mode]:
        return True
    return bootstrap and c.status in ("", "imported", "draft", "in-review")
PREAMBLE = (
    "Ниже — карточки базы знаний проекта. Класс доверия указан в шапке каждой карточки и\n"
    "вычислен движком по статусу связанных задач, а не проставлен человеком.\n"
    "knowledge — знание из доверенного источника: постановка устоялась, на это можно\n"
    "опираться. draft — источник недоверенный или связей с задачами нет: материал для\n"
    "оценки, не факт. deprecated — история, не применять.\n"
    "Decision Record — состояние решения, а не класс доверия: accepted — принято и действует;\n"
    "proposed — не факт; rejected и superseded — история, ею объясняют «почему не X», но не\n"
    "применяют.\n"
    "Пометка «🎙 Из встречи» — сказанное на встрече, а не записанное в документе: опираясь\n"
    "на такую карточку, так и называй это в ответе.\n"
    "Противоречие двух knowledge-карточек — это ошибка базы, о которой надо сообщить.\n"
    + UNTRUSTED_RULE
)


# Переключатели ретрива — единая точка настройки для ВСЕХ потребителей контекста:
# `ctx:context`, `agent:ask`, `agent:make`, MCP `search` и подсказка разбора в
# agent_runner читают этот словарь, поэтому менять поведение надо здесь, а не копиями
# ранжирования по местам. Каждый переключатель взвешен на живой базе командой
# `ops:search-quality --compare` (см. numbers в CHANGELOG); дефолт — победившая
# комбинация, а не первое пришедшее решение. Переопределение: env AURORA_RETRIEVAL
# или флаг `--retrieval` в формате «hop_related=1,pagerank=0.25».
RETRIEVAL = {
    "hop_links": True,        # соседи по wiki-ссылкам [[...]] из тела карточки
    "hop_related": False,     # + связи из поля `related:` (их пишет kb:links --cards)
    "hop_backlinks": False,   # + карточки, которые ссылаются на найденную
    "neighbor_full": True,    # сосед в паке целиком; False — свёрнутый (шапка + суть)
    # Замер на живой базе (2038 карточек, 200 самопоиск + 18 эталонных, 2026-09):
    # pagerank=0.25 → R@1 +0.010, MRR +0.005 при +0.5% символов; 0.15 слабее,
    # 0.5 уже хуже (0.925/0.96) — центральность начинает перетягивать релевантность.
    # Хоп по related:/бэклинкам и свёртка соседей дали нулевую дельту — оставлены
    # выключенными, флаги сохранены для будущих замеров (multi-hop не внедряли:
    # раз графовый хоп не добавляет новых карточек в топ, углублять его бессмысленно).
    "pagerank": 0.25,         # вес графовой центральности в fuse: 0 — выключено
    # Граф базы (`kb:graph-export`, meta/graph.json): связи из самих источников — общий ключ
    # Requirement Yogi, одна история, — которых нет в тексте карточек; и тема, в которую
    # граф сложил найденную карточку. Замер 28.09.2026 (PRJ-A самопоиск, PRJ-C эталон 18
    # вопросов): находка и R@1 — те же, а места под соседей выталкивают ответ эталона из
    # пака (0.944 → 0.889). Выключены; сравнить заново — `ops:search-quality --compare typed,theme`.
    "hop_typed": False,       # + карточки, связанные с найденной через её источники
    "hop_theme": 0,           # + столько карточек той же темы на каждую из трёх первых
    # Сколько мест пака держать под соседей. Без этого совпадения по теме заполняют пак
    # целиком, и до переходов очередь не доходит (PRJ-A 28.09.2026: соседей 0 при любых
    # флагах). С восемью местами пак на 13 % меньше, но ответ эталона PRJ-C выпадает чаще.
    "graph_slots": 0,
    # Уверенность выдачи (абсолютная, без нормировки к лучшему в запросе): доля слов вопроса,
    # которые вместе нашли пять лучших карточек (с весом по редкости слова). Ниже `weak` —
    # в пак идёт пометка «слабая опора» с перечнем ненайденного; ниже `abstain` и без
    # поддержки смыслом и точным номером — движок отказывает сам, без обращения к модели.
    # Пороги стартовые: калибровать на эталоне с неотвечаемыми вопросами
    # (`ops:search-quality --compare "base,abstain=0.4"`); `abstain=0` выключает отказ,
    # `weak=0` — пометку.
    "weak": 0.6,
    "abstain": 0.3,
}
_RETRIEVAL_ENV_DONE = False


def configure_retrieval(spec: str) -> list:
    """Применить «k=v,k=v» к RETRIEVAL. → список ошибок (пустой — всё принято).

    Строка приходит из env или флага: ни одна не должна молча не сработать — опечатка
    в имени ключа иначе выглядит как «применилось», а замер сравнивает не те варианты.
    """
    bad = []
    for kv in (spec or "").split(","):
        kv = kv.strip()
        if not kv:
            continue
        if "=" not in kv:
            bad.append(kv)
            continue
        key, raw = (x.strip() for x in kv.split("=", 1))
        if key not in RETRIEVAL:
            bad.append(key)
            continue
        if isinstance(RETRIEVAL[key], bool):
            RETRIEVAL[key] = raw.lower() in ("1", "true", "yes", "on", "вкл")
        else:
            try:
                RETRIEVAL[key] = float(raw)
            except ValueError:
                bad.append(kv)
    return bad


def _retrieval_env() -> None:
    """AURORA_RETRIEVAL применяется один раз на процесс, при первой выборке."""
    global _RETRIEVAL_ENV_DONE
    if not _RETRIEVAL_ENV_DONE:
        _RETRIEVAL_ENV_DONE = True
        bad = configure_retrieval(os.environ.get("AURORA_RETRIEVAL", ""))
        if bad:
            # Переключатель, который не сработал, выглядит как применившийся — молчать о
            # таком нельзя. В отличие от флага, прогон не останавливаем: переменная могла
            # прийти из чужого профиля, а выборка обязана работать.
            print(f"ctx_pack: AURORA_RETRIEVAL — неизвестные ключи: {', '.join(bad)} "
                  f"(есть: {', '.join(RETRIEVAL)})", file=sys.stderr)


_GRAPH: dict = {"key": None, "back": {}, "rank": {}}
_BASE_GRAPH: dict = {"mtime": None, "typed": {}, "theme": {}, "members": {}}


def _base_graph() -> tuple:
    """(связи из источников {карточка: [карточки]}, {карточка: тема}, {тема: [карточки]}).

    Читается готовый граф базы (`meta/graph.json`, его пишет `kb:graph-export`): связи
    с типом — те, что не «упоминает» и не «связана», то есть найденные в источниках.
    Нет файла — пусто, и выборка работает как без графа.
    """
    from project_storage import path as storage_path
    path = os.path.abspath(storage_path(os.path.dirname(ROOT) or ".", "graph.json"))
    try:
        mtime = os.path.getmtime(path)
    except OSError:
        return {}, {}, {}
    if _BASE_GRAPH.get("path") == path and _BASE_GRAPH["mtime"] == mtime:
        return _BASE_GRAPH["typed"], _BASE_GRAPH["theme"], _BASE_GRAPH["members"]
    try:
        data = json.load(open(path, encoding="utf-8"))
    except (OSError, ValueError):
        return {}, {}, {}
    typed: dict = {}
    for e in data.get("edges") or []:
        if e.get("rel") in ("упоминает", "связана"):
            continue
        typed.setdefault(e["from"], []).append(e["to"])
        typed.setdefault(e["to"], []).append(e["from"])
    theme = {n["id"]: n.get("group") for n in data.get("nodes") or []
             if n.get("group") is not None}
    members: dict = {}
    for name, g in theme.items():
        members.setdefault(g, []).append(name)
    _BASE_GRAPH.update(path=path, mtime=mtime, typed=typed, theme=theme, members=members)
    return typed, theme, members


def _graph(cards: dict) -> tuple:
    """(входящие {цель: [источники]}, pagerank {имя: 0..1}) по уже прочитанным карточкам.

    Граф считается из того же обзора базы, который использует выборка, — диск
    перечитывать нельзя: сборка контекста делает десятки поисков за один вопрос.
    Рёбра — wiki-ссылки тела и поле `related:`: это одна и та же связь, записанная
    руками и движком соответственно; считать только первую значит видеть половину графа.
    Ключ кеша включает вес pagerank: при смене варианта замера граф пересчитывается.
    """
    key = (len(cards), sum(len(c.text) for c in cards.values()),
           round(RETRIEVAL["pagerank"], 4))
    if _GRAPH["key"] == key:
        return _GRAPH["back"], _GRAPH["rank"]
    edges = {}
    for name, c in cards.items():
        edges[name] = {t for t in link_targets(c.text) + related_targets(c.text)
                       if t in cards and t != name}
    back: dict = {}
    for src, outs in edges.items():
        for t in outs:
            back.setdefault(t, []).append(src)
    rank = _pagerank(sorted(cards), edges) if RETRIEVAL["pagerank"] > 0 else {}
    _GRAPH.update(key=key, back=back, rank=rank)
    return back, rank


def _pagerank(names: list, edges: dict, damping: float = 0.85, iters: int = 30) -> dict:
    """PageRank степенным методом, stdlib. Нормирован к лучшему узлу (0..1).

    Свой, а не из библиотеки: движок без зависимостей, а граф базы (тысячи узлов)
    считается тридцатью проходами по рёбрам за доли секунды. Висячие узлы (без
    исходящих рёбер) раздают вес всем — общей суммой, а не перебором, иначе
    квадрат по числу карточек.
    """
    n = len(names)
    if not n:
        return {}
    pr = {x: 1.0 / n for x in names}
    for _ in range(iters):
        dangling = sum(pr[x] for x in names if not edges.get(x))
        base = (1.0 - damping) / n + damping * dangling / n
        new = {x: base for x in names}
        for src in names:
            outs = edges.get(src)
            if not outs:
                continue
            share = pr[src] / len(outs)
            for t in outs:
                new[t] += damping * share
        pr = new
    top = max(pr.values()) or 1.0
    return {x: v / top for x, v in pr.items()}







class Card(BaseCard):
    """Карточка в паке: общая шапка из aurora_common плюс то, что нужно ретриву."""

    def __init__(self, path: str, text: str):
        super().__init__(path, text, ROOT)
        self.title = self.fm.get("title", self.stem)
        self.aliases = card_aliases(text)
        self.applies_to = [x.strip().strip('"[]') for x in self.fm.get("applies_to", "").split(",")
                           if x.strip()]
        self.summary = (self.fm.get("summary") or "").strip().strip('"')

    @property
    def expired(self) -> bool:
        rb = (self.fm.get("review_by") or "").strip()
        return bool(rb and rb < TODAY and self.status in TRUSTED)

    def header(self) -> str:
        """Шапка доверия — одна на все пакеты (`aurora_common.trust_header`); у Decision
        Record она по состоянию решения, и тоже общая с `spec_pack`."""
        return trust_header(self.fm, self.section, self.text)


def first_sentence(text: str) -> str:
    """Первая содержательная строка тела — заменитель `summary`, пока его нет.

    Заголовки, цитаты «История изменений» и разметку таблиц пропускаем: в оглавлении
    нужна фраза о сути, а не то, с чего начинается разметка страницы источника.
    """
    for line in body(text).splitlines():
        line = line.strip()
        if (not line or line.startswith(("#", ">", "|", "-", "*", "```", "!["))
                or line.startswith("_")):
            continue
        return " ".join(line.split())[:90]
    return ""


def load_cards() -> dict:
    """{имя файла: Card}. Служебное и архив — не карточки: снятое из базы знанием не служит."""
    cards = {}
    for p in walk_md(ROOT, skip_service=True, skip_archive=True):
        text = read_card_text(p)
        if text is not None:
            cards[os.path.splitext(os.path.basename(p))[0]] = Card(p, text)
    return cards


def threshold() -> int:
    cfg = "aurora.config.yaml"
    if os.path.isfile(cfg):
        m = re.search(r"verified_threshold_pct:\s*(\d+)", open(cfg, encoding="utf-8", errors="ignore").read())
        if m:
            return int(m.group(1))
    return 20


def current_release() -> str:
    if not os.path.isfile(RELEASES):
        return ""
    for line in open(RELEASES, encoding="utf-8", errors="ignore"):
        if "current" in line.lower():
            m = re.search(r"\b(R\d+[\w.\-]*)", line)
            if m:
                return m.group(1)
    return ""


# Слова, которые есть в любом запросе и ничего не отбирают.
STOP = {"и", "в", "во", "не", "на", "с", "со", "как", "что", "по", "для", "из", "за",
        "то", "же", "или", "а", "но", "у", "о", "об", "от", "до", "при", "если", "это",
        "нужно", "надо", "нужна", "нужен", "хочет", "может", "быть", "есть", "после",
        "перед", "чтобы", "когда", "где", "который", "которая", "которые", "его", "её",
        "их", "мы", "он", "она", "они", "я", "ты", "вы", "написать", "сделать"}

# Окончания русских словоформ. Полноценная морфология тянет словарь на мегабайты, а нам
# нужно ровно одно: чтобы «обеспечительного платежа» и «обеспечительный платёж» сошлись
# в одном ключе. Отрезаем хвост от длинного слова — этого хватает, а ошибки отсечения
# бьют одинаково по запросу и по карточке, поэтому пара всё равно сходится.
ENDINGS = ("ованием", "ования", "ованию", "ование", "ами", "ями", "ах", "ях", "ов", "ев",
           "ий", "ый", "ой", "ая", "яя", "ое", "ее", "ые", "ие", "ых", "их", "ому", "ему",
           "ого", "его", "ом", "ем", "ей", "ии", "ия", "ию", "ы", "и", "а", "я", "у", "ю",
           "е", "о", "ь", "й")


@functools.lru_cache(maxsize=1 << 18)
def norm(word: str) -> str:
    """Слово → ключ поиска: регистр, ё/е и словоформа не должны разводить пару.

    Функция чистая, а слов в базе мало: на тысяче карточек `words` звал её два с половиной
    миллиона раз для нескольких десятков тысяч разных слов, и перебор окончаний съедал три
    четверти времени сборки пака (живой замер: 17 с на вопрос «Спросить»). Результат помнится.
    """
    w = word.lower().replace("ё", "е")
    if len(w) > 5:
        for end in ENDINGS:
            if w.endswith(end) and len(w) - len(end) >= 4:
                return w[:-len(end)]
    return w


# Идентификатор вида «AC-4.4.3», «US-4.7.2», «ALG-3.14», «CP-3.2.10»: буквы, дефис, число
# с точками. Как слово он рвался на «ac-4» (точка не входила в слово, хвосты из одной
# цифры отбрасывались), и «AC-4.4.3» не отличался от «AC-4.4.30». Теперь это единый
# токен — плюс вариант без префикса («4.4.3»), чтобы находить и «пункт 4.4.3»; голый
# номер из трёх и более частей («4.4.3») тоже токен, из двух («1.5») — нет: это дробь. Число
# без точки («AC-4») идентификатором не считается: оно и раньше было целым словом.
# Справа — не продолжение номера: «AC-4.4.30» не должен давать «AC-4.4», а «AC-4.4.3_Фильтр»
# (имя с подчёркиванием) остаётся номером: после него не буква и не цифра, «_» не мешает.
# Слева — не середина числа («1.»): иначе длинная цепочка «1.1.1…x» перебирается с каждой
# точки заново, и разбор растёт квадратично.
ID_RE = re.compile(r"(?<![^\W_])(?<!\d\.)([^\W\d_]{1,10}-\d+(?:\.\d+)+|\d+(?:\.\d+){2,})"
                   r"(?![^\W_])(?!\.\d)-?", re.U)


# Поля карточки, в которых лежит собственный номер (как в spec_pack.resolve), и добавка
# к весу, когда номер из запроса совпал с номером в имени/заголовке/этих полях.
ID_FIELDS = ("req_id", "spec_id", "q_id", "key")
ID_BONUS = 20


def is_id(token: str) -> bool:
    """Токен — идентификатор с точкой или его вариант без префикса («ac-4.4.3», «4.4.3»)."""
    return "." in token and bool(re.fullmatch(r"(?:[^\W\d_]{1,10}-)?\d+(?:\.\d+)+", token, re.U))


def _id_tokens(found: str) -> tuple:
    """Найденный номер → его токены: целиком и без префикса (у голого номера один).

    У голого составного номера («01.09.2026», «1.100.32», IP) добавляются ещё и числа длиной от
    трёх знаков — год даты, число версии: до единого токена такой номер раскладывался по
    точкам, и запрос «2026» находил карточку с «до 01.09.2026». Короткие части («4», «32»)
    отбрасываются, как и раньше, так что на номера вида «4.4.3» и «AC-4.4.30» это не влияет.
    """
    bare = found.split("-", 1)[1] if "-" in found else found
    if bare != found:
        return (found, bare)
    return (found, *(p for p in found.split(".") if len(p) >= 3))


def ids(text: str) -> list:
    """Идентификаторы из текста: целиком («ac-4.4.3») и без префикса («4.4.3»)."""
    out = []
    for m in ID_RE.finditer(text.lower().replace("ё", "е")):
        out.extend(_id_tokens(m.group(1)))
    return out


# Номер, записанный с пробелом, подчёркиванием или точкой вместо дефиса: «AC 4.4.3 Фильтр»,
# «AC_4.5.1_Экспорт». Репозиторий разделитель не различает (kb_graph, jira_status), а запрос
# «AC-4.4.3» вырезает голый номер, так что без этой формы такая карточка не находится.
LOOSE_ID_RE = re.compile(r"(?<![^\W_])([^\W\d_]{2,10})[ _.](\d+(?:\.\d+)+)(?![^\W_])(?!\.\d)", re.U)


def loose_ids(text: str) -> list:
    """Номера «PREF n.n.n» / «PREF_n.n.n» в виде «pref-n.n.n». Префикс — только из заглавных
    букв исходного текста, иначе «пункт 4.7.2» получил бы ложный префикс «пункт»."""
    return [f"{m.group(1)}-{m.group(2)}".lower().replace("ё", "е")
            for m in LOOSE_ID_RE.finditer(text) if m.group(1).isupper()]


@functools.lru_cache(maxsize=20000)
def _words_cached(text: str) -> list:
    """Слова длиннее двух букв, приведённые к ключу поиска, без стоп-слов.

    Идентификаторы с точкой («AC-4.4.3») идут целыми токенами на своём месте в тексте.
    Чистая функция от текста, поэтому разбор кешируется на один процесс: один и тот же
    текст карточки нужен и measure_rarity, и _word_profile, и повторному score.
    """
    low = text.lower().replace("ё", "е")
    out, pos = [], 0
    for m in list(ID_RE.finditer(low)) + [None]:
        gap = low[pos:m.start()] if m else low[pos:]
        for raw in re.findall(r"[\w\-]+", gap, re.U):
            if len(raw) < 3 or raw in STOP:
                continue
            out.append(norm(raw))
        if m is None:
            break
        out.extend(_id_tokens(m.group(1)))
        pos = m.end()
    return out


def words(text: str) -> list:
    """Копия разбора из кеша: вызывающий вправе менять свой список."""
    return list(_words_cached(text))


def query_words(topic: str) -> list:
    """Слова запроса для оценки: номер с префиксом не тянет за собой чужой префикс.

    `words()` даёт у «AC-4.7.2» и «4.7.2», чтобы «пункт 4.7.2» находил «AC-4.7.2». Но когда
    в запросе номер назван с префиксом, вариант без него совпал бы и с «US-4.7.2» — чужим
    документом с тем же номером. Поэтому в запросе вариант без префикса оставляем, только
    если префиксной формы того же номера рядом нет.
    """
    ask = words(topic)
    full = {t.split("-", 1)[1] for t in ask if is_id(t) and "-" in t}
    return [t for t in ask if not (is_id(t) and "-" not in t and t in full)]


# Расширение запроса расшифровками из словаря проекта здесь ПРОБОВАЛОСЬ и отвергнуто по
# замеру: на эталонных вопросах R@5 упал с 0.909 до 0.545. Причина видна в промахах —
# расшифровка имени проекта (имя проекта → его расшифровка) есть в
# половине карточек, и одна и та же карточка вставала первой почти на каждый вопрос.
# Идея не безнадёжна, но подставлять расшифровку в текст запроса нельзя: она должна
# считаться синонимом СЛОВА с меньшим весом, а не дописываться как ещё один вопрос.


def semantic(topic: str, limit: int) -> dict:
    """{имя карточки: близость} по смыслу. Пусто — индекса нет, и это нормально.

    Слова находят то, что человек назвал; вектора — то, что он имел в виду. Вместе они
    работают лучше, чем поодиночке, поэтому это не замена словам, а добавка к ним.
    Индекса нет, сеть недоступна, модель сменилась — пак просто собирается по словам.
    """
    try:
        import agent_core as AG
        import kb_embed as E
        cfg = AG.config()
        if not E.endpoints(cfg):
            return {}
        return {name: sim for name, sim in E.search(topic, cfg, cfg["embed"]["model"], limit)}
    except Exception:            # noqa: BLE001 — выборка не имеет права падать из-за сети
        return {}


def rerank_config(enabled: bool | None = None, blend: float | None = None) -> dict:
    """Настройка реранкера: из конфига кита, поверх — выбор на один вопрос.

    `enabled=None` означает «как в настройке моделей». Явный `--rerank` включает
    измеренное смешивание 70/30, `--no-rerank` выключает его на этот запрос.
    """
    try:
        import agent_core as AG
        rr = dict(AG.config().get("rerank") or {})
    except Exception:            # noqa: BLE001 — без настройки остаётся словесный поиск
        rr = {}
    if enabled is not None:
        rr["enabled"] = bool(enabled)
        rr["blend"] = 0.3 if enabled else 0.0
    if blend is not None:
        rr["blend"] = float(blend)
        if enabled is None:
            rr["enabled"] = True
    return rr


RARITY: dict = {}          # {слово: во скольких карточках встречается}
# Инвертированный индекс «слово → номера карточек». `measure_rarity` и так обходит все
# слова всех карточек; строить рядом ещё и обратный указатель почти ничего не стоит, а
# `fuse` получает ровно тех кандидатов, у кого есть хоть одно слово запроса, вместо
# разбора всей базы на каждый вызов. Первый `fuse` на 2661 карточке стоил 2,18 с именно
# потому, что звал `score` (и разбор тела) для всех, хотя совпадение есть у сотен.
POSTINGS: dict = {}        # {слово: {номер карточки}}
_POSTINGS_FOR: dict | None = None   # словарь, для которого построен индекс (тождество)
_TABLES: tuple = (RARITY, POSTINGS, _POSTINGS_FOR)   # снимок: читается одной операцией
LAST_FUSE = {"scanned": 0, "total": 0}


def measure_rarity(cards: dict) -> None:
    """Во скольких карточках встречается каждое слово. Считается один раз на выборку.

    Без этого «статус» весит столько же, сколько «ЭСФ», хотя первое есть на каждой
    второй карточке, а второе выделяет одну. Частое слово почти не сужает поиск — значит
    и вес его должен быть меньше. Это обычный IDF, только считается по базе, которая уже
    прочитана, и потому ничего не стоит.

    Заодно здесь строится инвертированный индекс для `fuse`: обход тот же, а второй
    проход по базе на каждый запрос больше не нужен. Оба словаря собираются локально и
    подменяются целиком: `fuse` в другом потоке держит снимок и не увидит полупустую
    таблицу, пока идёт пересборка.
    """
    global RARITY, POSTINGS, _POSTINGS_FOR, _TABLES
    rarity = {"__total__": max(1, len(cards))}
    postings: dict = {}
    for i, c in enumerate(cards.values()):
        # Частоты — по прежним полям: вес слова не должен меняться от того, что мы
        # завели указатель. А сам указатель обязан покрывать ВСЁ, чем пользуется
        # `score`: имя и заголовок с разжатыми дефисами, номера (`ids`, `loose_ids`),
        # поля-ключи, алиасы, теги и тело. Раньше здесь были только `words()`, и
        # карточка, найденная по «AC 4.4.3» из `loose_ids`, в указатель не попадала.
        seen_words = set(words(c.stem) + words(c.title) + words(c.summary) + words(c.text))
        extra = set(ids(c.stem)) | set(ids(c.title))
        extra |= set(loose_ids(c.stem)) | set(loose_ids(c.title))
        for key in ID_FIELDS:
            raw = str((getattr(c, "fm", None) or {}).get(key) or "")
            extra |= set(ids(raw)) | set(loose_ids(raw))
        alias = {w for a in c.aliases for w in words(a)}
        alias |= {t for a in c.aliases for t in ids(a) + loose_ids(a)}
        tag = set(words(c.tags))
        # Имя и заголовок `_word_profile` разжимает по дефисам: «AC-4.4.1-Просмотр-
        # реестра-Заявок» находит запрос «просмотр реестра». В весе слова эти формы
        # не участвуют (частоты остаются прежними), но в указателе они обязаны быть.
        spread = (set(words(c.stem.replace("-", " ").replace("_", " ")))
                  | set(words(c.title.replace("-", " ").replace("_", " "))))
        for w in seen_words:
            rarity[w] = rarity.get(w, 0) + 1
        for w in seen_words | spread | extra | alias | tag:
            postings.setdefault(w, set()).add(i)
    RARITY, POSTINGS, _POSTINGS_FOR = rarity, postings, cards
    _TABLES = (rarity, postings, cards)


def _candidate_ids(cards: dict, ask: list, postings: dict | None = None,
                   posted_for: dict | None = None) -> list | None:
    """Номера карточек, где есть хоть одно слово запроса. None — индекса нет.

    `score` не может быть больше нуля без совпадения хотя бы одного слова: всё
    остальное — премии за согласие и точный номер. Значит, карточки вне объединения
    указателей дают ноль и в слияние не попадают. Порядок и веса не меняются,
    меняется только перебор: сотни вместо тысяч.

    `postings`/`posted_for` — снимок, снятый вызывающим: пересборка индекса в другом
    потоке не должна подменить таблицу посреди одного запроса.
    """
    table = POSTINGS if postings is None else postings
    owner = _POSTINGS_FOR if posted_for is None else posted_for
    if owner is not cards or not table:
        return None
    ids: set = set()
    for w in ask:
        ids.update(table.get(w, ()))
    return sorted(ids)


def weight(word: str, rarity: dict | None = None) -> float:
    """Множитель слова: редкое весит до двух раз больше частого, частое — вдвое меньше.

    Границы намеренно узкие. Полный IDF даёт разброс в десятки раз, и тогда одна опечатка
    в запросе (слово, которого нет в базе) перевешивает всё остальное.

    `rarity` — снимок таблицы на время одного `fuse`: пересборка индекса в другом потоке
    подменяет глобальную таблицу целиком, но уже начатый запрос считает по своей.
    """
    table = RARITY if rarity is None else rarity
    total = table.get("__total__", 0)
    if not total:
        return 1.0
    seen = table.get(word, 0)
    if not seen:
        return 1.0          # слова нет в базе: судить не по чему, вес обычный
    share = seen / total
    if share > 0.30:
        return 0.5          # каждая третья карточка — слово почти ничего не сужает
    if share > 0.10:
        return 0.8
    if share < 0.01:
        return 2.0          # реже одной карточки из ста — это имя, код или термин
    return 1.2


def _word_profile(card: "Card") -> tuple:
    """(заголовок, суть, алиасы, теги, {слово тела: число}, номера алиасов) — разбор по словам.

    Токенизация тела — самая дорогая часть score(), а бенчмарк и агентские прогоны
    спрашивают выборку пачками по одному обзору базы. Кешируем разбор на объекте
    карточки; от перезаписи текста страхует отпечаток (длина + crc32): карточки
    движок не правит по месту, но кеш, который не видит замену, — это ловушка.

    Словарь частот тела собирается один раз на карточку и живёт в кеше профиля: на
    повторных запросах это дешевле, чем пересчитывать вхождения по списку.
    """
    import zlib
    stamp = (len(card.text), zlib.crc32(card.text.encode("utf-8", errors="ignore")))
    prof = getattr(card, "_wp", None)
    if prof is not None and prof[0] == stamp:
        return prof[1]
    # Имя карточки — не текст, а склейка слов дефисами: «AC-4.4.1-Просмотр-реестра-Заявок»
    # это одно слово для `words()` и ноль совпадений для запроса «просмотр реестра».
    # Поэтому имя перед разбором разжимаем, а тело — нет: в прозе «бизнес-процесс» это
    # один термин, и рвать его значило бы находить его по слову «процесс».
    head = set(words(card.stem.replace("-", " ").replace("_", " "))
               + words(card.title.replace("-", " ").replace("_", " ")))
    # Разжатие имени убило бы номер («AC-4.4.3» → «ac 4 4 3»), поэтому идентификаторы
    # берём из имени, заголовка и полей-ключей отдельно, до разжатия.
    head.update(ids(card.stem))
    head.update(ids(card.title))
    head.update(loose_ids(card.stem))
    head.update(loose_ids(card.title))
    for key in ID_FIELDS:
        # getattr: разбор принимает и «утиные» карточки без fm (тесты, внешние вызовы)
        raw = str((getattr(card, "fm", None) or {}).get(key) or "")
        head.update(ids(raw))
        head.update(loose_ids(raw))
    brief = set(words(card.summary))
    alias = {w for a in card.aliases for w in words(a)}
    alias_ids = {t for a in card.aliases for t in ids(a) + loose_ids(a)}
    alias.update(alias_ids)
    tag = set(words(card.tags))
    seen: dict = {}
    for w in words(card.text):
        seen[w] = seen.get(w, 0) + 1
    prof = (stamp, (head, brief, alias, tag, seen, alias_ids))
    card._wp = prof
    return prof[1]


def _has_exact_id(card: "Card", ask: list) -> bool:
    """Номер из запроса стоит в имени, заголовке, поле-ключе или алиасах карточки."""
    head, _b, _a, _t, _s, alias_ids = _word_profile(card)
    return any(is_id(w) and (w in head or w in alias_ids) for w in ask)


def score(card: Card, topic: str, close: dict | None = None,
          ask: list | None = None, rarity: dict | None = None) -> int:
    """Насколько карточка отвечает теме: заголовок > алиас > теги > тело.

    Считаем по СЛОВАМ, а не по фразе целиком. Пока сравнивалась вся строка, живой
    запрос аналитика («вернуть обеспечительный платёж после аннулирования») не совпадал
    ни с чем и пак собирался из трёх случайных карточек: фраза целиком не встречается
    в базе никогда, а слова из неё — на каждой второй странице.
    """
    # `ask` — запрос, уже разобранный на слова. Выборка сверяет ОДИН запрос со всеми
    # карточками базы, и разбирать его заново на каждой — это 1808 одинаковых разборов
    # на поиск: половина процессорного времени подбора кандидатов на живой базе.
    ask = query_words(topic) if ask is None else ask
    if not ask:
        return 0
    # Одна фраза о сути весит почти как заголовок: она написана про смысл карточки,
    # а не про то, как её назвали в источнике.
    head, brief, alias, tag, seen, alias_ids = _word_profile(card)

    # Нормировка вклада тела на длину карточки (как в BM25) здесь ПРОБОВАЛАСЬ и
    # отвергнута по замеру: на эталонных вопросах R@1 и R@5 не сдвинулись вовсе, а MRR
    # просел с 0.665 до 0.648. Тела карточек в базе близки по длине — штрафовать нечего,
    # и правило только перетасовывает середину выдачи.
    s, hits = 0.0, 0
    for w in ask:
        got, part = False, 0.0
        if w in head:
            part += 10; got = True
            if is_id(w):
                part += ID_BONUS    # точное совпадение номера: карточка про него и есть
        if w in brief:
            part += 8; got = True
        if w in alias:
            part += 6; got = True
            if is_id(w) and w in alias_ids:
                part += ID_BONUS    # карточку знают под этим номером: он в её алиасах
        if w in tag:
            part += 3; got = True
        if w in seen:
            part += min(seen[w], 4); got = True
        # Редкое слово сужает поиск сильнее частого — значит и весит больше.
        s += part * weight(w, rarity)
        hits += got
    # Совпало всё, что спрашивали, — карточка про это, а не «упомянула слово».
    if hits == len(ask):
        s += 8
    elif hits * 2 < len(ask):
        s = s / 2           # половину запроса не нашли — это скорее шум
    # Близость по смыслу добавляется к словам, а не заменяет их: ниже 0.35 совпадение
    # случайно, выше — весит примерно как попадание в заголовок.
    if close:
        sim = close.get(card.stem, 0.0)
        if sim > 0.35:
            s += int((sim - 0.35) * 60)
    return int(s)

# Насколько близость по смыслу считается совпадением. Ниже — случайность.
SEM_FLOOR = 0.35
HIDDEN_TOP = 10         # среди скольких лучших кандидатов искать скрытых фильтром доверия
# Премия за согласие двух способов: они сошлись — карточка вернее, но премия мала,
# иначе находка одного способа снова тонула бы под парами середняков.
AGREE = 0.15


def fuse(cards: dict, topic: str, close: dict | None = None,
         limit: int = 40, rerank: dict | None = None) -> list:
    """[(вес, карточка)] — слова и смысл, приведённые к одной шкале.

    Гибрид складывал очки: к словам добавлялась премия за близость, не больше тридцати
    трёх пунктов, при том что слова набирают сотни. Премия тонула, и вектора фактически
    не участвовали. Живой промах: по запросу «разработка и тестирование: КПП» карточка
    «КПП» не попадала в первую десятку — слова «разработка» и «тестирование» вытягивали
    чужие карточки, где они встречаются в теле, а короткое имя из трёх букв столько
    очков набрать не может. Вектора ставили её первой, и это ничего не меняло.

    Складывать очки двух разных счётов нельзя: они несравнимы. Приводим КАЖДЫЙ к доле от
    своего лучшего — тогда «первый по словам» и «первый по смыслу» весят одинаково — и
    берём СИЛЬНЕЙШИЙ сигнал, а за согласие даём небольшую премию. Так карточка, которую
    уверенно нашёл один способ, доходит до списка, даже если второй её не увидел вовсе.

    Чистый RRF (сумма `1/(K + место)`) здесь замерен и отвергнут: он выбрасывает
    величину совпадения, и карточка, уверенно найденная одним способом, разбавляется
    парой середняков, которых оба нашли посредственно. На пробе из сорока запросов он
    терял две карточки из сорока, эта шкала — ни одной.
    """
    if close is None:
        close = semantic(topic, limit)
    lex = {}
    best = 0
    ask = query_words(topic)
    # Один запрос — один снимок: пересборка индекса в другом потоке подменяет globals
    # целиком, и начатый запрос не должен увидеть половину новой таблицы.
    rarity, postings, posted_for = _TABLES
    order = list(cards.values())
    ids = _candidate_ids(cards, ask, postings, posted_for)
    # Индекс есть — сверяем только карточки с хотя бы одним словом запроса. Карточка без
    # совпадения всё равно получает ноль и в слияние не входит, поэтому выдача та же.
    pool = ([order[i] for i in ids] if ids is not None else order)
    LAST_FUSE.update(scanned=len(pool), total=len(order))
    for c in pool:
        w = score(c, topic, ask=ask, rarity=rarity)
        if w > 0:
            lex[c.stem] = w
            best = max(best, w)
    got, at = {}, {}
    for name, w in lex.items():
        got[name] = w / best if best else 0.0
        at[name] = cards[name]
    # Близость нормируется по СВОЕМУ лучшему, а не по абсолютному порогу: косинусные
    # значения лежат в узкой полосе, и «первый по смыслу» с близостью 0.42 получал бы
    # десятую долю там, где «первый по словам» получает единицу. Так вектора снова
    # оказывались тише слов — ровно та болезнь, которую чиним.
    top_sim = max((v for v in (close or {}).values() if v > SEM_FLOOR), default=0.0)
    for name, sim in (close or {}).items():
        card = cards.get(name)
        if card is None or sim <= SEM_FLOOR or not top_sim:
            continue
        sem = sim / top_sim
        was = got.get(name, 0.0)
        got[name] = max(was, sem) + AGREE * min(was, sem)
        at[name] = card
    _retrieval_env()
    if RETRIEVAL["pagerank"] > 0:
        # Центральность узла — мультипликативный буст К РЕЛЕВАНТНЫМ, а не третий
        # сигнал в max(): сигнал не зависит от запроса, и аддитивный вес вытаскивал бы
        # хабы (MOC, словари) в выдачу по любой теме. Карточка без совпадения по
        # запросу остаётся с нулём — граф только переставляет найденное.
        _back, rank = _graph(cards)
        w = RETRIEVAL["pagerank"]
        for name in list(got):
            got[name] *= 1.0 + w * rank.get(name, 0.0)
    # Точный номер имеет высший приоритет и в слиянии: лексический лидер и лучший по смыслу
    # оба нормированы в 1.0, и без этого сосед с близким смыслом делил бы место с карточкой
    # про запрошенный номер (а то и обгонял её по имени или центральности). Порядок между
    # самими «точными» сохраняется, у остальных веса не меняются.
    exact = {n for n in got if _has_exact_id(at[n], ask)}
    if exact and len(exact) < len(got):
        other = max(w for n, w in got.items() if n not in exact)
        for n in exact:
            if got[n] <= other:
                got[n] = other + 1e-6 * max(got[n], 1e-3)
    ordered = sorted(((w, at[n]) for n, w in got.items()),
                     key=lambda x: (-x[0], x[1].stem))
    # Реранкер переставляет верх выдачи по паре «запрос — текст карточки». Он видит
    # только top-40: переранжировать всю базу значит заплатить за то, что и так
    # отсеяно. Ошибка или отсутствие ручки — прежний порядок, не отказ поиска.
    if rerank and rerank.get("enabled", True) and len(ordered) > 1:
        try:
            import kb_embed as E
            top = ordered[:40]
            docs = [(c.stem, "\n".join(x for x in (c.title, c.summary, c.text[:1600]) if x))
                    for _w, c in top]
            rows = E.rerank(topic, docs, {"rerank": rerank}, limit=40)
            if rows:
                by = {c.stem: c for _w, c in top}
                blend = rerank.get("blend")
                if isinstance(blend, (int, float)) and 0 < blend < 1:
                    # Не заменять сильный лексический сигнал целиком: смешиваем
                    # нормированный старый вес и нормированный счёт реранкера.
                    base_max = max((w for w, _c in top), default=0.0) or 1.0
                    rer_max = max((s for n, s in rows if n in by), default=0.0) or 1.0
                    mixed = [((1 - blend) * next(w for w, c in top if c.stem == name) / base_max
                              + blend * score / rer_max, by[name])
                             for name, score in rows if name in by]
                    shown = {c.stem for _w, c in mixed}
                    mixed += [((1 - blend) * w / base_max, c) for w, c in top
                              if c.stem not in shown]
                    ordered = (sorted(mixed, key=lambda x: (-x[0], x[1].stem))
                               + ordered[40:])
                else:
                    moved = [(score, by[name]) for name, score in rows if name in by]
                    shown = {c.stem for _s, c in moved}
                    ordered = (moved + [(w, c) for w, c in top if c.stem not in shown]
                               + ordered[40:])
        except Exception:                                      # noqa: BLE001
            pass
    return ordered

# Вопросительные и служебные слова: они есть в любом вопросе и не говорят, о чём он, так
# что «не найдено» о них — шум, а не признак отсутствия знания.
QWORDS = {norm(w) for w in (
    "какой", "какая", "какое", "какие", "каков", "какова", "каким", "какую", "какого",
    "сколько", "почему", "зачем", "куда", "откуда", "кто", "кому", "чем", "расскажи",
    "объясни", "опиши", "покажи", "подскажи", "скажи",
    # шаблоны «что такое X», «что значит X», «что можно…»: в базе их нет, и это не пробел
    "такое", "такой", "такая", "такие", "значит", "означает", "можно", "представляет")}
ASK_MAX_TERMS = 12      # длиннее — это постановка задачи, а не вопрос: уверенность не считаем


def _surface(topic: str, key: str) -> str:
    """Слово запроса в том написании, в каком его набрал человек (регистр и «ё» целы)."""
    for raw in re.findall(r"[\w\-.]+", topic, re.U):
        raw = raw.strip(".")
        if raw and (norm(raw) == key or raw.lower().replace("ё", "е") == key):
            return raw
    return key


def confidence(seeds: list, topic: str, close: dict | None = None) -> dict | None:
    """Абсолютная уверенность выдачи по лучшим карточкам, прошедшим фильтр доверия.

    `fuse` приводит вес к доле от лучшего в запросе, и верхняя карточка любого вопроса весит
    ≈1,0, найди она хоть одно общее слово. Здесь считается другое — ненормированное:
      cover    доля слов вопроса (с весом по редкости), найденных в этих карточках вместе
      missing  слова вопроса, которых в них нет; absent — которых нет в базе вообще
      level    high / weak / none (см. RETRIEVAL «weak» и «abstain»)
    «none» — только когда не сошлись ни слова, ни смысл (`close` выше SEM_FLOOR), ни точный
    номер; без индекса смысла опираться остаётся на слова. Не вопрос (пусто или длиннее
    ASK_MAX_TERMS слов) — None: постановку задачи по доле слов не судим.
    """
    terms = [w for w in dict.fromkeys(query_words(topic)) if w not in QWORDS]
    if not terms or len(terms) > ASK_MAX_TERMS or not seeds:
        return None
    have, starts = set(), set()
    for c in seeds:
        head, brief, alias, tag, seen, _ids = _word_profile(c)
        have |= {w for w in terms if w in head or w in brief or w in alias or w in tag
                 or w in seen}
        starts |= {v[:5] for v in (*head, *brief, *alias, *tag, *seen) if len(v) >= 5}
    # Другая форма слова («установить» против «установка») находит карточку только вполовину:
    # общее начало из пяти знаков у слова запроса и слова этих карточек. Целого балла не даём —
    # это не то же слово, — но и «не найдено» не пишем: ответ в карточке есть.
    near = {w for w in terms if w not in have and len(w) >= 6 and w[:5] in starts
            and not re.search(r"[\d.]", w)}
    total = sum(weight(w) for w in terms)
    cover = ((sum(weight(w) for w in have) + 0.5 * sum(weight(w) for w in near)) / total
             if total else 1.0)
    missing = [w for w in terms if w not in have and w not in near]
    absent = [w for w in missing if not RARITY.get(w, 0)]
    exact = any(_has_exact_id(c, terms) for c in seeds)
    sem = any((close or {}).get(c.stem, 0.0) > SEM_FLOOR for c in seeds)
    weak_at, abstain_at = float(RETRIEVAL["weak"]), float(RETRIEVAL["abstain"])
    # Отказ и пометка независимы: `abstain=0` выключает отказ, `weak=0` — пометку, но не
    # наоборот (раньше при weak=0 условие порога было всегда истинным и глушило отказ).
    if exact:
        level = "high"
    elif abstain_at and cover < abstain_at and not sem:
        level = "none"
    elif cover >= weak_at:
        level = "high"
    else:
        level = "weak"
    # Слова, которых нет в базе вовсе (имя, код, номер, новый термин), — «одно общее слово» не
    # повод считать вопрос отвеченным: уверенность выше слабой не бывает. Другая форма слова
    # («установить» против «установка») сюда не попадает сама: она в `near`, если в найденных
    # карточках есть слово с тем же началом из пяти знаков. Общее начало с любым словом
    # базы формой не считаем: четыре знака для русского — не словоформа («отпуск» и
    # «отпущено», «квартира» и «квартал»), и чем больше база, тем чаще коллизия.
    if level == "high" and weak_at and absent:
        level = "weak"
    return {"level": level, "cover": round(cover, 2), "terms": len(terms),
            "missing": [_surface(topic, w) for w in missing],
            "absent": [_surface(topic, w) for w in absent]}


def trust_hidden(c: "Card") -> bool:
    """Карточку скрыл фильтр доверия (а не заготовка и не состояние решения).

    Decision Record скрывает его состояние (отклонённое и заменённое видны только в `ask`),
    это не «недоверенное знание»: имя такого решения в паке `generate` не появляется.
    Замещённая (`deprecated`) карточка — история, а не непроверенное знание: её видно только
    в `ask`, режим `evaluate` её тоже не пропускает, и совет «повторите в evaluate» был бы
    невыполним."""
    return (not is_placeholder(c.fm, c.text) and not is_decision(c)
            and c.status != "deprecated")


def collect(cards: dict, topic: str, statuses: set, bootstrap: bool,
            release: str, max_cards: int, close: dict | None = None,
            mode: str = "", info: dict | None = None,
            rerank: dict | None = None) -> tuple:
    """Seed по теме → один переход по ссылкам. → (карточки, исключено по релизу, соседи).

    «Соседи» — имена карточек, вошедших переходом, а не совпадением с запросом: при
    свёрнутом режиме (`neighbor_full=0`) они попадают в пак сутью, а не телом.

    `info` (если передан) наполняется диагностикой, которая не меняет выбор: `hidden` —
    карточки среди десяти лучших по запросу, которых фильтр доверия не пропустил (имя и
    статус; тело в пак не идёт), `released` — отсеянные релизом, `replaced` — замещённые
    (`deprecated`; их показывает только `ask`), `confidence` — оценка `confidence()` по принятым карточкам.
    """
    _retrieval_env()

    def allowed(c: Card) -> bool:
        # Заготовка проходит приёмку (утверждений в ней нет — не верить нечему), но в
        # контексте она пустое место: имя без содержания только съедает бюджет пака.
        if mode in MEETING_RULE:
            return mode_allows(c, mode, bootstrap)
        if is_placeholder(c.fm, c.text):
            return False
        if mode in DECISION_STATUSES and is_decision(c):
            return c.status in DECISION_STATUSES[mode]
        if is_question(c):
            return mode == "evaluate"
        if c.status in statuses:
            return True
        return bootstrap and c.status in ("", "imported", "draft", "in-review")

    if close is None:
        close = semantic(topic, max_cards * 2)      # то же, что `fuse` делал сам при None
    seeds = fuse(cards, topic, close, limit=max_cards * 2, rerank=rerank)
    chosen, seen, dropped = [], set(), []
    hidden, released, replaced, decided = [], [], [], []
    seed_cap = max(1, max_cards - int(RETRIEVAL.get("graph_slots") or 0))
    for rank_no, (_, c) in enumerate(seeds):
        if len(chosen) >= seed_cap:
            break
        if c.stem in seen:
            continue
        if not allowed(c):
            if rank_no < HIDDEN_TOP and mode not in MEETING_RULE:
                if trust_hidden(c):
                    hidden.append(c)
                elif c.status == "deprecated":
                    replaced.append(c)
                elif (is_decision(c) and mode in DECISION_STATUSES
                      and c.status in (DECISION_STATUSES["ask"] | DECISION_STATUSES["evaluate"])):
                    # Решение в другом состоянии (отклонённое, заменённое, предложенное):
                    # режим его не пропустил, но это не «в базе нет». Имя и состояние, без тела.
                    decided.append(c)
            continue
        if release and c.applies_to and release not in c.applies_to:
            dropped.append(c)
            if rank_no < HIDDEN_TOP:
                released.append(c)
            continue
        seen.add(c.stem)
        chosen.append(c)
    if info is not None:
        info["hidden"] = hidden
        info["released"] = released
        info["replaced"] = replaced
        info["decided"] = decided
        info["seeded"] = len(chosen)
        info["confidence"] = confidence(list(chosen[:5]), topic, close)

    # Один переход по связям — так пак получает термины и соседей темы. Источников
    # перехода три, и порядок не случаен: ссылка в теле — авторская и точечная;
    # `related:` — выведена движком и потому шумнее (списки по тридцать имён);
    # входящая — самая широкая. При упоре в max_cards сначала кончатся последние.
    back = _graph(cards)[0] if RETRIEVAL["hop_backlinks"] else {}
    neighbors = set()
    for c in list(chosen):
        ordered = []
        if RETRIEVAL["hop_links"]:
            ordered += link_targets(c.text)
        if RETRIEVAL["hop_related"]:
            ordered += related_targets(c.text)
        if RETRIEVAL["hop_backlinks"]:
            ordered += back.get(c.stem, [])
        for link in ordered:
            if len(chosen) >= max_cards:
                break
            nb = cards.get(link)
            if not nb or nb.stem in seen or not allowed(nb):
                continue
            if release and nb.applies_to and release not in nb.applies_to:
                continue
            seen.add(nb.stem)
            chosen.append(nb)
            neighbors.add(nb.stem)

    # Граф базы: связи из источников и та же тема (по замеру, см. RETRIEVAL).
    if RETRIEVAL["hop_typed"] or RETRIEVAL["hop_theme"]:
        typed, theme, members = _base_graph()
        rank = _graph(cards)[1]
        extra = []
        seeds_only = [c for c in chosen if c.stem not in neighbors]
        if RETRIEVAL["hop_typed"]:
            for c in seeds_only:
                extra += typed.get(c.stem, [])
        if RETRIEVAL["hop_theme"]:
            for c in seeds_only[:3]:
                same = [m for m in members.get(theme.get(c.stem), []) if m != c.stem]
                same.sort(key=lambda m: -rank.get(m, 0))
                extra += same[:int(RETRIEVAL["hop_theme"])]
        for link in extra:
            if len(chosen) >= max_cards:
                break
            nb = cards.get(link)
            if not nb or nb.stem in seen or not allowed(nb):
                continue
            if release and nb.applies_to and release not in nb.applies_to:
                continue
            seen.add(nb.stem)
            chosen.append(nb)
            neighbors.add(nb.stem)

    # справочник аббревиатур — в каждый пак (retrieval.md)
    for c in cards.values():
        if c.section == "Reference" and re.search(r"(?i)аббревиатур|abbrev", c.stem + c.title):
            if c.stem not in seen:
                seen.add(c.stem)
                chosen.insert(0, c)
    return chosen, dropped, neighbors


def jira_state(topic: str, limit: int = JIRA_ROWS) -> list:
    """Задачи зеркала Jira, о которых спрашивают: ключ, название, статус, эпик, дата.

    Статус задачи — не знание, а состояние. В карточке он был бы неправдой на следующий
    день после переноса задачи, поэтому по базе он не распыляется: карточки отвечают на
    «как это устроено», а «докуда дошла разработка» читается из зеркала при сборке пака.

    Без этого база честно отвечала «статуса US-4.7.2 у меня нет» — при том, что задача
    лежала в зеркале рядом, со статусом «Бэклог». Знание было в проекте, но не на пути
    к модели: пак собирается только из карточек.
    """
    mirrors = [m for m in service_dirs("tasktracker") if os.path.isdir(m)]
    if not mirrors:
        return []
    nums = {m.group(1) for m in STORY_NUM.finditer(topic)}
    keys = {m.group(1) for m in ISSUE_KEY.finditer(topic)}
    if not nums and not keys:
        return []
    out = []
    for path in sorted(p for m in mirrors for p in walk_md(m)):
        fm = frontmatter(open(path, encoding="utf-8", errors="ignore").read())
        unq = lambda v: (v or "").strip().strip('"\'')          # noqa: E731
        key, title = unq(fm.get("key")), unq(fm.get("title"))
        if not key:
            continue
        hit = key in keys or any(n in {x.group(1) for x in STORY_NUM.finditer(title)}
                                 for n in nums)
        if not hit:
            continue
        out.append({"key": key, "title": title, "status": unq(fm.get("status")) or "—",
                    "type": unq(fm.get("type")) or "—",
                    "epic": unq(fm.get("epic_title")) or "—",
                    "updated": (unq(fm.get("updated")) or "—")[:10]})
    return out[:limit]


def jira_block(rows: list) -> list:
    """Таблица состояния задач в пак. Отдельным разделом — чтобы не путать со знанием."""
    if not rows:
        return []
    # Название и эпик — дословный текст Jira, их пишет любой автор задачи: таблица целиком
    # идёт как данные в ограждении (BL-SEC-06), заголовок и пометка под ней — наши.
    table = ["| Задача | Название | Тип | Статус | Эпик | Обновлена |", "|---|---|---|---|---|---|"]
    for r in rows:
        table.append(f"| {r['key']} | {r['title'][:70]} | {r['type']} | **{r['status']}** "
                     f"| {r['epic'][:40]} | {r['updated']} |")
    out = ["## Состояние разработки (зеркало Jira, не карточки базы)", "",
           untrusted("\n".join(table), "зеркало Jira")]
    out += ["",
            "> Это снимок внешней системы на момент последнего `sync:jira`, а не знание "
            "базы. Ссылайтесь на ключ задачи (PRJ-000), а не на карточку. Задачи нет в "
            "таблице — значит её нет и в зеркале.", ""]
    return out


def render_block(c: "Card", collapsed: bool = False) -> str:
    """Блок карточки в паке. Свёрнутый сосед — шапка доверия и суть, без тела.

    Заголовок блока — ИМЯ КАРТОЧКИ, а не её title: по нему на неё ссылаются
    (`[[имя]]`), и по нему же читающий сопоставляет ссылку с источником. Пока в
    заголовке стоял title, ссылка «[[Заявка-0]]» не сходилась с блоком «## Заявка 0»,
    и всякое настоящее основание выглядело выдумкой.
    """
    # Заголовок блока — только имя карточки: title у карточек из источников — название страницы
    # или задачи, чужой текст (BL-SEC-06). Он идёт первой строкой внутри ограждения; потребители
    # паков берут из заголовка лишь имя до « — ».
    title = f"Название: {c.title}\n\n" if c.title and c.title != c.stem else ""
    if not collapsed:
        text = decision_slice(c.text) if is_decision(c) else body(c.text).strip()
        # Журнал правок движка («тезис пересобран…») к вопросу не относится, а в живой базе занимал
        # 28 % пака (230 из 820 тысяч знаков на сорока карточках) — и модель, отвечавшая, и Момус
        # читали его целиком. Остаётся одна строка с числом записей: что журнал есть, видно.
        text, journal = drop_footer(text)
        if journal:
            text = text.rstrip("\n") + f"\n\n_История изменений карточки в контекст не входит (записей: {journal})._"
        return (f"\n---\n\n## {c.stem}\n\n{c.header()}\n\n"
                f"{untrusted(title + text.strip(), 'карточка ' + c.stem)}\n")
    gist = c.summary or first_sentence(c.text)
    return (f"\n---\n\n## {c.stem}\n\n{c.header()}\n\n"
            f"{untrusted(title + gist, 'карточка ' + c.stem)}\n\n"
            f"_Сосед темы по ссылке; полный текст — в карточке [[{c.stem}]]._\n")


def rank(c) -> int:
    """Ранг карточки в паке. Принятое решение — истина, как knowledge; остальные состояния DR
    не ниже draft: при бюджете цикл сборки обрывается на первом переполнении, и «почему не X»
    не должно отбрасываться первым. Общий `STATUS_RANK` не тронут: им пользуются `kb_fix`
    и `kb_twins`."""
    if is_decision(c):
        return 4 if c.status == "accepted" else 2
    return status_rank(c.status)


def order(cards: list) -> list:
    return sorted(cards, key=lambda c: (c.expired, -rank(c), c.stem))


def log_usage(stems: list, command: str) -> None:
    os.makedirs(os.path.dirname(USAGE), exist_ok=True)
    with open(USAGE, "a", encoding="utf-8") as f:
        for s in stems:
            f.write(f"{TODAY}\t{command}\t{s}\n")


UNVERIFIED_MARK = "Эти карточки ждут верификации — примите с дефолтами после беглой проверки: "
WEAK_MARK = "**Слабая опора:**"


def unverified_names(pack: str) -> list:
    """Имена непроверенных карточек, вошедших в пак (строка в конце пака).

    Имя может содержать запятую («Заявка, версия 2»), поэтому строку не режем по запятой
    вслепую: сначала сверяем её с заголовками блоков пака (`## имя — …`), самыми длинными
    вперёд, и только остаток делим по «, »."""
    m = re.search(r"^> " + re.escape(UNVERIFIED_MARK) + r"(.+)$", pack, re.M)
    if not m:
        return []
    line = m.group(1).strip()
    heads = sorted({h.split(" — ")[0].strip() for h in re.findall(r"^## (.+)$", pack, re.M)
                    if "," in h.split(" — ")[0]}, key=len, reverse=True)
    out, pos = [], 0
    while pos < len(line):
        for name in heads:
            end = pos + len(name)
            if line.startswith(name, pos) and (end == len(line) or line.startswith(", ", end)):
                out.append(name)
                pos = end + 2
                break
        else:
            cut = line.find(", ", pos)
            cut = len(line) if cut < 0 else cut
            if line[pos:cut].strip():
                out.append(line[pos:cut].strip())
            pos = cut + 2
    return out


def hidden_note(hidden: list, mode: str, short: bool = False) -> str:
    """Что отсеял фильтр доверия среди лучших кандидатов: число, статусы и лучшее имя.

    Только имя и статус, без тела и без `[[ссылки]]`: подсказка, где искать, а не источник
    для ответа (ссылка в паке выглядела бы основанием, а карточка в контекст не вошла)."""
    by: dict = {}
    for c in hidden:
        by[c.status or "без статуса"] = by.get(c.status or "без статуса", 0) + 1
    kinds = ", ".join(f"{k}: {n}" for k, n in sorted(by.items()))
    best = hidden[0]
    note = (f"Скрыто по доверию (режим {mode}): {len(hidden)} из лучших кандидатов ({kinds}); "
            f"лучший скрытый — `{best.stem}` ({best.status or 'без статуса'})")
    # Подсказка про evaluate — только там, где она выполнима: в самом evaluate её нет, и
    # статусы, которых evaluate не пропускает, он тоже не покажет.
    if mode == "evaluate" or not any(c.status in MODE_STATUSES["evaluate"] for c in hidden):
        return note + "."
    return note + (". Материал есть, но непроверен: повторите в режиме evaluate."
                   if short else "; тело не показано — режим evaluate покажет такие карточки.")


def refusal_notes(info: dict, mode: str, release: str) -> str:
    """Что нашлось по теме, но в выдачу не вошло: доверие, релиз, замещённые, решения.

    Отказ «в базе нет» без этого был бы ложным (KB2-07): карточка есть, её отсеял не вопрос, а
    фильтр. Только имена и причины, без тела."""
    parts = []
    if info.get("hidden"):
        parts.append(hidden_note(info["hidden"], mode, short=True))
    if info.get("released"):
        rel = info["released"]
        parts.append(f"Есть {len(rel)} карточек для другого релиза (текущий {release}): "
                     f"{', '.join(c.stem for c in rel[:5])}.")
    if info.get("replaced"):
        rep_ = info["replaced"]
        parts.append(f"Есть только замещённые карточки ({len(rep_)}): "
                     f"{', '.join(c.stem for c in rep_[:5])} — их показывает режим ask.")
    if info.get("decided"):
        # Режим, который покажет решение, зависит от его состояния: отклонённое и заменённое
        # видит `ask`, предложенное — `evaluate`.
        dec = info["decided"]
        where = {"rejected": "ask", "superseded": "ask", "proposed": "evaluate"}
        parts.append(f"Есть решения в другом состоянии ({len(dec)}): "
                     + ", ".join(f"{c.stem} ({c.status}, режим {where.get(c.status, 'ask')})"
                                 for c in dec[:5]) + ".")
    return " ".join(parts) + " " if parts else ""


def main() -> int:
    ap = argparse.ArgumentParser(description="Детерминированная сборка context pack")
    ap.add_argument("topic", help="тема запроса")
    ap.add_argument("--mode", default="generate", choices=sorted(MODE_STATUSES),
                    help="режим отбора: generate и review — доверенное знание и принятые DR "
                         "(при bootstrap — и помеченные черновики); "
                         "ask — плюс история (в т.ч. отклонённые и заменённые DR); "
                         "evaluate — всё; meetings — только встречи; "
                         "trusted_meetings — доверенное и встречи")
    # Потолок в 15 карточек ставился под контекст в 8–32k токенов. Медианная карточка
    # базы — 1500 символов, сорок таких это 15k токенов: у модели со 128k остаётся место
    # и под постановку, и под шаблон, и под сам ответ. Резать выборку до пятнадцати
    # значит выбрасывать релевантное там, где места хватает.
    ap.add_argument("--max-cards", type=int, default=40,
                    help="потолок числа карточек в паке")
    ap.add_argument("--budget", type=int, default=0,
                    help="объём пака в символах; 0 — взять из объявленного окна модели")
    ap.add_argument("--release", help="релиз задачи (по умолчанию current из meta/releases.md)")
    ap.add_argument("--save", action="store_true", help="сохранить пак в Artifacts/drafts/")
    ap.add_argument("--no-log", action="store_true", help="не писать в meta/usage.log")
    ap.add_argument("--no-semantic", action="store_true",
                    help="только слова: не спрашивать семантический индекс (kb:embed)")
    rr = ap.add_mutually_exclusive_group()
    rr.add_argument("--rerank", dest="rerank", action="store_const", const=True, default=None,
                    help="переставить верх поиска реранкером на этот запрос "
                         "(смешивание 70/30)")
    rr.add_argument("--no-rerank", dest="rerank", action="store_const", const=False,
                    help="не звать реранкер на этот запрос, даже если он включён в настройке")
    ap.add_argument("--rerank-blend", type=float, default=None, metavar="0..1",
                    help="доля реранкера в порядке: 0.3 — измеренное смешивание 70/30")
    ap.add_argument("--retrieval", default="", metavar="k=v,…",
                    help="переключатели ретрива на этот запуск: hop_related=1, "
                         "hop_backlinks=1, neighbor_full=0, pagerank=0.25")
    ap.add_argument("--index", action="store_true",
                    help="оглавление базы вместо пака: строка на карточку "
                         "(имя · тип · статус · суть · путь) — модель выбирает сама")
    a = ap.parse_args()

    _retrieval_env()
    bad = configure_retrieval(a.retrieval)
    if bad:
        print(f"ctx_pack: неизвестные ключи --retrieval: {', '.join(bad)} "
              f"(есть: {', '.join(RETRIEVAL)})", file=sys.stderr)
        return 1

    if not os.path.isdir(ROOT):
        print(f"ctx_pack: нет {ROOT}/ — запускайте из корня проекта", file=sys.stderr)
        return 1
    cards = load_cards()
    # Редкость слов считается один раз по всей базе — до ранжирования, а не в каждом
    # сравнении: иначе тот же счёт делался бы тысячу раз за одну выборку.
    measure_rarity(cards)
    if not cards:
        print("ctx_pack: в базе нет карточек", file=sys.stderr)
        return 1

    if a.index:
        # Оглавление вместо пака: вся база по строке на карточку. Выборка по словам
        # находит то, что человек назвал; оглавление решает другую задачу — показать
        # модели базу целиком, чтобы она увидела и то, чего в запросе не было.
        # Поэтому строка предельно скупа: раздел даёт группировка, путь выводится из
        # имени. Полная выкладка с путями и типами стоила бы 107k токенов — дороже,
        # чем весь остальной контекст вместе взятый.
        groups: dict = {}
        for c in cards.values():
            # Ключ словаря — имя карточки, а не путь: раздел берём у самой карточки.
            if not mode_allows(c, a.mode):
                continue
            rel = os.path.relpath(c.path, ROOT).replace("\\", "/")
            section = rel.split("/")[0] if "/" in rel else "—"
            brief = c.summary or first_sentence(c.text)
            groups.setdefault(section, []).append(f"- {c.title[:60]} — {brief[:90]}")
        total = sum(len(v) for v in groups.values())
        print(f"# Оглавление базы знаний — {TODAY}\n")
        print(f"Карточек: {total}, режим {a.mode}. Строка на карточку: имя и суть.")
        print("Нашли нужное — возьмите полные тексты: `ctx:context <тема>`.\n")
        for section in sorted(groups):
            print(f"\n## {section} ({len(groups[section])})\n")
            print("\n".join(sorted(groups[section])))
        return 0

    trusted = sum(1 for c in cards.values() if c.status in TRUSTED)
    pct = trusted / len(cards) * 100
    bootstrap = pct < threshold()
    release = a.release if a.release is not None else current_release()
    # Близость считает `fuse` — после расширения запроса словарём. Считать её здесь
    # значило бы искать векторами по исходному запросу, а словами по расширенному.
    close = {} if a.no_semantic else None
    info: dict = {}
    chosen, dropped, neighbors = collect(cards, a.topic, MODE_STATUSES[a.mode], bootstrap,
                                         release, a.max_cards, close, a.mode, info,
                                         rerank=rerank_config(a.rerank, a.rerank_blend))
    jira = jira_state(a.topic)
    hidden = info.get("hidden") or []
    notes = refusal_notes(info, a.mode, release)
    conf = info.get("confidence")
    # Справочник аббревиатур входит в `chosen` всегда, поэтому «по запросу не нашлось
    # ничего» узнаём по числу карточек, прошедших по запросу, а не по `chosen`: пак из
    # одного глоссария — не выдача. С `abstain=0` (производство документа, бот) пак из
    # глоссария остаётся, как прежде; найденное только скрытым фильтром — отказ всегда.
    nothing = not info.get("seeded") and (hidden or float(RETRIEVAL["abstain"]) > 0)
    if (not chosen or nothing) and not jira:
        print(f"ctx_pack: по теме «{a.topic}» ничего {'доверенного ' if hidden else ''}не найдено. "
              + notes + "База не знает — не выдумывайте: заведите вопрос (kb:question) или карточку.",
              file=sys.stderr)
        return 1
    if conf and conf["level"] == "none" and not jira:
        # Выдача слабее порога и без поддержки смыслом: пак из случайных совпадений хуже, чем
        # честное «этого в базе нет». Модель не зовём — отказ детерминирован и стоит ноль.
        print(f"ctx_pack: по теме «{a.topic}» в базе этого нет: из слов вопроса найдено "
              f"{conf['cover']:.0%}, не хватает: {', '.join(conf['missing'][:8])}. "
              + notes + "Не выдумывайте: заведите вопрос (kb:question) или карточку.",
              file=sys.stderr)
        return 1
    if not chosen:
        # Карточек нет, а задача в зеркале есть: «истории US-4.7.2 в базе нет, в Jira она
        # в бэклоге» — это полноценный ответ, и он лучше, чем «ничего не найдено».
        print(f"# Context pack: {a.topic}\n")
        print(f"_Собран {TODAY} · карточек по теме нет · задач в зеркале {len(jira)}_\n")
        print(UNTRUSTED_RULE)       # в этой ветке преамбулы нет, а таблица ниже — чужой текст
        print("\n".join(jira_block(jira)))
        print("> Карточек по теме в базе нет: знание о задаче не описано. Так и ответьте — "
              "и предложите завести карточку или вопрос (`kb:question`).")
        return 0
    chosen = order(chosen)

    out = [f"# Context pack: {a.topic}", "",
           f"_Собран {TODAY} · режим {a.mode} · карточек {len(chosen)}"
           + (" · поиск по словам и смыслу" if close else " · поиск по словам")
           + (f" · релиз {release}" if release else "")
           + f" · verified в базе {pct:.1f}%_", "", PREAMBLE]
    if bootstrap:
        out += [f"> ⚠️ **BOOTSTRAP:** проверено {pct:.1f}% базы (порог {threshold()}%). "
                "Ниже есть непроверенные карточки — они помечены и фактами не являются.\n"]
    if conf and conf["level"] == "weak":
        out += [f"> ⚠️ {WEAK_MARK} из слов вопроса найдено "
                f"{conf['cover']:.0%}; в базе нет: {', '.join(conf['missing'][:8]) or '—'}. "
                "Отвечайте только по найденному и прямо назовите, чего не хватило "
                "(`kb:question`).\n"]
    if hidden:
        out += ["> " + hidden_note(hidden, a.mode) + "\n"]
    if dropped:
        out += [f"> Исключено по релизу {release}: {len(dropped)} карточек "
                f"({', '.join(c.stem for c in dropped[:5])}…)\n"]
    out += jira_block(jira)

    # Пак собирался вслепую к окну модели: `--budget` в символах ставил человек, а если
    # не ставил — пак рос без предела и упирался в шлюз уже на стороне модели. Окно
    # объявлено — берём его; не объявлено — предела нет, как и раньше: движок не
    # придумывает чужие ограничения.
    if not a.budget:
        try:
            sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
            import agent_core as AG
            cfg = AG.config()
            a.budget = AG.prompt_budget(cfg, reserve_chars=len("".join(out)) + 4000)
            if a.budget:
                out.append(f"\n> Объём пака ограничен окном модели: {a.budget} символов.\n")
        except Exception:                                   # noqa: BLE001
            a.budget = 0        # агент не настроен — это не повод не собрать пак

    used, total = [], 0
    for c in chosen:
        block = render_block(c, collapsed=(c.stem in neighbors
                                           and not RETRIEVAL["neighbor_full"]))
        if a.budget and total + len(block) > a.budget:
            out.append(f"\n> ⚠️ Бюджет {a.budget} символов исчерпан: не вошло "
                       f"{len(chosen) - len(used)} карточек ({', '.join(x.stem for x in chosen[len(used):][:5])}…)")
            break
        out.append(block)
        used.append(c)
        total += len(block)

    unverified = [c.stem for c in used if c.status not in TRUSTED and c.status != "deprecated"
                  and not is_decision(c)]
    if unverified:
        out += ["\n---\n", f"> {UNVERIFIED_MARK}{', '.join(unverified)}"]

    text = "\n".join(out)
    print(text)
    if a.save:
        path = os.path.join("Artifacts", "drafts",
                            f"{TODAY}_context_{re.sub(r'[^0-9A-Za-zА-Яа-яёЁ]+', '-', a.topic)[:60]}.md")
        os.makedirs(os.path.dirname(path), exist_ok=True)
        open(path, "w", encoding="utf-8").write(text + "\n")
        print(f"\n_Сохранено: {path}_", file=sys.stderr)
    if not a.no_log:
        log_usage([c.stem for c in used], a.mode)
    print(f"\n_Карточек в паке: {len(used)} · символов: {total}_", file=sys.stderr)
    return 0


if __name__ == "__main__":
    sys.exit(main())

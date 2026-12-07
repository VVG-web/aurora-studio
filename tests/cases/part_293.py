"""Проверки движка Aurora, часть 293: матрица `limit_admits` для AC-6 (RFC 0020 §4.3, §6).

Матрица проверяет допуск по факту, а не только причину Stop: на пределе N ресурс
ещё разрешён, на N+1 новый допуск закрыт, и исходная причина берётся с реально
исчерпанного уровня. Ноль снимает только свою границу: `0` у прогона не отменяет
независимый предел источника и не расширяет абсолют; абсолют настройкой не
расширяется. Шов времени — подмена `web_export._now` в действующем процессе,
без флага и без изменения транспорта.
"""
from __future__ import annotations

import importlib
import re
import sys
from pathlib import Path

from harness import SCRIPTS, test  # noqa: F401


def _w():
    if str(SCRIPTS) not in sys.path:
        sys.path.insert(0, str(SCRIPTS))
    return importlib.import_module("web_export")


def _stop(fn):
    """Причина Stop или None, если допуск прошёл."""
    try:
        fn()
        return None
    except _w().Stop as exc:
        return str(exc)


@test
def test_limit_admits_pages_boundary_by_fact(tmp: Path):
    """Pages: предел N допускает ровно N страниц, на N+1 новый допуск закрыт."""
    W = _w()
    b = W.Budget({"max_pages": 3}, {"max_pages": 3})
    for i in range(1, 4):
        assert _stop(lambda: b.page()) is None, f"страница {i} из 3 отклонена"
    assert b.pages == 3
    assert _stop(lambda: b.page()) == "source-pages", "N+1 пущена"
    assert b.first_stop == "source-pages"


@test
def test_limit_admits_zero_run_keeps_source_limit(tmp: Path):
    """`0` у прогона снимает только run-предел; остаток источника остаётся."""
    W = _w()
    b = W.Budget({"max_pages": 0}, {"max_pages": 2})
    assert _stop(lambda: b.page()) is None
    assert _stop(lambda: b.page()) is None
    assert _stop(lambda: b.page()) == "source-pages", "нулевой run снял предел источника"


@test
def test_limit_admits_first_stop_is_not_replaced(tmp: Path):
    """Первый Stop один раз и не подменяется более поздними исчерпаниями."""
    W = _w()
    b = W.Budget({"max_pages": 1, "max_assets": 1}, {"max_pages": 1, "max_assets": 1})
    assert _stop(lambda: b.page()) is None, "первая страница из 1 отклонена"
    assert _stop(lambda: b.page()) == "source-pages", "вторая страница не остановлена"
    assert b.first_stop == "source-pages", "первая причина не записана"
    # вложения тоже исчерпаны, но исходная причина обязана остаться прежней
    assert _stop(lambda: b.asset()) is None, "первое вложение из 1 отклонено"
    assert _stop(lambda: b.asset()) == "source-pages", "первая причина подменена"
    assert b.first_stop == "source-pages", "первая причина подменена в счётчике"


@test
def test_limit_admits_assets_boundary(tmp: Path):
    """Assets: N скачиваний разрешены, попытка N+1 закрыта до нового скачивания."""
    W = _w()
    b = W.Budget({"max_assets": 2}, {"max_assets": 2})
    assert _stop(lambda: b.asset()) is None
    assert _stop(lambda: b.asset()) is None
    assert _stop(lambda: b.asset()) == "source-assets"
    # страницы при этом лимит вложений не запрещает
    assert _stop(lambda: b.page()) is None


@test
def test_limit_admits_requests_boundary_and_abs_cap(tmp: Path):
    """Requests: запрет уже при `requests ≥ N`; ноль не снимает hard cap 0019."""
    W = _w()
    b = W.Budget({"max_requests": 3}, {})
    b.requests = 2
    assert _stop(b.request_check) is None
    b.requests = 3
    assert _stop(b.request_check) == "run-requests"
    # `0` у run: абсолютный cap 1 000 000 остаётся границей
    b0 = W.Budget({"max_requests": 0}, {})
    b0.requests = W.ABS_REQUESTS
    assert _stop(b0.request_check) == "abs-requests", "нуль снял hard cap"
    # одноимённое поле источника не расширяет run-лимит
    bs = W.Budget({"max_requests": 5}, {"max_requests": 100})
    bs.requests = 5
    assert _stop(bs.request_check) == "run-requests", "источник расширил run"


@test
def test_limit_admits_run_normalization_clamps_requests(tmp: Path):
    """Нормализация run: 1 000 000 остаётся на границе, 1 000 001 зажимается."""
    W = _w()
    cfg = W.web_config("web:\n  schema: 2\n  url: https://a.test/\n  max_requests: 1000001\n")
    assert cfg["run"]["max_requests"] == W.ABS_REQUESTS
    cfg0 = W.web_config("web:\n  schema: 2\n  url: https://a.test/\n  max_requests: 0\n")
    assert cfg0["run"]["max_requests"] == 0, "нуль не прошёл в конфиг как нуль"


@test
def test_limit_admits_bytes_min_of_proven_remainders(tmp: Path):
    """Bytes: `byte_room` — минимум доказанных остатков source/run/абсолюта."""
    W = _w()
    b = W.Budget({"max_total_mb": 1}, {"max_total_mb": 1})
    room = b.byte_room()
    assert room[1] == "source-bytes"
    assert room[0] == 1024 ** 2
    # нули не снимают абсолют сетевого учёта
    b0 = W.Budget({"max_total_mb": 0}, {"max_total_mb": 0})
    room0 = b0.byte_room()
    assert room0[1] == "abs-bytes"
    assert room0[0] == W.ABS_NETWORK_MB * 1024 ** 2
    # остаток 1 Б: допустима порция ровно 1 Б, второй байт уже нет
    b1 = W.Budget({"max_total_mb": 1}, {"max_total_mb": 1})
    b1.bytes = 1024 ** 2 - 1
    assert b1.byte_room()[0] == 1


@test
def test_limit_admits_minutes_first_exhausted_wins(tmp: Path):
    """Minutes: `D = min(source, run, abs)`; на D−ε допуск есть, при now ≥ D закрыт."""
    W = _w()
    orig = W._now
    try:
        W._now = lambda: 299.999
        b = W.Budget({"max_minutes": 10}, {"max_minutes": 5}, start=0.0)
        assert _stop(b.time_check) is None, "D−ε отклонён"
        W._now = lambda: 300.0
        b2 = W.Budget({"max_minutes": 10}, {"max_minutes": 5}, start=0.0)
        assert _stop(b2.time_check) == "source-time", "первая причина не с уровня источника"
        # перестановка: теперь раньше исчерпывается run
        W._now = lambda: 600.0
        b3 = W.Budget({"max_minutes": 5}, {"max_minutes": 10}, start=0.0)
        assert _stop(b3.time_check) == "run-time"
        # нулевые настройки не образуют срока, абсолют 360 мин остаётся
        W._now = lambda: 359 * 60
        b4 = W.Budget({"max_minutes": 0}, {"max_minutes": 0}, start=0.0)
        assert _stop(b4.time_check) is None
        W._now = lambda: 360 * 60
        b5 = W.Budget({"max_minutes": 0}, {"max_minutes": 0}, start=0.0)
        assert _stop(b5.time_check) == "abs-time", "нуль снял абсолютный срок"
    finally:
        W._now = orig


@test
def test_limit_admits_absolutes_not_extended_by_config(tmp: Path):
    """Абсолют не расширяется настройкой: завышенные значения дают границу абсолюта."""
    W = _w()
    assert W.Budget._bound(2 * W.ABS_PAGES, W.ABS_PAGES) == W.ABS_PAGES
    assert W.Budget._bound(0, W.ABS_PAGES) == W.ABS_PAGES
    assert W.Budget._bound(50, W.ABS_PAGES) == 50
    # abs-pages: настройка больше абсолюта всё равно останавливает на ABS_PAGES
    b = W.Budget({"max_pages": 10 ** 9}, {"max_pages": 10 ** 9})
    b.pages = W.ABS_PAGES
    assert _stop(lambda: b.page()) == "abs-pages"


@test
def test_limit_admits_zero_source_keeps_run_remainder(tmp: Path):
    """`0` у источника оставляет остаток run: обратная половина той же границы.

    §4.3: «`0` у источника оставляет остаток run». Проверка выше закрепляла
    только обратное (нулевой run не снимает предел источника); здесь ноль у
    источника обязан снять только свою границу, а run-предел обязан остаться
    и остаться причиной Stop на всех четырёх ресурсах.
    """
    W = _w()
    b = W.Budget({"max_pages": 2}, {"max_pages": 0})
    assert _stop(lambda: b.page()) is None
    assert _stop(lambda: b.page()) is None
    assert _stop(lambda: b.page()) == "run-pages", "нулевой источник снял предел run"
    assert b.first_stop == "run-pages"
    # вложения: та же половина границы
    b = W.Budget({"max_assets": 2}, {"max_assets": 0})
    assert _stop(lambda: b.asset()) is None
    assert _stop(lambda: b.asset()) is None
    assert _stop(lambda: b.asset()) == "run-assets", "нулевой источник снял run-квоту вложений"
    # байты: нулевой источник не снимает run-квоту и не трогает абсолют
    b = W.Budget({"max_total_mb": 1}, {"max_total_mb": 0})
    room = b.byte_room()
    assert room == (1024 ** 2, "run-bytes"), f"нулевой источник сдвинул границу байтов: {room}"
    # срок: нулевой источник не образует срока, run-срок остаётся
    orig = W._now
    try:
        W._now = lambda: 299.9
        b = W.Budget({"max_minutes": 5}, {"max_minutes": 0}, start=0.0)
        assert _stop(b.time_check) is None, "run-срок закрылся раньше D"
        W._now = lambda: 300.0
        b = W.Budget({"max_minutes": 5}, {"max_minutes": 0}, start=0.0)
        assert _stop(b.time_check) == "run-time", "нулевой источник снял run-срок"
    finally:
        W._now = orig


@test
def test_limit_admits_smaller_positive_level_wins(tmp: Path):
    """Меньшая положительная граница побеждает на каждом уровне, причина с него.

    §4.3: `limit_admits` применяет меньшую положительную настроенную границу,
    а исходная причина берётся с реально исчерпанного уровня. Проверки выше
    держали уровни равными или нулём; здесь источник меньше run и наоборот —
    на страницах и байтах (для срока и запросов перестановка уже закреплена).
    """
    W = _w()
    # источник меньше: Stop на границе источника, а не run
    b = W.Budget({"max_pages": 5}, {"max_pages": 2})
    assert _stop(lambda: b.page()) is None
    assert _stop(lambda: b.page()) is None
    assert _stop(lambda: b.page()) == "source-pages", "меньший предел источника не победил"
    assert b.first_stop == "source-pages"
    # run меньше: та же перестановка даёт границу run
    b = W.Budget({"max_pages": 2}, {"max_pages": 5})
    assert _stop(lambda: b.page()) is None
    assert _stop(lambda: b.page()) is None
    assert _stop(lambda: b.page()) == "run-pages", "меньший предел run не победил"
    # байты: меньший остаток источника обязан выиграть и назвать свой уровень
    b = W.Budget({"max_total_mb": 5}, {"max_total_mb": 2})
    room = b.byte_room()
    assert room == (2 * 1024 ** 2, "source-bytes"), f"меньшая граница байтов не победила: {room}"
    # перестановка: меньший остаток run
    b = W.Budget({"max_total_mb": 2}, {"max_total_mb": 5})
    room = b.byte_room()
    assert room == (2 * 1024 ** 2, "run-bytes"), f"меньшая граница run не победила: {room}"


@test
def test_limit_admits_asset_reuse_does_not_consume_the_counter(tmp: Path):
    """Повторное использование вложения не тратит счётчик: предел 1 на две страницы.

    §6/AC-6, строка Assets: «N уникальных скачиваний … повторное использование
    не увеличивает счётчик». Счётчик это проверяет только на уникальных вызовах
    (`test_limit_admits_assets_boundary`), а путь повтора в прогоне не был
    закреплён: `TreeRun._asset` выходит на `asset_seen` до `budget.asset()`
    (`web_export.py:4226` против `4251`). Фикстура: две страницы ссылаются на
    один и тот же адрес при `max_assets: 1` — единственном значении, на котором
    подмена проверяема: при нуле счётчик нечем ограничить. Если бы повтор тратил
    счётчик, вторая страница получила бы отказ и Stop; по факту обе ссылки на
    месте, копия на диске одна, Stop нет.
    """
    from cases import part_288 as P

    origin = "https://site.example/"
    routes = {origin: P._page_links("/p1.html", "/same.jpg"),
              origin + "p1.html": P._page_links("/same.jpg"),
              origin + "same.jpg": b"shared-bytes"}
    cfg = ("web:\n  schema: 2\n  max_assets: 1\n  pages:\n"
           "    - url: https://site.example/\n      trusted: true\n"
           "      depth: 1\n      width: 4\n")

    rc, out, text = P._run(tmp, cfg, routes)
    assert rc == 0, f"rc={rc}\n{text}"
    report = (out / "update_log.md").read_text(encoding="utf-8")
    assert re.findall(r"\*\*Stop:\*\* (\S+)", report) == ["-"], (
        f"повтор вложения породил Stop: {report}")
    stored = [p.name for p in (out / "_files").glob("*") if p.name != "manifest.json"]
    assert len(stored) == 1, f"ждали одну копию вложения, на диске {stored}"
    indexes = [p for p in out.rglob("index.md") if "_files" not in p.parts]
    assert len(indexes) == 2, f"страниц {len(indexes)}, ждали 2"
    for page in indexes:
        assert stored[0].encode("utf-8") in page.read_bytes(), (
            f"страница {page} не ссылается на единственную копию")


@test
def test_limit_admits_mixed_levels_win_in_a_real_run(tmp: Path):
    """Смешанный source/run в настоящем прогоне: граница уровня видна по факту.

    Проверки выше бьют по счётчику допусков. Здесь те же комбинации проходят
    через `web_export.main()` с подменённым транспортом: уровни берутся из
    конфига (`run: max_pages` и `max_pages` у страницы), допуск применяется
    там же, где в прогоне, и в журнале остаётся ровно одна причина Stop.
    Граница «предел N против N+1 опубликованных страниц» здесь не закрепляется:
    её закрепляют две проверки ниже, после решения владельца `1A`. Здесь
    проверяется другое — победил именно меньший уровень, а не больший и не нулевой.
    """
    from cases import part_288 as P

    origin = "https://site.example/"
    routes = {origin: P._page_links(*[f"/p{i}.html" for i in range(8)])}
    for i in range(8):
        routes[origin + f"p{i}.html"] = P._page_links()

    def cfg(run_pages: int, src_pages: int) -> str:
        # нуль пишется явно: он и есть проверяемое «снять свою границу»
        return ("web:\n  schema: 2\n" + f"  max_pages: {run_pages}\n"
                + "  pages:\n    - url: https://site.example/\n      trusted: true\n"
                "      depth: 1\n      width: 6\n" + f"      max_pages: {src_pages}\n")

    # (run, source, ожидаемая причина, выигравший предел) — ноль снимает свою границу
    for run_pages, src_pages, reason, winner in ((6, 2, "source-pages", 2),
                                                 (4, 6, "run-pages", 4),
                                                 (0, 2, "source-pages", 2),
                                                 (4, 0, "run-pages", 4)):
        opts = _w().web_config(cfg(run_pages, src_pages))
        assert opts["run"]["max_pages"] == run_pages, "конфиг run не дошёл"
        assert opts["pages"][0]["limits"]["max_pages"] == src_pages, "конфиг источника не дошёл"
        rc, out, text = P._run(tmp / f"{run_pages}-{src_pages}", cfg(run_pages, src_pages), routes)
        assert rc == 0, f"run={run_pages} src={src_pages}: rc={rc}\n{text}"
        report = (out / "update_log.md").read_text(encoding="utf-8")
        stops = re.findall(r"\*\*Stop:\*\* (\S+)", report)
        assert stops == [reason], f"run={run_pages} src={src_pages}: журнал {stops}, ждали [{reason}]"
        pages = len([p for p in out.rglob("index.md") if "_files" not in p.parts])
        assert 1 < pages <= winner + 1, (
            f"run={run_pages} src={src_pages}: победивший предел {winner} не ограничен, страниц {pages}")
        positives = [v for v in (run_pages, src_pages) if v]
        if len(positives) == 2:
            # оба предела положительны: больший не имел права победить
            assert pages < max(positives) + 1, (
                f"run={run_pages} src={src_pages}: победил больший предел {max(positives)}, страниц {pages}")

@test
def test_web_run_pages_limit_publishes_limit_plus_one_pages(tmp: Path):
    """AC-6, решение владельца `1A`: предел `max_pages: N` публикует `N+1` страниц.

    Допуск страницы применяется после публикации (`web_export.py:4115`), поэтому
    настройка означает «`N` страниц сверх первой, опубликованной по разрешению
    предыдущей». Это опубликованное поведение 0019, и владелец выбрал его сохранить:
    перенос допуска до публикации изменил бы и строку журнала `complete · причина`,
    которую читают `sync_audit` и владелец. Проверка закрепляет границу числом, чтобы
    она не «исправилась» молча: порядок допуска в движке не меняется.
    """
    from cases import part_288 as P

    origin = "https://site.example/"
    hrefs = [f"/p{i}.html" for i in range(8)]
    routes = {origin: P._page_links(*hrefs)}
    for h in hrefs:
        routes[origin + h.lstrip("/")] = P._page_links()

    for limit in (1, 2, 3, 5):
        cfg = ("web:\n  schema: 2\n" + f"  max_pages: {limit}\n"
               + "  pages:\n    - url: https://site.example/\n      trusted: true\n"
               + "      depth: 1\n      width: 6\n")
        rc, out, text = P._run(tmp / f"pages-{limit}", cfg, routes)
        assert rc == 0, f"limit={limit}: rc={rc}\n{text}"
        pages = len([p for p in out.rglob("index.md") if "_files" not in p.parts])
        assert pages == limit + 1, f"limit={limit}: страниц {pages}, ждали {limit + 1}"
        report = (out / "update_log.md").read_text(encoding="utf-8")
        assert re.findall(r"\*\*Stop:\*\* (\S+)", report) == ["run-pages"], \
            f"limit={limit}: журнал без единой причины run-pages"


@test
def test_web_run_assets_limit_publishes_exactly_limit_assets(tmp: Path):
    """AC-6, решение владельца `1A`: обратная сторона границы — предел `N` вложений даёт ровно `N`.

    `budget.asset()` вызывается до скачивания (`web_export.py:4251`), то есть потолок
    вложений применяется до новой работы, как требует RFC §6. Асимметрия «страницы
    `N+1`, вложения `N`» — следствие выбранного порядка допуска, и она закрепляется
    обеими цифрами: иначе вторая «исправилась» бы без решения владельца.
    """
    from cases import part_288 as P

    origin = "https://site.example/"
    hrefs = [f"/a{i}.jpg" for i in range(8)]
    routes = {origin: P._page_links(*hrefs)}
    for h in hrefs:
        routes[origin + h.lstrip("/")] = b"\x89PNG fake bytes"

    for limit in (1, 2, 3):
        cfg = P._cfg(0, 0, extra=f"  max_assets: {limit}\n")
        rc, out, text = P._run(tmp / f"assets-{limit}", cfg, routes)
        assert rc == 0, f"limit={limit}: rc={rc}\n{text}"
        saved = [p.name for p in out.rglob("*")
                 if p.is_file() and "_files" in p.parts and p.name != "manifest.json"]
        assert len(saved) == limit, f"limit={limit}: вложения {saved}, ждали {limit}"
        report = (out / "update_log.md").read_text(encoding="utf-8")
        assert re.findall(r"\*\*Stop:\*\* (\S+)", report) == ["source-assets"], \
            f"limit={limit}: журнал без единой причины source-assets"

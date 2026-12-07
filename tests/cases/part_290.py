"""Проверки движка Aurora, часть 290: допуск отчёта web-зеркала (RFC 0020 §4.2, AC-4).

Здесь порог `100 000` строк и `20 000 000` байт UTF-8 на каждый из двух устанавливаемых
образов, компактная отбивка разделителей, обратная читаемость обеих форм обоими
читателями и три отказа: `report-too-large`, `report-read-failed`,
`report-row-unrepresentable`. Отказ обязан случиться до сети, стадии и записи: прежние
байты журнала, кэш и курсор не меняются. Остановка `report-budget` — не отказ: журнал
пишется, но цикл seed не завершён и `--prune` запрещён. Сеть подменяется, как в части 288.
"""
from __future__ import annotations

import importlib
from itertools import chain
from pathlib import Path
from unittest.mock import patch

from harness import test

from cases.part_288 import _cfg, _page_links, _run, _w

SEED = "https://site.example/"


class _AskedRoutes(dict):
    """Маршруты, помнящие всё, о чём спрашивали: и `routes[url]`, и `routes.get(url)`.

    `_run` читает маршруты через `.get`, поэтому `dict.__getitem__` здесь недостаточен:
    попадание адреса в `asked` обязано означать фактическое обращение к сети.
    """

    def __init__(self, routes, asked: list):
        super().__init__(routes)
        self.asked = asked

    def __getitem__(self, key):
        self.asked.append(key)
        return super().__getitem__(key)

    def get(self, key, default=None):
        if key in self:
            self.asked.append(key)
        return super().get(key, default)


def _snapshot(project: Path) -> dict:
    return {p.relative_to(project): p.read_bytes()
            for p in project.rglob("*") if p.is_file()}


def _journal(out: Path) -> str:
    return (out / "update_log.md").read_text(encoding="utf-8")


def _data_rows(text: str) -> list:
    """Строки данных журнала: без рамки таблицы, шапки колонок и разделителя."""
    return [line for line in text.splitlines()
            if line.startswith("|") and not line.startswith("|---")
            and "Local Path" not in line]


@test
def test_web_report_compact_flag_only_normal_apply(tmp: Path):
    """`--compact-report` только для обычного Apply: с prune, migrate, rollback, `--verify` — RC2."""
    W = _w()
    assert W.REPORT_ROWS_MAX == 100_000 and W.REPORT_BYTES_MAX == 20_000_000
    cfg = _cfg(0, 0)
    for extra in (["--prune"], ["--verify"], ["--migrate-layout"], ["--rollback"]):
        rc, _, text = _run(tmp, cfg, {SEED: _page_links()},
                           argv=("--apply", *extra, "--compact-report"))
        assert rc == 2 and "--compact-report только для обычного Apply" in text, (extra, text)
    # Dry-run журнал не пишет: компактная отбивка в нём не имеет действия.
    rc, _, text = _run(tmp, cfg, {SEED: _page_links()}, argv=("--compact-report",))
    assert rc == 2 and "--compact-report только для обычного Apply" in text, text


@test
def test_web_report_compact_writes_compact_rows(tmp: Path):
    """Компактный режим меняет только отбивку: девять ячеек те же, экономия ровно 18 Б/строку."""
    cfg, routes = _cfg(0, 0), {SEED: _page_links()}
    rc, plain_out, text = _run(tmp / "plain", cfg, routes)
    assert rc == 0, text
    plain = _data_rows(_journal(plain_out))
    assert plain and all(line.startswith("| ") and line.endswith(" |") for line in plain), plain

    rc, tight_out, text = _run(tmp / "tight", cfg, routes, argv=("--apply", "--compact-report"))
    assert rc == 0, text
    tight = _data_rows(_journal(tight_out))
    assert len(tight) == len(plain)
    assert all(line.startswith("|") and not line.startswith("| ") for line in tight), tight
    for wide, thin in zip(plain, tight):
        assert [c.strip() for c in wide.strip("|").split("|")] == \
               [c for c in thin.strip("|").split("|")], (wide, thin)
        assert len(wide) - len(thin) == 18, (wide, thin)      # AC-4: padding 18 → 0 на строку


@test
def test_web_report_both_forms_roundtrip_both_readers(tmp: Path):
    """`report_row_roundtrips`: оба читателя возвращают прежние значения в обеих формах."""
    audit = importlib.import_module("sync_audit")
    W = _w()
    cfg = _cfg(1, 2)
    routes = {SEED: _page_links("/a", "/b"), SEED + "a": _page_links(),
              SEED + "b": _page_links()}
    projections = []
    for name, argv in (("plain", ("--apply",)), ("tight", ("--apply", "--compact-report"))):
        rc, out, text = _run(tmp / name, cfg, routes, argv=argv)
        assert rc == 0, (argv, text)
        mirror = W.SiteMirror(str(out))
        previous = mirror.previous()
        assert len(previous) == 3, (argv, previous)
        for cells in mirror.state_cells():
            assert len(cells) == 9, cells                    # `Mirror.state_cells` — 9 ячеек
        rows, date, bad, legacy = audit.parse_site_state(str(out), "update_log.md")
        assert not bad and not legacy and date, (rows, date, bad, legacy)
        assert all(r["status"] in ("new", "updated", "unchanged", "kept", "stale", "complete")
                   for r in rows), rows
        projections.append(sorted((r["id"], r["url"], r["path"]) for r in rows))
    assert projections[0] == projections[1], "компактная форма изменила разбор аудитом"


@test
def test_web_report_thresholds_are_inclusive_by_one(tmp: Path):
    """Ровно `100 000` строк и ровно `20 000 000` Б помещаются, каждый случай на единицу больше — отказ.

    AC-4 требует проверить границы независимо: включительно и на единицу больше, по числу
    строк и по байтам отдельно. Порог включительный: `>` , а не `>=`.
    """
    W = _w()
    assert W.REPORT_ROWS_MAX == 100_000 and W.REPORT_BYTES_MAX == 20_000_000

    def rec(n):
        return {"id": str(n), "url": "u", "query": "-", "trusted": False, "depth": 0,
                "parent": "-", "rel": f"p{n}", "status": "new"}

    budget = W.ReportBudget(W.SiteMirror(str(tmp / "нет")))
    for n in range(W.REPORT_ROWS_MAX):
        assert budget.add(rec(n)) == "", n
    assert budget.check() == "", "100 000 строк обязаны поместиться"
    assert budget.add(rec(W.REPORT_ROWS_MAX)) == "report-too-large", "100 001 строка пропущена"

    # Байтовая граница считается отдельно от строк: ровно порог включительно, на байт
    # больше — отказ. Наполнитель одна строка, поэтому `exact` ей и равен.
    assert W.ReportBudget.line_bytes("x" * (W.REPORT_BYTES_MAX - 1)) == W.REPORT_BYTES_MAX
    fits = W.ReportBudget(W.SiteMirror(str(tmp / "нет")))
    assert fits.final_check(head=[], extra=[], table=[], skip_bytes=0,
                            tails=[["x" * (W.REPORT_BYTES_MAX - 1)]]) == "", fits.exact
    assert fits.exact == W.REPORT_BYTES_MAX, fits.exact
    over = W.ReportBudget(W.SiteMirror(str(tmp / "нет")))
    assert over.final_check(head=[], extra=[], table=[], skip_bytes=0,
                            tails=[["x" * W.REPORT_BYTES_MAX]]) == "report-too-large"
    assert over.exact == W.REPORT_BYTES_MAX + 1, over.exact


@test
def test_web_report_final_check_equals_written_bytes(tmp: Path):
    """Точная сверка обязана сойтись с фактом: байты записанного журнала равны посчитанным.

    Допуск обязан считать ровно то, что пишется. Если `final_check` разойдётся с
    итоговой сериализацией, отказ или пропуск будут вынесены по чужим байтам.
    """
    W = _w()
    cfg, routes = _cfg(1, 2), {SEED: _page_links("/a", "/b"), SEED + "a": _page_links(),
                               SEED + "b": _page_links()}
    seen: list = []
    real = W.ReportBudget.final_check

    def spy(self, *, head, extra, table, skip_bytes, tails):
        reason = real(self, head=head, extra=extra, table=table,
                      skip_bytes=skip_bytes, tails=tails)
        # Байты фактического образа по расчёту допуска: та же свёрка, что у записи.
        actual = (sum(self.line_bytes(line) for line in chain(head, extra, table, tails[0]))
                  + int(skip_bytes))
        seen.append((reason, self.exact, actual))
        return reason

    with patch.object(W.ReportBudget, "final_check", spy):
        rc, out, text = _run(tmp, cfg, routes)
    assert rc == 0 and len(seen) == 1, (rc, text, seen)
    reason, worst, actual = seen[0]
    assert reason == "" and actual > 0, (reason, actual)
    written = (out / "update_log.md").stat().st_size
    assert written == actual, f"посчитано {actual} Б, записано {written} Б"
    # Худший устанавливаемый образ не меньше фактического: допуск считает оба.
    assert worst >= actual, (worst, actual)


@test
def test_web_report_initial_too_large_refuses_before_mutation(tmp: Path):
    """Начальный образ выше порога: `report-too-large` / RC2 до сети, журнал, кэш и курсор целы."""
    W = _w()
    cfg, routes = _cfg(0, 0), {SEED: _page_links()}
    rc, _, text = _run(tmp, cfg, routes)
    assert rc == 0, text
    project = tmp / "p"
    before = _snapshot(project)

    seen: list = []
    with patch.object(W, "REPORT_BYTES_MAX", 200):
        rc, _, text = _run(tmp, cfg, _AskedRoutes(routes, seen))
    assert rc == 2 and "report-too-large" in text, text
    assert not seen, f"отказ допуска тронул сеть: {seen}"
    assert before == _snapshot(project), "отказ допуска изменил журнал, кэш или курсор"


@test
def test_web_report_read_failed_refuses_before_network(tmp: Path):
    """Непроверяемое чтение прежнего журнала: `report-read-failed` / RC2, а не нулевая оценка."""
    W = _w()
    cfg, routes = _cfg(0, 0), {SEED: _page_links()}
    rc, _, text = _run(tmp, cfg, routes)
    assert rc == 0, text
    project = tmp / "p"
    before = _snapshot(project)

    seen: list = []
    with patch.object(W.SiteMirror, "previous", side_effect=OSError("не прочитан")):
        rc, _, text = _run(tmp, cfg, _AskedRoutes(routes, seen))
    assert rc == 2 and "report-read-failed" in text, text
    assert not seen, f"отказ допуска тронул сеть: {seen}"
    assert before == _snapshot(project), "отказ допуска изменил журнал, кэш или курсор"


@test
def test_web_report_row_unrepresentable_refuses_before_publication(tmp: Path):
    """Компактный образ с буквальным U+007C непредставим: `report-row-unrepresentable` / RC2.

    Отказ берётся из резерва единицы работы: адрес известен до сети и до стадии, поэтому
    недопущенная страница не скачивается и не публикуется, а `%7C` остаётся представимым.

    Граница режима задана RFC 0020 §4.2 и ADR-073 п. 3: непредставимой строка признаётся
    для компактного режима, а «поведение обычного режима не переписывается». Отказ в
    обычном Apply был бы новым ограничением сверх утверждённого контракта: зеркало с
    таким адресом синхронизировалось и раньше. Поэтому обычный прогон обязан пройти.
    """
    cfg = _cfg(1, 2)
    seen: list = []
    routes = _AskedRoutes({SEED: _page_links("/a|b"), SEED + "a|b": _page_links()}, seen)
    rc, out, text = _run(tmp / "compact", cfg, routes, argv=("--apply", "--compact-report"))
    assert rc == 2 and "report-row-unrepresentable" in text, text
    assert SEED + "a|b" not in seen, f"недопущенная страница ушла в сеть: {seen}"
    assert not (out / "update_log.md").exists(), "журнал записан вопреки отказу"

    # Обычный режим: то же зеркало выгружается, отдельного отказа нет (RFC §4.2).
    seen_plain: list = []
    plain = _AskedRoutes({SEED: _page_links("/a|b"), SEED + "a|b": _page_links()}, seen_plain)
    rc, out, text = _run(tmp / "plain", cfg, plain, argv=("--apply",))
    assert rc == 0, text
    assert "report-row-unrepresentable" not in text, text
    assert len(_data_rows(_journal(out))) == 2, _journal(out)

    # Контроль представимости: `%7C` в URL сохраняет прежнее значение.
    rc, out, text = _run(tmp / "pct", cfg, {SEED: _page_links("/a%7Cb"),
                                            SEED + "a%7Cb": _page_links()})
    assert rc == 0 and "report-row-unrepresentable" not in text, text
    assert len(_data_rows(_journal(out))) == 2, _journal(out)
    assert "%7C" in _journal(out), "адрес с `%7C` обязан остаться в журнале как есть"


@test
def test_web_report_budget_stops_run_and_forbids_prune(tmp: Path):
    """Перерасход резерва: `report-budget` первой причиной, журнал пишется, `--prune` запрещён."""
    W = _w()
    cfg = _cfg(1, 2)
    routes = {SEED: _page_links("/a", "/b"), SEED + "a": _page_links(),
              SEED + "b": _page_links()}
    rc, out, text = _run(tmp / "wide", cfg, routes, argv=("--apply", "--prune"))
    assert "цикл seed завершён" in text, text

    # Резерв одной единицы заведомо больше порога: новая работа не допускается, а
    # фактический итог (пустой журнал) в порог помещается — остановка не является отказом.
    with patch.object(W, "REPORT_BYTES_MAX", W.REPORT_SKIP_MAX):
        rc, out, text = _run(tmp / "narrow", cfg, routes, argv=("--apply", "--prune"))
    # §6: настроенный Stop даёт RC0 только после подтверждённого завершения либо
    # восстановления с уборкой без отдельного сбоя. Здесь журнал установлен, staging убран,
    # отдельного сбоя нет, поэтому RC0 и есть смысл результата для панели и `kit:doctor`;
    # RC2 был бы отказом и отменил бы установленный комплект.
    assert rc == 0, (rc, text)
    assert "Stop: report-budget" in text, text
    assert "--prune не выполняется" in text, text
    assert "report-too-large" not in text, text
    assert "цикл seed завершён" not in text, text
    assert (out / "update_log.md").is_file(), "остановка не отказ: журнал обязан остаться"


@test
def test_web_report_reserve_is_delta_of_existing_row(tmp: Path):
    """Резерв уже принятой страницы — дельта её ID, а не соседняя строка.

    Повтор допускаемого G-20 резервировал адрес, чья строка уже в допуске. Резерв
    был заведён по собственному ключу `reserve:<URL>`, не совпадающему с идентичностью
    принятой строки, поэтому строка не замещалась, а добавлялась: 100 001 строка при
    полном принятом исходнике и `report-too-large` до первой страницы. Проверка требует,
    чтобы повторный резерв не увеличивал число строк, а `release` не снимал принятую.
    """
    W = _w()
    mirror = W.SiteMirror(str(tmp / "нет"))
    url = "https://site.example/p000"
    rec = {"id": W.page_id(url), "url": url, "query": "-", "trusted": False,
           "depth": 1, "parent": "-", "rel": "p000/index.md", "status": "new"}
    budget = W.ReportBudget(mirror)

    # Ключ резерва обязан совпадать с идентичностью строки: иначе дельти не выходит.
    assert budget.reserve_key(url) == budget.row_key(rec), \
        "резерв заведён не по идентичности строки журнала"

    assert budget.add(rec) == "", budget.report()
    rows_after_add = len(budget.rows)
    assert budget.reserve(url=url) == "", budget.report()
    assert len(budget.rows) == rows_after_add, \
        f"резерв добавил строку сверх принятой: {len(budget.rows)} против {rows_after_add}"

    # Принятая строка не должна исчезнуть при закрытии резерва: она вошла в журнал.
    budget.release(url)
    assert len(budget.rows) == rows_after_add, \
        "release снял принятую строку журнала"
    assert budget.row_key(rec) in budget.rows, "принятая строка потеряна"

    # Незакрытый резерв (страница не дошла до `add`) снимается и `release`, и `clear`.
    other = "https://site.example/p001"
    assert budget.reserve(url=other) == ""
    assert len(budget.rows) == rows_after_add + 1
    budget.clear_reserves()
    assert len(budget.rows) == rows_after_add, "clear_reserves не снял незакрытый резерв"
    assert budget.row_key(rec) in budget.rows


@test
def test_web_report_row_reserve_covers_first_and_last_page_rows(tmp: Path):
    """Резерв строки не зависит от позиции: покрывает и первую, и последнюю страницу.

    AC-4 требует проверить «отдельно строки первой/последней страницы». Номер строки пишется
    порядковым счётчиком (`state_rows`: `enumerate(..., 1)`), поэтому на первой странице он
    `1` (один разряд), а на последней при `REPORT_ROWS_MAX` — `100 000` (шесть разрядов):
    та же строка стоит разных байтов в зависимости от того, какой она по счёту. Допуск обязан
    резервировать самый широкий номер, иначе расчёт расходится с фактом ровно на поздних
    страницах — там, где отчёт ближе всего к порогу. `row_bytes` резервирует `9 * digits`, и
    проверка закрепляет это равенство для обоих устанавливаемых образов.
    """
    W = _w()
    mirror = W.SiteMirror(str(tmp / "нет"))
    rec = {"id": "7", "url": "https://site.example/x", "query": "-", "trusted": False,
           "depth": 0, "parent": "-", "rel": "p7", "status": "new"}
    assert W.REPORT_DIGITS == len(str(W.REPORT_ROWS_MAX)), "резерв обязан брать ширину предельного номера"
    for compact in (False, True):
        mirror.compact = compact
        budget = W.ReportBudget(mirror, compact=compact)
        cells = mirror.row_cells(rec)
        reserved = budget.row_bytes(cells)
        first = budget.line_bytes(mirror.data_row(["1", *cells]))
        last = budget.line_bytes(mirror.data_row([str(W.REPORT_ROWS_MAX), *cells]))
        label = "компактная" if compact else "обычная"
        assert last == reserved, f"{label}: резерв {reserved} Б не покрывает последнюю строку {last} Б"
        assert first < reserved, f"{label}: первая строка {first} Б обязана быть уже резерва {reserved} Б"
        # Между крайними ширинами резерв тоже покрывает строку: разрядов не больше предельных.
        for n in (9, 10, 999, 1000, 99_999):
            mid = budget.line_bytes(mirror.data_row([str(n), *cells]))
            assert mid <= reserved, f"{label}: номер {n} даёт {mid} Б против резерва {reserved} Б"

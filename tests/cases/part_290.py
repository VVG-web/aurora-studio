"""Проверки движка Aurora, часть 290: допуск отчёта web-зеркала (RFC 0020 §4.2, AC-4).

Здесь порог `100 000` строк и `20 000 000` байт UTF-8 на каждый из двух устанавливаемых
образов, компактная отбивка разделителей, обратная читаемость обеих форм обоими
читателями и три отказа: `report-too-large`, `report-read-failed`,
`report-row-unrepresentable`. Отказ обязан случиться до сети, стадии и записи: прежние
байты журнала, кэш и курсор не меняются. Остановка `report-budget` — не отказ: журнал
пишется, но цикл seed не завершён и `--prune` запрещён. Сеть подменяется, как в части 288.
"""
from __future__ import annotations

import errno
import importlib
import io
import json
import sys
from itertools import chain
from pathlib import Path
from unittest.mock import patch

from harness import KIT, test

from cases.part_288 import _cfg, _in_project, _on_replace, _page_links, _run, _w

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
    """Точная сверка обязана сойтись с фактом: байты каждого записанного журнала равны посчитанным.

    Допуск обязан считать ровно то, что пишется. Если `final_check` разойдётся с
    итоговой сериализацией, отказ или пропуск будут вынесены по чужим байтам.
    Успешный Apply устанавливает отчёт дважды (ADR-070 п. 11), поэтому сверок ровно
    две, и каждая обязана сойтись с байтами того образа, который она допустила.
    """
    W = _w()
    cfg, routes = _cfg(1, 2), {SEED: _page_links("/a", "/b"), SEED + "a": _page_links(),
                               SEED + "b": _page_links()}
    seen: list = []
    placed: list = []
    real = W.ReportBudget.final_check

    def spy(self, *, head, extra, table, skip_bytes, tails):
        reason = real(self, head=head, extra=extra, table=table,
                      skip_bytes=skip_bytes, tails=tails)
        # Байты фактического образа по расчёту допуска: та же свёрка, что у записи.
        actual = (sum(self.line_bytes(line) for line in chain(head, extra, table, tails[0]))
                  + int(skip_bytes))
        seen.append((reason, self.exact, actual))
        return reason

    def replace(actual, src, dst):
        if Path(dst).name == "update_log.md":
            placed.append(Path(src).read_bytes())
        return actual(src, dst)

    with patch.object(W.ReportBudget, "final_check", spy), _on_replace(replace):
        rc, out, text = _run(tmp, cfg, routes)
    assert rc == 0, (rc, text)
    assert len(seen) == len(placed) == 2, (rc, text, seen, len(placed))
    for reason, worst, actual in seen:
        assert reason == "" and actual > 0, (reason, actual)
        # Худший устанавливаемый образ не меньше фактического: допуск считает оба.
        assert worst >= actual, (worst, actual)
    # Каждый допуск сверялся с байтами именно того образа, что был установлен.
    assert [len(b) for b in placed] == [s[2] for s in seen], (placed, seen)
    assert len(placed[-1]) == (out / "update_log.md").stat().st_size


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
    read = W._PublicationArea.read

    def denied(area, path, **kwargs):
        if Path(path).name == "update_log.md":
            raise PermissionError(errno.EACCES, "не прочитан")
        return read(area, path, **kwargs)

    with patch.object(W._PublicationArea, "read", denied):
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


# --------------------------------------------------------------------------- B03
# Порядок публикации отчёта и состояния (ADR-070 п. 11, ADR-073 п. 2, 3 и 10).
# Итоговые байты финального журнала не отличают правильный порядок от единственной
# замены над неподтверждённым курсором, поэтому здесь трассируются сами мутации.

def _state_paths(project: Path) -> dict:
    """Локальное состояние Apply: кэш страниц, seeds и курсор продолжения.

    Пути берутся из движка, а не переписываются литералами: переезд файла обязан
    уронить проверку, а не оставить её смотреть в несуществующий путь.
    """
    W = _w()
    return {"cache": project / W.PAGE_CACHE, "seeds": project / W.SEEDS_CACHE,
            "cursor": project / W.STATE_DIR / "web_cursor.json"}


def _state_bytes(project: Path) -> dict:
    return {key: (path.read_bytes() if path.exists() else None)
            for key, path in _state_paths(project).items()}


def _trace_mutations() -> tuple:
    """Мутации в фактическом порядке: `(имя файла, байты)`; байты — только у журнала."""
    events: list = []

    def hook(actual, src, dst):
        name = Path(dst).name
        events.append((name, Path(src).read_bytes() if name == "update_log.md" else None))
        return actual(src, dst)

    return events, _on_replace(hook)


def _journals(events: list) -> list:
    return [data.decode("utf-8") for name, data in events if name == "update_log.md"]


def _tail(text: str) -> list:
    return [line for line in text.splitlines() if line.startswith("**")]


# Незавершённый цикл seed: `Stop: source-pages` и ненулевой `Next`. Один seed с
# `max_pages: 1` не добирает второй адрес списка, поэтому продолжение обязано быть.
_PARTIAL_CFG = ("web:\n  schema: 2\n  pages:\n"
                "    - url: https://site.example/\n      trusted: true\n      depth: 1\n"
                "      width: 3\n      max_pages: 1\n"
                "    - url: https://site.example/a\n      trusted: true\n      depth: 0\n"
                "      width: 0\n      max_pages: 1\n")
_PARTIAL_ROUTES = {"https://site.example/": _page_links("/a", "/self"),
                   "https://site.example/self": _page_links("/", "/self"),
                   "https://site.example/a": _page_links("/b", "/"),
                   "https://site.example/b": _page_links("/a", "/")}


@test
def test_web_report_previous_image_byte_boundaries(tmp: Path):
    """Read a previous journal from disk and check real Stop/Continuation bytes."""
    cfg, routes = _cfg(0, 0), {SEED: _page_links()}
    for compact in (False, True):
        argv = ("--apply", "--compact-report") if compact else ("--apply",)
        root = tmp / str(compact)
        rc, out, text = _run(root, cfg, routes, argv=argv)
        assert rc == 0, text
        journal = out / "update_log.md"
        original = journal.read_bytes()
        old_stop = b"**Stop:** -\n"
        stopped = "**Stop:** report-budget\n**Continuation:** не подтверждено этим отчётом\n"
        assert old_stop in original and b"**Next:**" not in original
        padding = 20_000_000 - len(original.replace(old_stop, stopped.encode()))
        for over in (1, 0):
            # A persisted legacy URL makes the byte edge independent of the row limit.
            previous = original.replace(SEED.encode(), SEED.encode() + b"x" * (padding + over))
            journal.write_bytes(previous)
            state = _state_bytes(root / "p")
            asked = []
            events, trace = _trace_mutations()
            with trace:
                rc, _, text = _run(root, cfg, routes, argv=argv, log=asked)
            assert not asked, asked
            if over:
                assert rc == 2 and "report-too-large" in text, text
                assert not events and journal.read_bytes() == previous
                assert _state_bytes(root / "p") == state
            else:
                assert rc == 0 and "Stop: report-budget" in text, text
                images = [data for name, data in events if name == journal.name]
                expected = previous.replace(old_stop, stopped.encode())
                assert len(expected) == 20_000_000
                assert len(images) == 1 and images[0] == expected
                assert journal.read_bytes() == expected and b"**Next:**" not in expected


@test
def test_web_report_final_image_byte_boundaries(tmp: Path):
    """Оба формата: больший образ ровно 20 МБ допускается, +1 Б не меняет журнал и state."""
    W = _w()
    state_parts = W.SiteMirror.state_parts
    for compact in (False, True):
        argv = ("--apply", "--compact-report") if compact else ("--apply",)
        for long_next in (False, True):
            # В одном случае больше Continuation, в другом — настоящий Next.
            next_url = SEED + ("a" * 80 if long_next else "a")
            cfg = _PARTIAL_CFG.replace(SEED + "a\n", next_url + "\n")
            routes = {**_PARTIAL_ROUTES, next_url: _PARTIAL_ROUTES[SEED + "a"]}
            root = tmp / f"{compact}-{long_next}"
            events, tracer = _trace_mutations()
            with tracer:
                rc, _, text = _run(root / "baseline", cfg, routes, argv=argv)
            assert rc == 0, text
            interim, final = [data for name, data in events if name == "update_log.md"]
            assert b"**Continuation:**" in interim and b"**Next:**" not in interim
            assert f"**Next:** {next_url}\n".encode() in final
            assert (len(final) > len(interim)) == long_next and len(final) != len(interim)
            state_names = {p.name for p in _state_paths(root / "baseline" / "p").values()}

            for over in (0, 1):
                padding = 20_000_000 + over - max(len(interim), len(final))
                sizes = []
                state_writes = []

                def padded_parts(mirror):
                    head, table = state_parts(mirror)
                    return [*head, "x" * (padding - 1)], table

                def replace(actual, src, dst):
                    name = Path(dst).name
                    if name == "update_log.md":
                        sizes.append(Path(src).stat().st_size)
                    elif name in state_names:
                        state_writes.append(name)
                    return actual(src, dst)

                with patch.object(W.SiteMirror, "state_parts", padded_parts), _on_replace(replace):
                    rc, _, text = _run(root / str(over), cfg, routes, argv=argv)
                if over:
                    assert rc == 2 and "report-too-large" in text, text
                    assert "байт 20000001 из 20000000" in text, text
                    assert not sizes and not state_writes, (sizes, state_writes)
                else:
                    assert rc == 0, text
                    assert sizes == [len(interim) + padding, len(final) + padding], sizes
                    assert max(sizes) == 20_000_000 and set(state_writes) == state_names


@test
def test_web_apply_publishes_interim_then_state_then_final_report(tmp: Path):
    """Успешный Apply: ровно две замены, состояние между ними, `Next` после подтверждения."""
    events, tracer = _trace_mutations()
    with tracer:
        rc, out, text = _run(tmp, _PARTIAL_CFG, _PARTIAL_ROUTES)
    assert rc in (0, 1), text
    names = [name for name, _ in events]
    journals = _journals(events)
    assert len(journals) == 2, f"успех обязан дать ровно две замены: {names}"
    interim, final = journals
    assert "**Continuation:**" in interim and "**Next:**" not in interim, _tail(interim)
    assert "**Next:**" in final and "**Continuation:**" not in final, _tail(final)
    first, last = names.index("update_log.md"), len(names) - 1 - names[::-1].index("update_log.md")
    between = set(names[first + 1:last])
    # Имена берутся из движка: часть тестов part_288 переопределяет пути состояния,
    # поэтому литерал «web_seeds.json» проверял бы совпадение строк, а не порядок записей.
    paths = _state_paths(tmp / "p")
    expected = {Path(path).name for path in paths.values()}
    assert expected <= between, names
    assert len(names) - 1 - names[::-1].index(Path(paths["cursor"]).name) == last - 1, names
    cursor = json.loads(paths["cursor"].read_text(encoding="utf-8"))
    # Ровно подтверждённый целый курсор: успешный Apply обязан записать именно его,
    # иначе `Next` обещал бы продолжение с позиции, которой нет в состоянии.
    assert isinstance(cursor["next_seed"], int) and not isinstance(cursor["next_seed"], bool)
    assert cursor["next_seed"] >= 1, cursor
    assert "interrupted" not in cursor, cursor
    # ADR-070 п. 11: позиция повтора называется только после подтверждения курсора.
    assert "курсор сохранён" in text, _tail(final)
    assert f"**Next:** https://site.example/a" in final, _tail(final)
    assert final == (out / "update_log.md").read_text(encoding="utf-8")
    # Первый Stop сообщается один раз и не подменяется: счётчики и Stop совпадают.
    assert [line for line in _tail(interim) if line.startswith("**Stop:**")] == \
        [line for line in _tail(final) if line.startswith("**Stop:**")], (_tail(interim), _tail(final))


@test
def test_web_apply_refusal_by_rows_and_bytes_keeps_journal_and_state(tmp: Path):
    """Отказ по числу строк и по байтам: до мутаций, прежние журнал, кэш и курсор целы, RC2.

    ADR-073 п. 2: решение об отказе выносит точная сверка до записи. Границы проверяются
    независимо: по числу строк и по байтам. Байтовый порог берётся от фактического
    прежнего образа плюс один байт, чтобы начальный образ проходил, а новый — нет.
    """
    W = _w()
    cfg, routes = _cfg(1, 2), {SEED: _page_links("/a", "/b"), SEED + "a": _page_links(),
                               SEED + "b": _page_links()}
    rc, out, text = _run(tmp, cfg, routes)
    assert rc == 0, text
    project = tmp / "p"
    journal_before = (out / "update_log.md").read_bytes()
    state_before = _state_bytes(project)
    cases = (("REPORT_ROWS_MAX", 2), ("REPORT_BYTES_MAX", len(journal_before) + 1))
    for attr, limit in cases:
        events, tracer = _trace_mutations()
        with patch.object(W, attr, limit), tracer:
            rc, _out, text = _run(tmp, cfg, routes)
        assert rc == 2, (attr, limit, text)
        assert "report-too-large" in text, (attr, limit, text)
        assert not _journals(events), (attr, [e[0] for e in events])
        assert (out / "update_log.md").read_bytes() == journal_before, attr
        assert _state_bytes(project) == state_before, attr


@test
def test_web_apply_cache_refusal_leaves_interim_without_next(tmp: Path):
    """Отказ итогового кэша: промежуточный образ без `Next`, курсор не записан, RC2.

    ADR-070 п. 11: при отказе итогового кэша запись курсора не вызывается, его прежние
    байты сохраняются, финальная замена не запускается. Сбой не обязан выглядеть
    завершённой синхронизацией.
    """
    W = _w()
    cfg, routes = _cfg(1, 2), {SEED: _page_links("/a", "/b"), SEED + "a": _page_links(),
                               SEED + "b": _page_links()}
    rc, out, text = _run(tmp, cfg, routes)
    assert rc == 0, text
    project = tmp / "p"
    state_before = _state_bytes(project)
    events, tracer = _trace_mutations()
    with patch.object(W, "save_cache", side_effect=OSError(errno.ENOSPC, "injected")), tracer:
        rc, _out, text = _run(tmp, cfg, routes)
    assert rc == 2, text
    journals = _journals(events)
    assert len(journals) == 1, [e[0] for e in events]
    assert "**Continuation:**" in journals[0] and "**Next:**" not in journals[0], _tail(journals[0])
    assert "курсор не записан" in text, text
    state_after = _state_bytes(project)
    assert state_after["cursor"] == state_before["cursor"], "отказ кэша сдвинул курсор"
    assert state_after["cache"] == state_before["cache"], "отказ кэша изменил кэш"


@test
def test_web_apply_cursor_unconfirmed_leaves_interim_without_next(tmp: Path):
    """Неподтверждённый курсор: финальная замена не запускается, `Next` не появляется, RC2.

    ADR-070 п. 11: поглощённая ошибка и значение по умолчанию при чтении фиксацию не
    подтверждают. Вне карантина `save_cursor` возвращается `False`, а не бросает, поэтому
    проверка строится на неотрицательном чтении, а не на исключении. Курсор удаляется
    заранее: иначе прежняя запись индекса 0 совпала бы с ожидаемой и подтвердила бы
    несуществующую фиксацию. Прогон взят с настроенным Stop и ненулевым продолжением:
    именно он раньше всех печатал «курсор сохранён» до всякого подтверждения.
    """
    W = _w()
    rc, out, text = _run(tmp, _PARTIAL_CFG, _PARTIAL_ROUTES)
    assert rc in (0, 1), text
    cursor_path = _state_paths(tmp / "p")["cursor"]
    assert cursor_path.is_file(), "штатный прогон обязан оставить курсор"
    cursor_path.unlink()
    events, tracer = _trace_mutations()
    with patch.object(W, "save_cursor", return_value=False), tracer:
        rc, _out, text = _run(tmp, _PARTIAL_CFG, _PARTIAL_ROUTES)
    assert rc == 2, text
    journals = _journals(events)
    assert len(journals) == 1, [e[0] for e in events]
    assert "**Continuation:**" in journals[0] and "**Next:**" not in journals[0], _tail(journals[0])
    assert "курсор не подтверждён" in text, text
    # ADR-070 п. 11: первая причина Stop сообщается один раз и не подменяется сбоем
    # подтверждения курсора. ADR-073 п. 3 задаёт то же для `report-budget`.
    assert "Stop: source-pages" in text and "Stop: cursor-unconfirmed" not in text, text
    assert "курсор сохранён" not in text, \
        f"неподтверждённый курсор назван сохранённым:\n{text}"
    assert not cursor_path.exists(), "курсор заявлен подтверждённым без записи"


@test
def test_web_apply_cursor_write_failed_with_matching_stale_index(tmp: Path):
    """Провал записи при совпадении старого индекса: Next запрещён, первый Stop цел, RC2.

    ADR-070 п. 11: для `Next` обязательны и успех записи, и строгое подтверждение.
    Провал `save_cursor` (`False`) не подтверждает фиксацию никогда, даже когда файл
    остался нетронутым и его индекс совпал бы с ожидаемым: молчаливая замена не
    двигает курсор, и `Next` вёл бы продолжение от неподтверждённой позиции. Фикстура
    реальная: штатный прогон оставляет курсор на цели, затем запись подменяется так,
    чтобы она падала, не трогая файл.
    """
    W = _w()
    rc, _out, text = _run(tmp, _PARTIAL_CFG, _PARTIAL_ROUTES)
    assert rc in (0, 1), text
    project = tmp / "p"
    cursor_path = _state_paths(project)["cursor"]
    expected = json.loads(cursor_path.read_text(encoding="utf-8"))["next_seed"]
    journal_before = (_out / "update_log.md").read_bytes()
    state_before = _state_bytes(project)
    events, tracer = _trace_mutations()
    with patch.object(W, "save_cursor", return_value=False), tracer:
        rc, out2, text = _run(tmp, _PARTIAL_CFG, _PARTIAL_ROUTES)
    assert rc == 2, text
    journals = _journals(events)
    assert len(journals) == 1, [e[0] for e in events]
    assert "**Continuation:**" in journals[0] and "**Next:**" not in journals[0], _tail(journals[0])
    # Установлен промежуточный образ без `Next`; прежний полный образ перезаписан.
    assert (out2 / "update_log.md").read_text(encoding="utf-8") == journals[0]
    assert journal_before != journals[0].encode("utf-8")
    # Первый Stop сообщается один раз и не подменяется отказом подтверждения.
    assert "Stop: source-pages" in text and "Stop: cursor-unconfirmed" not in text, text
    assert "курсор не подтверждён" in text, text
    assert "курсор сохранён" not in text, text
    # Курсорные байты целы: совпадение индекса ничего не подтверждает. Кэш и seeds
    # фиксируются до курсора штатным порядком ADR-070 п. 11 и не обязаны быть
    # побайтово прежними: повторный обход записывает те же страницы.
    assert _state_bytes(project)["cursor"] == state_before["cursor"], \
        "провальная запись изменила байты курсора"
    assert json.loads(cursor_path.read_text(encoding="utf-8"))["next_seed"] == expected


@test
def test_web_apply_cursor_oserror_with_matching_stale_index(tmp: Path):
    """`OSError` записи при совпадении старого индекса: тот же отказ, первый Stop цел, RC2.

    Тот же контракт, что и для `False`, но на исключении: провал записи не подтверждён
    даже тогда, когда файл нетронут и подтверждённое чтение совпало бы по индексу.
    """
    W = _w()
    rc, _out, text = _run(tmp, _PARTIAL_CFG, _PARTIAL_ROUTES)
    assert rc in (0, 1), text
    project = tmp / "p"
    cursor_path = _state_paths(project)["cursor"]
    expected = json.loads(cursor_path.read_text(encoding="utf-8"))["next_seed"]
    state_before = _state_bytes(project)
    events, tracer = _trace_mutations()
    with patch.object(W, "save_cursor", side_effect=OSError(errno.EIO, "injected")), tracer:
        rc, _out, text = _run(tmp, _PARTIAL_CFG, _PARTIAL_ROUTES)
    assert rc == 2, text
    journals = _journals(events)
    assert len(journals) == 1, [e[0] for e in events]
    assert "**Continuation:**" in journals[0] and "**Next:**" not in journals[0], _tail(journals[0])
    assert "Stop: source-pages" in text and "Stop: cursor-unconfirmed" not in text, text
    assert "курсор не подтверждён" in text, text
    assert "курсор сохранён" not in text, text
    assert _state_bytes(project)["cursor"] == state_before["cursor"], \
        "исключение записи изменило байты курсора"
    assert json.loads(cursor_path.read_text(encoding="utf-8"))["next_seed"] == expected


@test
def test_web_apply_cursor_corrupt_read_refuses_next(tmp: Path):
    """Повреждённое чтение подтверждения: нецелое значение Next не подтверждает, RC2.

    ADR-070 п. 11: `Next` обещает продолжение от перечитанного целого числа. Строка,
    float, `bool` и метка `interrupted` подтверждением не являются. Фикстура реальная:
    запись курсора проходит как штатная (возвращает успех), но файл остаётся
    повреждённым, поэтому подтверждение обязано отказать, даже когда запись
    прошла успешно.
    """
    W = _w()
    rc, _out, text = _run(tmp, _PARTIAL_CFG, _PARTIAL_ROUTES)
    assert rc in (0, 1), text
    project = tmp / "p"
    cursor_path = _state_paths(project)["cursor"]
    cursor_path.unlink()
    events, tracer = _trace_mutations()
    with tracer:
        rc, _out, text = _run(tmp, _PARTIAL_CFG, _PARTIAL_ROUTES)
    assert rc in (0, 1), text
    # Штатный прогон подтвердил курсор записанным целым; теперь подменяем файл
    # непредставимыми для подтверждения значениями и оставляем его повреждённым
    # через штатную запись (no-op), чтобы до подтверждённого чтения дошёл именно
    # повреждённый образ.
    expected = json.loads(cursor_path.read_text(encoding="utf-8"))["next_seed"]
    good = cursor_path.read_bytes()
    cases = (json.dumps({"next_seed": str(expected)}),
             json.dumps({"next_seed": float(expected)}),
             json.dumps({"next_seed": True}),
             json.dumps({"next_seed": expected, "interrupted": True}))
    for data in cases:
        cursor_path.write_text(data, encoding="utf-8")
        events, tracer = _trace_mutations()
        with patch.object(W, "save_cursor", return_value=True), tracer:
            rc, _out, text = _run(tmp, _PARTIAL_CFG, _PARTIAL_ROUTES)
        assert rc == 2, (data, text)
        journals = _journals(events)
        assert len(journals) == 1, (data, [e[0] for e in events])
        assert "**Continuation:**" in journals[0] and "**Next:**" not in journals[0], \
            (data, _tail(journals[0]))
        assert "курсор не подтверждён" in text, (data, text)
        assert "курсор сохранён" not in text, (data, text)
        # Первый Stop сохраняется: подтверждение курсора его не подменяет.
        assert "Stop: source-pages" in text and "Stop: cursor-unconfirmed" not in text, \
            (data, text)
        assert cursor_path.read_text(encoding="utf-8") == data, \
            f"подтверждение повреждённого чтения изменило курсор: {data}"
        cursor_path.write_bytes(good)


def _assert_non_object_cursor_refuses_next(tmp: Path, payload: str):
    W = _w()
    cursor_path = _state_paths(tmp / "p")["cursor"]
    confirm = W._cursor_confirmed

    def replace_before_confirmation(idx):
        saved = json.loads(cursor_path.read_text(encoding="utf-8"))
        assert type(saved["next_seed"]) is int and saved["next_seed"] == idx
        assert saved.get("interrupted") is not True
        cursor_path.write_text(payload, encoding="utf-8")
        return confirm(idx)

    events, tracer = _trace_mutations()
    with patch.object(W, "_cursor_confirmed", side_effect=replace_before_confirmation), tracer:
        rc, out, text = _run(tmp, _PARTIAL_CFG, _PARTIAL_ROUTES)

    assert rc == 2, text
    assert cursor_path.read_text(encoding="utf-8") == payload
    journals = _journals(events)
    assert len(journals) == 1, [e[0] for e in events]
    assert (out / "update_log.md").read_text(encoding="utf-8") == journals[0]
    assert "**Continuation:**" in journals[0] and "**Next:**" not in journals[0]
    assert [line.split("Stop: ", 1)[1] for line in text.splitlines() if "Stop: " in line] == [
        "source-pages"
    ], text
    assert "курсор не подтверждён" in text and "курсор сохранён" not in text, text
    assert "Traceback" not in text, text


@test
def test_web_apply_cursor_confirmation_rejects_array(tmp: Path):
    _assert_non_object_cursor_refuses_next(tmp, "[]")


@test
def test_web_apply_cursor_confirmation_rejects_null(tmp: Path):
    _assert_non_object_cursor_refuses_next(tmp, "null")


@test
def test_web_apply_final_report_refusal_keeps_interim_and_cursor(tmp: Path):
    """Отказ финального отчёта: промежуточный образ цел, подтверждённый курсор не откатывается, RC2.

    ADR-070 п. 11: отказ финального отчёта после подтверждения курсора оставляет
    промежуточный образ побайтово прежним; курсор и зафиксированный комплект не
    откатываются.
    """
    W = _w()
    rc, out, text = _run(tmp, _PARTIAL_CFG, _PARTIAL_ROUTES)
    assert rc in (0, 1), text
    project = tmp / "p"
    state_before = _state_bytes(project)
    seen: list = []

    def hook(actual, src, dst):
        if Path(dst).name == "update_log.md":
            seen.append(Path(src).read_bytes())
            if len(seen) == 2:
                raise W._DiskLimit()
        return actual(src, dst)

    with _on_replace(hook):
        rc, _out, text = _run(tmp, _PARTIAL_CFG, _PARTIAL_ROUTES)
    assert rc == 2, text
    assert len(seen) == 2, "финальная замена не была попытана"
    interim = (out / "update_log.md").read_bytes()
    assert interim == seen[0], "отказ финального отчёта изменил установленный образ"
    assert "**Continuation:**" in interim.decode("utf-8")
    assert "**Next:**" not in interim.decode("utf-8"), _tail(interim.decode("utf-8"))
    assert _state_bytes(project)["cursor"] == state_before["cursor"], \
        "подтверждённый курсор откатан при отказе финального отчёта"
    assert "не откатывается" in text, text


@test
def test_web_apply_report_budget_leaves_interim_without_next(tmp: Path):
    """`report-budget`: одна замена, `Continuation` без `Next`, состояние зафиксировано, RC0.

    ADR-073 п. 3: при `report-budget` продолжение не подтверждается, `Next` не
    ставится — остаётся метка неподтверждённого продолжения. Финальной замены нет
    вовсе: промежуточный образ и есть итог такого прогона. Остановка — не отказ,
    поэтому RC0 и зафиксированный курсор сохраняются.
    """
    W = _w()
    cfg, routes = _cfg(1, 2), {SEED: _page_links("/a", "/b"), SEED + "a": _page_links(),
                               SEED + "b": _page_links()}
    events, tracer = _trace_mutations()
    with patch.object(W, "REPORT_BYTES_MAX", W.REPORT_SKIP_MAX), tracer:
        rc, out, text = _run(tmp, cfg, routes)
    assert rc == 0, text
    assert "Stop: report-budget" in text, text
    journals = _journals(events)
    assert len(journals) == 1, [e[0] for e in events]
    assert "**Continuation:**" in journals[0] and "**Next:**" not in journals[0], _tail(journals[0])
    assert journals[0] == (out / "update_log.md").read_text(encoding="utf-8")
    assert _state_paths(tmp / "p")["cursor"].is_file(), "остановка не отказ: курсор обязан остаться"


@test
def test_web_report_repeat_on_exactly_100k_rows_adds_no_row(tmp: Path):
    """Повтор допускаемого G-20 ровно на 100 000 строках: ни лишней строки, ни `reserve:<URL>`.

    AC-4 и B03: резерв обязан быть дельтой уже принятой строки. На границе в 100 000
    строк лишний ключ резерва дал бы 100 001 строку и `report-too-large` до первой
    страницы. Байтовый порог поднимается, чтобы проверка проверяла границу строк, а не
    переполнение по байтам: на 100 000 строках G-20 байтовый лимит наступил бы раньше.
    """
    if str(KIT / "tests" / "perf") not in sys.path:
        sys.path.insert(0, str(KIT / "tests" / "perf"))
    import web_100k as G
    W = _w()
    mirror = W.SiteMirror(str(tmp / "нет"))
    budget = W.ReportBudget(mirror, bytes_max=10 ** 9)
    records = list(G.g20_records())
    assert len(records) == W.REPORT_ROWS_MAX, "геометрия G-20 обязана давать ровно 100 000 строк"
    for rec in records:
        assert budget.add(rec) == "", budget.report()
    assert len(budget.rows) == W.REPORT_ROWS_MAX and budget.check() == "", budget.report()
    # Резерв по адресам, уже принятым как строка: строка замещается, а не добавляется,
    # и принятая строка не теряется. Сплошной повтор по всем 100 000 адресам ничего
    # нового про идентичность не говорит, поэтому берутся крайние и равномерная выборка.
    rows_before = len(budget.rows)
    for rec in (records[0], records[-1], *(records[i] for i in range(0, len(records), 10_000))):
        assert budget.reserve(url=rec["url"]) == "", budget.report()
        assert len(budget.rows) == rows_before, "повтор добавил строку сверх принятых"
        assert budget.row_key(rec) in budget.rows, "принятая строка потеряна при резерве"
    assert not [k for k in budget.rows if str(k).startswith("reserve:")], \
        "резерв заведён отдельным ключом, а не дельтой строки"
    # Граница включительная: ещё одна строка сверх принятых — уже отказ.
    assert budget.add(dict(records[0], id="f" * 64)) == "report-too-large"


@test
def test_web_report_prior_physical_bytes_include_diagnostics(tmp: Path):
    """Both formats reject a one-byte overflow outside the parseable table."""
    W = _w()
    cfg, routes = _cfg(0, 0), {SEED: _page_links()}
    for compact in (False, True):
        root = tmp / str(compact)
        argv = ("--apply", "--compact-report") if compact else ("--apply",)
        rc, out, text = _run(root, cfg, routes, argv=argv)
        assert rc == 0, text
        journal = out / "update_log.md"
        original = journal.read_bytes()
        line = "- вложение пропущено: <https://site.example/asset>\n".encode()
        limit = 20_000_000
        repeats, padding = divmod(limit - len(original), len(line))
        diagnostic = line * (repeats - 1) + line[:-2] + b"x" * padding + line[-2:]
        exact = original.replace(b"\n| #", b"\n" + diagnostic + b"| #", 1)
        assert len(exact) == limit
        journal.write_bytes(exact + b"\n")
        before = _state_bytes(root / "p")
        asked = []
        with patch.object(W._PublicationArea, "admit", side_effect=AssertionError("traversed")):
            rc, _, text = _run(root, cfg, routes, argv=argv, log=asked)
        assert rc == 2 and "report-too-large" in text, text
        assert not asked and journal.read_bytes() == exact + b"\n"
        assert _state_bytes(root / "p") == before
        journal.write_bytes(exact)
        rc, _, text = _run(root, cfg, routes, argv=argv, log=asked)
        assert rc == 0 and asked and "report-too-large" not in text, text


@test
def test_web_apply_report_replacement_failure_phases(tmp: Path):
    """Faults on either side of each rename must describe the actual installed image."""
    W = _w()
    physical_check = W._PublicationArea.check
    for replacement in (1, 2):
        for installed in (False, True):
            root = tmp / f"{replacement}-{installed}"
            cfg, routes = _cfg(0, 0), {SEED: _page_links()}
            rc, out, text = _run(root, cfg, routes)
            assert rc == 0, text
            # Windows TEMP can use an 8.3 alias while the publication area uses the long name.
            journal = (out / "update_log.md").resolve(strict=True)
            old = journal.read_bytes()
            project = root / "p"
            before = _state_bytes(project)
            images = []
            state_at_failure = []
            in_replace = False

            def check(area, path):
                checked = physical_check(area, path)
                if in_replace and len(images) == replacement and Path(path).samefile(journal):
                    if (journal.read_bytes() == images[-1]) == installed:
                        state_at_failure.append(_state_bytes(project))
                        raise OSError("injected report validation fault")
                return checked

            def hook(actual, src, dst):
                nonlocal in_replace
                if Path(dst).name != journal.name or not Path(dst).samefile(journal):
                    return actual(src, dst)
                images.append(Path(src).read_bytes())
                in_replace = True
                try:
                    return actual(src, dst)
                finally:
                    in_replace = False

            with patch.object(W._PublicationArea, "check", check), _on_replace(hook):
                rc, _, text = _run(root, _PARTIAL_CFG, _PARTIAL_ROUTES)
            assert rc == 2 and len(images) == replacement and len(state_at_failure) == 1, text
            previous = old if replacement == 1 else images[0]
            assert journal.read_bytes() == (images[-1] if installed else previous)
            assert _state_bytes(project) == state_at_failure[0]
            assert ("замена выполнена" in text) == installed, text
            assert ("замена не выполнена" in text) != installed, text
            if replacement == 1:
                assert _state_bytes(project) == before
            else:
                assert b"**Continuation:**" in images[0] and b"**Next:**" in images[1]
                assert _state_bytes(project)["cursor"] != before["cursor"]
                assert _state_bytes(project)["cache"] != before["cache"]


def _prior_rows_journal(text: str, physical: int) -> bytes:
    """Прежний журнал ровно с `physical` физическими строками под одним ID.

    Шапка и отбивка берутся из фактического журнала прогона, а не сочиняются: строка
    сериализуется тем же форматом, что пишет движок. Данные строки укорочены по
    образцу (короткий допустимый ID, адрес и путь), иначе 100 000 строк перешагнули
    бы байтовый порог и отказ пошёл бы не по строкам. Все `physical` строк таблицы --
    чистые повторы одного и того же ID, без legacy-строк: `previous()` сворачивает их
    в одну запись, поэтому пропуск отказа доказывал бы учёт после дедупликации.
    """
    lines = text.splitlines()
    sep = next(i for i, line in enumerate(lines) if line.startswith("|---"))
    sample = lines[sep + 1]
    cells = [c.strip() for c in sample.strip().strip("|").split("|")]
    assert len(cells) == 9, cells
    cells[1], cells[2], cells[6] = "a" * 8, "u", "p"
    if sample.startswith("| "):
        row = "| " + " | ".join(cells) + " |"
    else:
        row = "|" + "|".join(cells) + "|"
    assert [c.strip() for c in row.strip().strip("|").split("|")] == cells
    return ("\n".join([*lines[:sep + 1], *([row] * physical)]) + "\n").encode("utf-8")


@test
def test_web_report_prior_physical_rows_count_before_dedup(tmp: Path):
    """Физические строки прежнего журнала считаются до дедупликации и до разбора хвоста.

    AC-4 и B03-r7: 100 000 физических строк проходят, 100 001 -- отказ `report-too-large`
    до сети, кэша, курсора и любой замены. Повтор одного и того же ID не спасает:
    дедупликация `previous()` не меняет того, что журнал пишется физическими строками.
    Фикстура заведомо ниже 20 МиБ, поэтому отказ идёт именно по строкам, а не байтам.
    Проверяются обе устанавливаемые формы.
    """
    W = _w()
    assert W.REPORT_ROWS_MAX == 100_000
    cfg, routes = _cfg(0, 0), {SEED: _page_links()}
    for compact in (False, True):
        argv = ("--apply", "--compact-report") if compact else ("--apply",)
        for physical in (W.REPORT_ROWS_MAX, W.REPORT_ROWS_MAX + 1):
            root = tmp / f"{compact}-{physical}"
            rc, out, text = _run(root, cfg, routes, argv=argv)
            assert rc == 0, text
            journal = out / "update_log.md"
            fixture = _prior_rows_journal(journal.read_text(encoding="utf-8"), physical)
            assert len(fixture) < 20_000_000, "фикстура обязана отказывать по строкам, а не байтам"
            journal.write_bytes(fixture)
            # Дедупликация действительно сворачивает фикстуру в одну строку: иначе
            # проверка не отличала бы физический счёт от счёта после дедупликации.
            assert len(W.SiteMirror(str(out)).previous()) == 1
            before = _state_bytes(root / "p")
            asked: list = []
            events, tracer = _trace_mutations()
            with tracer:
                rc, _, text = _run(root, cfg, _AskedRoutes(routes, asked), argv=argv)
            if physical > W.REPORT_ROWS_MAX:
                assert rc == 2 and "report-too-large" in text, text
                assert f"строк {physical} из {W.REPORT_ROWS_MAX}" in text, text
                assert not asked, f"отказ по строкам тронул сеть: {asked}"
                assert not _journals(events), "отказ по строкам выполнил замену журнала"
                assert journal.read_bytes() == fixture, "отказ по строкам изменил журнал"
                assert _state_bytes(root / "p") == before, "отказ по строкам тронул кэш или курсор"
            else:
                assert rc == 0 and "report-too-large" not in text, text
                assert asked, "ровно предельное число строк не допустило работу"


@test
def test_web_report_prior_rows_count_legacy_and_diagnostics(tmp: Path):
    """Граница строк сохраняет прежний разбор: legacy-строки считаются, блок -- нет.

    Отдельно от точной границы `N`/`N+1`: пять ячеек прежнего плоского журнала остаются
    физическими строками таблицы и входят в счёт, а строка диагностического блока
    строкой таблицы не является. Порог занижается до числа строк фикстуры: отказ обязан
    назвать ровно их число, без диагностической строки и без учёта дедупликации ID.
    """
    W = _w()
    cfg, routes = _cfg(0, 0), {SEED: _page_links()}
    rc, out, text = _run(tmp, cfg, routes)
    assert rc == 0, text
    journal = out / "update_log.md"
    base = _prior_rows_journal(journal.read_text(encoding="utf-8"), 2).decode("utf-8")
    lines = base.splitlines()
    sep = next(i for i, line in enumerate(lines) if line.startswith("|---"))
    legacy = "| PRJ-A-1 | 2026-01-01 | Open | old.md | x |"
    diagnostic = "- вложение пропущено: <https://site.example/asset>"
    # 2 строки с одним ID + 3 legacy-строки = 5 физических строк таблицы; диагностическая
    # строка вне таблицы в счёт не входит.
    fixture = "\n".join([*lines[:sep + 1], diagnostic, *lines[sep + 1:],
                         legacy, legacy, legacy]) + "\n"
    journal.write_bytes(fixture.encode("utf-8"))
    assert len(W.SiteMirror(str(out)).state_cells()) == 5
    assert len(W.SiteMirror(str(out)).previous()) == 1, "legacy не должен попадать в слияние"
    before = _state_bytes(tmp / "p")
    asked: list = []
    events, tracer = _trace_mutations()
    with patch.object(W, "REPORT_ROWS_MAX", 4), tracer:
        rc, _, text = _run(tmp, cfg, _AskedRoutes(routes, asked))
    assert rc == 2 and "report-too-large" in text, text
    assert "строк 5 из 4" in text, text
    assert not asked and not _journals(events), (asked, [e[0] for e in events])
    assert _state_bytes(tmp / "p") == before


def _prior_saved_cell_journal(text: str, index: int, value: str) -> bytes:
    """Прежний журнал, у которого сохранённая ячейка `index` равна `value`.

    Строки сериализуются тем же форматом, что пишет движок (обычный или компактный),
    поэтому фикстура неотличима от журнала предыдущего прогона. Ячейка берётся уже
    разобранной, поэтому значение с буквальным `|` даёт ровно тот сдвиг полей, что
    перечитывание увидит на диске.
    """
    lines = text.splitlines()
    sep = next(i for i, line in enumerate(lines) if line.startswith("|---"))
    rebuilt = []
    for index_line, line in enumerate(lines):
        cells = ([c.strip() for c in line.strip().strip("|").split("|")]
                 if line.startswith("|") and not line.startswith("|---") else None)
        if index_line <= sep or cells is None or len(cells) != 9:
            rebuilt.append(line)
            continue
        cells[index] = value
        rebuilt.append(("| " + " | ".join(cells) + " |") if line.startswith("| ")
                       else "|" + "|".join(cells) + "|")
    return ("\n".join(rebuilt) + "\n").encode("utf-8")


def _prior_saved_query_journal(text: str, query: str) -> bytes:
    """Прежний журнал, у которого сохранённая ячейка `Query` равна `query`."""
    return _prior_saved_cell_journal(text, 3, query)


@test
def test_web_report_prior_saved_query_unrepresentable(tmp: Path):
    """Сохранённый `Query` длиннее 16 знаков: отказ до сети, кэша и замены, в обеих формах.

    AC-3 и B03-r8: `SiteMirror.row_cells` усекает `Query` до `REPORT_QUERY_MAX`, и
    перечитывание прежнего журнала с более длинным значением молчаливо потеряло бы
    различие двух страниц. Поэтому `report-row-unrepresentable` обязан прозвучать до
    первого запроса, до записи кэша и курсора и до любой замены журнала, одинаково в
    обычном и компактном режимах: это перечитывание прежнего образа, а не новое
    ограничение записи. Граница проверяется на 16 (проходит) и 17 (отказ). Сообщение
    не раскрывает сохранённое значение и не расширяет дайджест.
    """
    W = _w()
    assert W.REPORT_QUERY_MAX == 16
    cfg, routes = _cfg(0, 0), {SEED: _page_links()}
    for compact in (False, True):
        argv = ("--apply", "--compact-report") if compact else ("--apply",)
        for extra in (0, 1):
            query = "a" * (W.REPORT_QUERY_MAX + extra)
            root = tmp / f"{compact}-{len(query)}"
            rc, out, text = _run(root, cfg, routes, argv=argv)
            assert rc == 0, text
            journal = out / "update_log.md"
            fixture = _prior_saved_query_journal(journal.read_text(encoding="utf-8"), query)
            journal.write_bytes(fixture)
            saved = [cells[3] for cells in W.SiteMirror(str(out)).state_cells()]
            assert saved and all(len(value) == len(query) for value in saved), saved
            before = _state_bytes(root / "p")
            asked: list = []
            events, tracer = _trace_mutations()
            with tracer:
                rc, _, text = _run(root, cfg, _AskedRoutes(routes, asked), argv=argv)
            if extra:
                assert rc == 2 and "report-row-unrepresentable" in text, text
                assert query not in text, "отказ раскрыл сохранённое значение"
                assert not asked, f"отказ по сохранённому полю тронул сеть: {asked}"
                assert not _journals(events), "отказ по сохранённому полю заменил журнал"
                assert journal.read_bytes() == fixture, "отказ изменил прежний журнал"
                assert _state_bytes(root / "p") == before, "отказ тронул кэш или курсор"
            else:
                assert rc == 0 and "report-row-unrepresentable" not in text, text
                assert asked, "сохранённый `Query` предельной длины не допустил работу"


@test
def test_web_report_prior_read_is_bounded_without_snapshot(tmp: Path):
    """Прежний журнал читается потоково: пик памяти не зависит от диагностического блока.

    Регрессия `web_fuses_deadline_many_policy_skips_publish_journal_with_bounded_memory`
    (пики 321 715 и 3 822 968 Б на macOS 3.12, 344 021 и 3 827 355 Б на Windows floor):
    второй проход перечитывал промежуточный образ целиком в снимок, и байты сохранённого
    диагностического блока становились пиком памяти. Проверка локальная и без сервера,
    без счётчиков и ссылок из внешней среды: большой синтетический журнал. Порог пика
    строго 1 МиБ не меняется. Сохраняются физическая проверка размера, ограничение
    фактически прочитанных байтов (`MAX + 1`), чтение без перехода по ссылкам,
    разделение UTF-8 и CRLF и различие «нечитаем» / «отсутствует».
    """
    import tracemalloc

    W = _w()
    assert W.REPORT_BYTES_MAX == 20_000_000
    project = tmp / "p"
    out = project / "Sources" / "Web"
    (project / ".aurora" / "state").mkdir(parents=True)
    (project / ".aurora" / "cache").mkdir(parents=True)
    out.mkdir(parents=True)
    journal = out / "update_log.md"
    columns = list(W.SiteMirror.columns)
    header = ["<!-- banner -->", "**Sync Date:** 2026-01-01", "**Pages:** 1",
              "**Attachments:** 0", "**Stop:** -", "",
              "| " + " | ".join(columns) + " |", "|" + "---|" * len(columns)]
    row_cells = ["1", "a" * 8, "https://site.example/", "b" * 16,
                 "no", "0", "-", "страница/index.md", "ok"]
    row = "| " + " | ".join(row_cells) + " |"
    diagnostic = "- вложение пропущено: <https://site.example/asset>\n"
    repeats = (3 * 2**20) // len(diagnostic)
    journal.write_bytes(("\n".join(header) + "\n" + diagnostic * repeats + row + "\n").encode("utf-8"))
    assert journal.stat().st_size > 3 * 2**20, journal.stat().st_size

    def read_cells():
        with _in_project(project):
            area = W._PublicationArea(str(out))
            try:
                area.admit()
                mirror = W._BoundedReportMirror(str(out), area)
                tracemalloc.start()
                tracemalloc.reset_peak()
                before = tracemalloc.get_traced_memory()[0]
                try:
                    rows = mirror.state_cells()
                finally:
                    peak = tracemalloc.get_traced_memory()[1] - before
                    tracemalloc.stop()
                return rows, peak
            finally:
                area.close()

    rows, peak = read_cells()
    assert peak < 2**20, f"пик памяти зависит от диагностического блока: {peak}"
    assert len(rows) == 1 and rows[0][1] == "a" * 8, rows
    assert rows[0][7] == "страница/index.md", "UTF-8 путь испорчен потоковым чтением"

    # То же содержимое с CRLF: прежнее поведение `open(..., encoding=...)` сохранено.
    crlf = journal.read_bytes().replace(b"\n", b"\r\n")
    journal.write_bytes(crlf)
    crlf_rows, crlf_peak = read_cells()
    assert crlf_rows == rows, (crlf_rows, rows)
    assert crlf_peak < 2**20, crlf_peak

    # Отсутствует -- пустой разбор; нечитаем или по ссылке -- OSError, а не пустой результат.
    journal.unlink()
    with _in_project(project):
        area = W._PublicationArea(str(out))
        try:
            area.admit()
            assert W._BoundedReportMirror(str(out), area).state_cells() == []
        finally:
            area.close()
    outside = tmp / "вне-зеркала.md"
    outside.write_bytes(b"| x | y | z | w | v | u | t | s | r |\n")
    journal.symlink_to(outside)
    with _in_project(project):
        area = W._PublicationArea(str(out))
        try:
            try:
                W._BoundedReportMirror(str(out), area).state_cells()
            except OSError as exc:
                assert not isinstance(exc, FileNotFoundError), exc
            else:
                raise AssertionError("чтение по ссылке не отклонено")
        finally:
            area.close()
    journal.unlink()
    journal.write_bytes(b"| x | y | z | w | v | u | t | s | r |\n")
    journal.chmod(0)
    try:
        with _in_project(project):
            area = W._PublicationArea(str(out))
            try:
                area.admit()
                try:
                    W._BoundedReportMirror(str(out), area).state_cells()
                except OSError as exc:
                    assert not isinstance(exc, FileNotFoundError), exc
                else:
                    raise AssertionError("нечитаемый журнал не отклонён")
            finally:
                area.close()
    finally:
        journal.chmod(0o600)

    # Ограничение по фактически прочитанному, а не по заявленному размеру.
    with patch.object(W, "REPORT_BYTES_MAX", 1000):
        stream = W._BoundedPriorStream(io.BytesIO(b"y" * 1500))
        try:
            while stream.read(64 * 1024):
                pass
        except W._PriorReportTooLarge as exc:
            assert 1000 < stream.read_total <= 1001, stream.read_total
            assert exc.args[0] == stream.read_total
        else:
            raise AssertionError("фактическое чтение не ограничено MAX + 1")


def _saved_row(cells: list, compact_line: bool) -> str:
    """Строка журнала в том же формате, что пишет движок: обычный или компактный."""
    return ("|" + "|".join(cells) + "|") if compact_line else ("| " + " | ".join(cells) + " |")


def _prior_saved_rows_journal(text: str, extra: list) -> bytes:
    """Прежний журнал с дописанными строками `extra` (списки ячеек, формат как у движка)."""
    lines = text.splitlines()
    compact = any(line.startswith("|") and not line.startswith("| ")
                  for line in lines if line.startswith("|") and not line.startswith("|---"))
    return ("\n".join([*lines, *[_saved_row(cells, compact) for cells in extra]]) + "\n").encode("utf-8")


@test
def test_web_report_prior_saved_pipe_shift_refuses_before_publication(tmp: Path):
    """Буквальный `|` в сохранённых `URL` или `Local Path`: отказ до сети, кэша и замены.

    B03-r9 (AC-3, AC-4): обычный Apply пишет ячейку с U+007C как есть, и перечитывание
    такого журнала даёт десять полей вместо девяти. `cells[3]` перестаёт быть `Query`,
    поэтому правило длины `Query` сдвиг не видит: отказ обязан идти по числу полей.
    Значения подобраны так, что после сдвига ячейка `Query` остаётся короткой. Отказ —
    до сети, кэша и курсора и до любой замены журнала, одинаково в обычном и компактном
    Apply. Сообщение не раскрывает сохранённое значение.
    """
    W = _w()
    assert len(W.SiteMirror.columns) == 9
    cfg, routes = _cfg(1, 2), {SEED: _page_links("/a", "/b"), SEED + "a": _page_links(),
                               SEED + "b": _page_links()}
    for column, value in ((2, "https://site.example/a|b"), (7, "a/index.md|x")):
        for compact in (False, True):
            argv = ("--apply", "--compact-report") if compact else ("--apply",)
            root = tmp / f"{column}-{compact}"
            rc, out, text = _run(root, cfg, routes, argv=argv)
            assert rc == 0, text
            journal = out / "update_log.md"
            fixture = _prior_saved_cell_journal(
                journal.read_text(encoding="utf-8"), column, value)
            journal.write_bytes(fixture)
            cells = W.SiteMirror(str(out)).state_cells()
            assert cells and all(len(row) == 10 for row in cells), cells
            assert all(len(row[3]) <= W.REPORT_QUERY_MAX for row in cells), \
                "сдвиг обязан оставаться невидимым для правила длины `Query`"
            before = _state_bytes(root / "p")
            asked: list = []
            events, tracer = _trace_mutations()
            with tracer:
                rc, _, text = _run(root, cfg, _AskedRoutes(routes, asked), argv=argv)
            assert rc == 2 and "report-row-unrepresentable" in text, (column, compact, text)
            assert value not in text, "отказ раскрыл сохранённое значение"
            assert not asked, f"отказ по сдвигу полей тронул сеть: {asked}"
            assert not _journals(events), "отказ по сдвигу полей заменил журнал"
            assert journal.read_bytes() == fixture, "отказ изменил прежний журнал"
            assert _state_bytes(root / "p") == before, "отказ тронул кэш или курсор"


# ------------------------------------------------------------------ B03-r10
# Структурная разборка строки и порядок допуска двух устанавливаемых образов
# (ADR-070 п. 11, ADR-073 п. 2, 3 и 10; AC-3, AC-4, AC-6).

# Буквальный адрес с U+007C в обычном Apply: строка пишется как есть, поэтому
# итоговый образ перечитывается десятью полями. Фикстура настоящая: прогон, а не
# сочинённый журнал.
_PIPE_CFG = ("web:\n  schema: 2\n  pages:\n"
             "    - url: https://site.example/\n      trusted: true\n      depth: 1\n"
             "      width: 3\n      max_pages: 1\n"
             "    - url: https://site.example/a|b\n      trusted: true\n      depth: 0\n"
             "      width: 0\n      max_pages: 1\n")
_PIPE_ROUTES = {"https://site.example/": _page_links("/a|b", "/self"),
                "https://site.example/self": _page_links("/", "/self"),
                "https://site.example/a|b": _page_links("/b", "/"),
                "https://site.example/b": _page_links("/a|b", "/")}

# Ровно те байты, что названы в мандате: компактная строка с пустым замыкающим
# полем. Прежняя разборка `strip("|")` убирала обе трубы сразу и давала девять
# полей, то есть маскировала сдвиг.
_MANDATE_ROW = ("|1|id|https://site.example/a|b|1234567890123456|no|0|-|p/index.md||")


def _reader_cells(out: Path, project: Path):
    """Что вернул фактический читатель сохраняемого отчёта: строки либо отказ.

    Возвращает `("cells", [...])` или `("refused",)`: Apply зовёт именно этого читателя,
    поэтому отказ здесь и есть отказ допуска, а не исключение наружу.
    """
    W = _w()
    with _in_project(project):
        area = W._PublicationArea(str(out))
        try:
            area.admit()
            try:
                return "cells", W._BoundedReportMirror(str(out), area).state_cells()
            except W._PriorRowUnrepresentable:
                return "refused", []
        finally:
            area.close()


@test
def test_web_apply_raw_pipe_admits_rows_before_first_replacement(tmp: Path):
    """AC-3 и B03-r10: допуск проверяет точный набор строк и оба образа до первой замены.

    Успешный Apply устанавливает журнал дважды (ADR-070 п. 11), поэтому перечитывать
    журнал ради финального образа — значит перечитывать байты этого же прогона. Итоговые
    строки от этого не меняются, а проверка сохранённой строки прозвучала бы после
    подтверждения курсора: буквальный `|` в только что записанном `URL` был бы найден
    слишком поздно, когда подтверждённый курсор откатывать нельзя. Поэтому перечитывание
    обязано случиться ровно дважды и оба раза — до первой замены журнала.
    """
    W = _w()
    order: list = []
    real = W._BoundedReportMirror.state_cells

    def spy(self):
        order.append("read")
        return real(self)

    def replace(actual, src, dst):
        name = Path(dst).name
        if name == "update_log.md":
            order.append("journal")
        elif name == Path(_state_paths(tmp / "p")["cursor"]).name:
            order.append("cursor")
        return actual(src, dst)

    with patch.object(W._BoundedReportMirror, "state_cells", spy), _on_replace(replace):
        rc, out, text = _run(tmp / "order", _PIPE_CFG, _PIPE_ROUTES)
    assert rc == 0, text
    assert order.count("journal") == 2 and order.count("cursor") == 1, order
    assert order.index("cursor") > order.index("journal"), order
    reads_after_first_journal = order[order.index("journal"):].count("read")
    assert reads_after_first_journal == 0, f"перечитывание после установки образа: {order}"

    events, tracer = _trace_mutations()
    with tracer:
        rc, out, text = _run(tmp / "images", _PIPE_CFG, _PIPE_ROUTES)
    assert rc == 0, text
    interim, final = _journals(events)
    assert "**Continuation:**" in interim and "**Next:**" not in interim, _tail(interim)
    assert "**Next:**" in final and "**Continuation:**" not in final, _tail(final)
    # Финальные строки не изменились из-за перечитывания установленного образа.
    assert _data_rows(interim) == _data_rows(final), (_data_rows(interim), _data_rows(final))
    pipe_rows = [line for line in _data_rows(final) if "a|b" in line]
    assert pipe_rows, final
    assert final == (out / "update_log.md").read_text(encoding="utf-8")
    # Тот же образ перечитывается десятью полями: допуск обязан был проверить его
    # заранее, а не обнаружить нечитаемым после подтверждения курсора.
    for line in pipe_rows:
        assert len(W._BoundedReportMirror.split_row(line)) == 10, line


@test
def test_web_report_prior_exact_bytes_edge_cells_refuse_before_mutation(tmp: Path):
    """AC-4 и B03-r10: точные байты мандата читаются фактическим читателем как десять полей.

    `line.strip().strip("|")` убирает все подряд идущие `|`, поэтому пустое замыкающее
    поле компактной строки терялось: байты мандата разбирались девятью полями, `cells[3]`
    переставал быть `Query`, и правило длины `Query` сдвиг не видело. Снимаются ровно
    внешние отбивки, поэтому пустое крайнее поле доходит до проверки числа полей. Отказ —
    до сети, кэша, курсора и любой замены журнала; прежние байты целы.
    """
    W = _w()
    assert len(_MANDATE_ROW.strip().strip("|").split("|")) == 9, \
        "прежняя разборка обязана была маскировать сдвиг: проверка потеряла смысл"
    assert len(W._BoundedReportMirror.split_row(_MANDATE_ROW)) == 10

    cfg, routes = _cfg(1, 2), {SEED: _page_links("/a", "/b"), SEED + "a": _page_links(),
                               SEED + "b": _page_links()}
    # Девять полей с пустым ведущим: номер строки пишется всегда, поэтому пустой `#`
    # означает сдвиг полей влево, а `previous()` прочитал бы `URL` вместо `Page ID`.
    leading = "|" + "|".join(["", "1", "a" * 8, "-", "no", "0", "-",
                              "a/index.md", "complete"]) + "|"
    for kind, line in (("trailing-empty", _MANDATE_ROW), ("leading-empty", leading)):
        for compact in (False, True):
            argv = ("--apply", "--compact-report") if compact else ("--apply",)
            root = tmp / f"{kind}-{compact}"
            rc, out, text = _run(root, cfg, routes, argv=argv)
            assert rc == 0, text
            journal = out / "update_log.md"
            fixture = (journal.read_bytes() + line.encode("utf-8") + b"\n")
            journal.write_bytes(fixture)
            outcome, cells = _reader_cells(out, root / "p")
            assert outcome == "refused", (kind, compact, cells)
            seen = W._BoundedReportMirror.split_row(line)
            assert len(seen) == (10 if kind == "trailing-empty" else 9), seen
            if kind == "leading-empty":
                assert seen[0] == "" and len(seen[3]) <= W.REPORT_QUERY_MAX, \
                    "сдвиг обязан оставаться невидимым для правила длины `Query`"
            before = _state_bytes(root / "p")
            asked: list = []
            events, tracer = _trace_mutations()
            with tracer:
                rc, _, text = _run(root, cfg, _AskedRoutes(routes, asked), argv=argv)
            assert rc == 2 and "report-row-unrepresentable" in text, (kind, compact, text)
            assert "p/index.md" not in text and "a/index.md" not in text, \
                "отказ раскрыл сохранённое значение"
            assert not asked, f"отказ по пустому крайнему полю тронул сеть: {asked}"
            assert not _journals(events), "отказ по пустому крайнему полю заменил журнал"
            assert journal.read_bytes() == fixture, "отказ изменил прежний журнал"
            assert _state_bytes(root / "p") == before, "отказ тронул кэш или курсор"


@test
def test_web_report_prior_exact_bytes_still_readable_shapes(tmp: Path):
    """AC-4 и B03-r10: разборка внешних отбивок не задела штатные и прежние формы.

    Девять полей с `Query` предельной длины, строка прежнего плоского журнала в пять
    ячеек и адрес с `%7C` перечитываются как раньше и не считаются непредставимыми:
    отказ только по сдвигу и по усечению. Проверка идёт через фактический читатель.
    """
    W = _w()
    cfg, routes = _cfg(1, 2), {SEED: _page_links("/a", "/b"), SEED + "a": _page_links(),
                               SEED + "b": _page_links()}
    for compact in (False, True):
        argv = ("--apply", "--compact-report") if compact else ("--apply",)
        root = tmp / str(compact)
        rc, out, text = _run(root, cfg, routes, argv=argv)
        assert rc == 0, text
        journal = out / "update_log.md"
        rows = W.SiteMirror(str(out)).state_cells()
        assert len(rows) == 3, rows
        kept = list(rows[0])
        kept[1], kept[2], kept[3] = "e" * 64, SEED + "a%7Cb", "a" * W.REPORT_QUERY_MAX
        fixture = _prior_saved_rows_journal(journal.read_text(encoding="utf-8"), [kept])
        fixture += b"| PRJ-A-1 | 2026-01-01 | Open | old.md | x |\n"
        journal.write_bytes(fixture)
        outcome, cells = _reader_cells(out, root / "p")
        assert outcome == "cells", cells
        assert len(cells) == 5, cells
        assert cells[-1] == ["PRJ-A-1", "2026-01-01", "Open", "old.md", "x"], cells[-1]
        assert cells[-2] == kept, (cells[-2], kept)
        asked: list = []
        events, tracer = _trace_mutations()
        with tracer:
            rc, _, text = _run(root, cfg, _AskedRoutes(routes, asked), argv=argv)
        assert rc == 0 and "report-row-unrepresentable" not in text, (compact, text)
        assert asked and _journals(events), (asked, [e[0] for e in events])
        assert "%7C" in _journal(out), "адрес с `%7C` обязан остаться как есть"


@test
def test_web_report_absolute_limit_stops_run_and_keeps_exact_check(tmp: Path):
    """AC-6 и B03-r10: абсолют останавливает обход, а точная сверка остаётся обязательной.

    Достигнутый абсолют (`ABS_PAGES`) — остановка, а не отказ: журнал пишется двумя
    атомарными заменами, промежуточный образ без `Next`, строки между образами не
    меняются. Байтовый порог ниже фактического образа обязан отказать до всякой мутации:
    остановка не отменяет допуск отчёта.
    """
    W = _w()
    cfg = ("web:\n  schema: 2\n  pages:\n"
           "    - url: https://site.example/\n      trusted: true\n      depth: 2\n"
           "      width: 5\n")
    routes = {"https://site.example/": _page_links("/a", "/b", "/c"),
              "https://site.example/a": _page_links("/d"),
              "https://site.example/b": _page_links(),
              "https://site.example/c": _page_links(),
              "https://site.example/d": _page_links()}
    with patch.object(W, "ABS_PAGES", 1):
        events, tracer = _trace_mutations()
        with tracer:
            rc, out, text = _run(tmp, cfg, routes)
    assert rc == 0, text
    assert "Stop: abs-pages" in text, text
    assert "цикл seed завершён" not in text, text
    journals = _journals(events)
    assert len(journals) == 2, [name for name, _ in events]
    interim, final = journals
    assert "**Continuation:**" in interim and "**Next:**" not in interim, _tail(interim)
    assert _data_rows(interim) == _data_rows(final), (_data_rows(interim), _data_rows(final))
    assert final == (out / "update_log.md").read_text(encoding="utf-8")
    assert _state_paths(tmp / "p")["cursor"].is_file(), "остановка не отказ: курсор обязан остаться"

    before = _state_bytes(tmp / "p")
    asked: list = []
    events, tracer = _trace_mutations()
    with patch.object(W, "ABS_PAGES", 1), \
            patch.object(W, "REPORT_BYTES_MAX", max(len(j) for j in journals) - 1), tracer:
        rc, _, text = _run(tmp, cfg, _AskedRoutes(routes, asked))
    assert rc == 2 and "report-too-large" in text, text
    assert not asked and not _journals(events), (asked, [e[0] for e in events])
    assert _state_bytes(tmp / "p") == before, "отказ допуска тронул кэш или курсор"


@test
def test_web_report_prior_shift_refuses_before_dedup_and_stale_filter(tmp: Path):
    """Сдвиг полей отказывается до дедупликации по ID и до фильтра пропавшего файла.

    B03-r9: `previous()` сворачивает строки с одним ID в одну, а `state_merge` не держит
    строку, чей файл исчез. Если бы проверка стояла после них, испорченная строка-двойник
    или строка с новым `Local Path` пропала бы молча, а журнал был бы перезаписан без неё.
    Фикстуры проверяют обе развилки: число ключей слияния меньше числа физических строк, и
    сохранённый путь указывает на отсутствующий файл. Отказ обязан прозвучать в обоих
    случаях и в обычном, и в компактном Apply.
    """
    W = _w()
    cfg, routes = _cfg(1, 2), {SEED: _page_links("/a", "/b"), SEED + "a": _page_links(),
                               SEED + "b": _page_links()}
    for compact in (False, True):
        argv = ("--apply", "--compact-report") if compact else ("--apply",)
        for kind in ("duplicate-id", "new-local-path"):
            root = tmp / f"{compact}-{kind}"
            rc, out, text = _run(root, cfg, routes, argv=argv)
            assert rc == 0, text
            journal = out / "update_log.md"
            rows = W.SiteMirror(str(out)).state_cells()
            assert len(rows) == 3, rows
            if kind == "duplicate-id":
                # Тот же ID, что у первой строки, но `URL` с буквальным `|`.
                dup = list(rows[0])
                dup[2] = "https://site.example/a|b"
                extra = [dup]
            else:
                # Новый ID и новый `Local Path`: файла нет, слияние такую строку
                # выбросило бы молча.
                shifted = list(rows[0])
                shifted[1] = "f" * 64
                shifted[7] = "never-existed/index.md|x"
                extra = [shifted]
            fixture = _prior_saved_rows_journal(journal.read_text(encoding="utf-8"), extra)
            journal.write_bytes(fixture)
            merged = W.SiteMirror(str(out)).previous()
            if kind == "duplicate-id":
                assert len(merged) == len(rows), \
                    "двойник не свёрнут дедупликацией: проверка не отличима от пословной"
            else:
                assert len(merged) == len(rows) + 1, merged
                assert not (out / "never-existed" / "index.md").exists(), \
                    "фикстура обязана целисть только фильтром пропавшего файла"
            before = _state_bytes(root / "p")
            asked: list = []
            events, tracer = _trace_mutations()
            with tracer:
                rc, _, text = _run(root, cfg, _AskedRoutes(routes, asked), argv=argv)
            assert rc == 2 and "report-row-unrepresentable" in text, (kind, compact, text)
            assert "never-existed" not in text, "отказ раскрыл сохранённое значение"
            assert not asked, f"отказ по сдвигу полей тронул сеть: {asked}"
            assert not _journals(events), "отказ по сдвигу полей заменил журнал"
            assert journal.read_bytes() == fixture, "отказ изменил прежний журнал"
            assert _state_bytes(root / "p") == before, "отказ тронул кэш или курсор"


@test
def test_web_report_prior_saved_row_column_count_boundaries(tmp: Path):
    """Граница числа полей не задевает штатный разбор: девять и меньше — читаются.

    B03-r9: отказ по числу полей не должен задеть ни текущий формат, ни строки прежнего
    плоского журнала. Девять полей с `Query` ровно `REPORT_QUERY_MAX` перечитываются;
    строка в пять ячеек (`previous()` её не читает) остаётся читаемой и не считается
    непредставимой; адрес с `%7C` сохраняется как есть. Отказная сторона границы — у
    проверок сдвига полей и сохранённого `Query`.
    """
    W = _w()
    cfg, routes = _cfg(1, 2), {SEED: _page_links("/a", "/b"), SEED + "a": _page_links(),
                               SEED + "b": _page_links()}
    for compact in (False, True):
        argv = ("--apply", "--compact-report") if compact else ("--apply",)
        for kind in ("query-max", "legacy", "percent"):
            root = tmp / f"{compact}-{kind}"
            rc, out, text = _run(root, cfg, routes, argv=argv)
            assert rc == 0, text
            journal = out / "update_log.md"
            if kind == "query-max":
                fixture = _prior_saved_query_journal(
                    journal.read_text(encoding="utf-8"), "a" * W.REPORT_QUERY_MAX)
            elif kind == "percent":
                # Отдельная строка с `%7C` и уже существующим путём: её не перезаписывает
                # повторный обход, и слияние обязано сохранить адрес как есть.
                rows = W.SiteMirror(str(out)).state_cells()
                kept = list(rows[0])
                kept[1] = "e" * 64
                kept[2] = SEED + "a%7Cb"
                fixture = _prior_saved_rows_journal(
                    journal.read_text(encoding="utf-8"), [kept])
            else:
                fixture = (journal.read_bytes() +
                           b"| PRJ-A-1 | 2026-01-01 | Open | old.md | x |\n")
            journal.write_bytes(fixture)
            asked: list = []
            events, tracer = _trace_mutations()
            with tracer:
                rc, _, text = _run(root, cfg, _AskedRoutes(routes, asked), argv=argv)
            assert rc == 0 and "report-row-unrepresentable" not in text, (kind, compact, text)
            assert asked, f"{kind}: предельная строка не допустила работу"
            assert _journals(events), f"{kind}: журнал не перезаписан"
            if kind == "percent":
                assert "%7C" in _journal(out), "адрес с `%7C` обязан остаться как есть"

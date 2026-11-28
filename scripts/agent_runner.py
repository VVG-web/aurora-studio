#!/usr/bin/env python3
"""agent_runner.py — агентский цикл: задача, шаги, оракул, журнал.

Фаза 2 встроенного агента. Транспорт и цепочку моделей даёт `agent_core`, здесь — то,
ради чего всё затевалось: агент доводит задачу до конца сам, а достижение цели проверяет
не он, а команда движка.

  python3 .aurora/scripts/agent_runner.py --task aliases          # что будет сделано
  python3 .aurora/scripts/agent_runner.py --task aliases --apply  # с записью в базу
  python3 .aurora/scripts/agent_runner.py --task build --partition 1 --apply --critic

Две задачи, устроенные одинаково:

    aliases  разобрать конфликты синонимов — уточнить или отложить дубль человеку
    build    разобрать партию источников на карточки: раскадровка, границы тем, имена

Устройство цикла — три роли и никакой веры в самооценку модели:

    worker   предлагает решение по одному конфликту
    critic   (по флагу) проверяет предложение до записи — глитч в базе знаний бьёт
             по всей последующей разработке, поэтому в проде критик обязателен
    оракул   команда движка проверяет ФАКТ: kb:lint пересчитывает конфликты

Агент пишет в базу только через команды движка (белый список в `agent_core`): у них
dry-run, git-guard и журнал. Прямая правка файлов моделью запрещена конструкцией — LLM
умеет только перегенерировать файл целиком и вместе с одной строкой переписывает шапку,
теги и тело.

Перед прогоном — git-чекпойнт: текущая работа человека фиксируется отдельным коммитом,
и всё, что сделает агент, откатывается одной строкой. Без этого правки агента смешались
бы с незакоммиченной работой (в живом проекте её бывают сотни файлов).

Третья задача устроена иначе: `ask` ничего не решает, а отвечает на вопрос аналитика по
карточкам базы. Разговор при этом сохраняется в саму базу — `meta/ask/<разговор>.md`, и
уходит в git вместе с карточками:

  --task ask --question «текст»                  новый разговор
  --task ask --thread ID --question «а если…»    уточнение с контекстом прошлых ответов
  --task ask --threads                           какие разговоры уже были

История, живущая до перезагрузки страницы, — не история: второй аналитик задаёт те же
вопросы заново, а разговор, показавший пробел в базе, теряется вместе с вкладкой. В
уточнении контекст собирается по всему разговору, а не по последней фразе: «а если он
ИП?» сама по себе не находит в базе ничего — тему держит предыдущий вопрос.

Панель: `agent:aliases` · `agent:build` · `agent:ask` · `agent:distill` · `agent:extract` · `agent:twins` · `agent:tasks` · `agent:clashes` · `agent:relink` · `agent:translit` · `agent:make` · `agent:golden` · `agent:conform` · `agent:decide`
"""
from __future__ import annotations

import argparse
import contextlib
import hashlib
import importlib.util
import io
import json
import os
import re
import subprocess
import sys
import itertools
import threading
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import agent_core as AG  # noqa: E402
import answer_core as answer_core  # noqa: E402 — переиспользуемое ядро обоснованного ответа
import card_types as CT  # noqa: E402 — единый вход записи карточки: шаблон обязателен
import fidelity as FID  # noqa: E402 — механический слой под Момусом: числа, цитаты, вердикт (BL-KBA-05)
import make_kinds as MK  # noqa: E402 — шаблон вида: разбор и проверка одни на движок
import make_state as MS  # noqa: E402 — состояние, попытки и отчёты «Продуктивности»
import production_core as PC  # noqa: E402 — надстройка «Продуктивности» над ядром
import reliable_core as reliability  # noqa: E402 — сроки и понятные ошибки процедур
from aurora_actor import actor  # noqa: E402
from aurora_common import (QUOTES, aliases, body as body_of, fold,  # noqa: E402
                           link_escapes, replace_file, write_text_atomic)

RUNS_DIR = Path("AuroraKnowledgeDB") / "meta" / "agent-runs"

# Сколько журналов на задачу держим. Журнал нужен ради точки отката и вердикта оракула,
# а откат старше недели бесполезен: поверх давно легли другие коммиты. На живой базе
# таких файлов накопилось 381 против 392 живых карточек — половина стала протоколом.
KEEP_RUNS = 30
EMPTY_LOG = "_пустые.md"       # legacy: только сохраняем, новых строк сюда не пишем
EMPTY_DIR = "_пустые"


def tree_fingerprint(cwd: str) -> str:
    """Отпечаток дерева: коммит плюс список изменённых файлов.

    Нужен, чтобы отличить прогон, который что-то сделал, от прогона, который прошёл
    вхолостую. Считать по счётчикам отчёта нельзя: у каждой задачи они свои, и стоит
    появиться новой — правило молча перестанет работать. Дерево же говорит правду
    одинаково для всех: работа агента — это изменённые файлы, других следов у неё нет.
    """
    head = git("rev-parse", "HEAD", cwd=cwd)[1].strip()
    return head + "\n" + git("status", "--porcelain", cwd=cwd)[1]


def write_run_journal(project: str, runs: Path, stamp: str, task: str, text: str) -> Path:
    """Записать полный журнал в часть участника, сохранив task последним сегментом."""
    actor_id, _display_name = actor(project)
    path = runs / f"{stamp}_{actor_id}_{task}.md"
    path.write_text(text + "\n", encoding="utf-8")
    return path


def log_usage(project: str, task: str, summary: dict, started: float, seconds: float,
              run_id: str = "") -> None:
    """Отдать «Замерам» расход токенов по ролям и моделям. Сведение, а не результат:
    ошибка записи не должна ронять прогон."""
    try:
        import usage_log as UL
        run_id = run_id or run_id_for(task)
        failed = int(summary.get("calls_failed") or summary.get("model_failed") or 0)
        calls = summary.get("calls")
        if calls is None or (not calls and not failed and summary.get("model_calls")):
            calls = max(0, int(summary.get("model_calls") or 0) - failed)
        UL.record(project, run_id, {
            "kind": "agent", "task": task,
            "started": started,
            "seconds": seconds,
            "estimated": bool(summary.get("estimated")),
            "calls": int(calls or 0),
            "calls_failed": failed,
            "requests": int(summary.get("requests") or 0),
            "tokens_in": summary.get("tokens_in") or 0,
            "tokens_out": summary.get("tokens_out") or 0,
            "tokens_failed_in": summary.get("tokens_failed_in") or 0,
            "tokens_failed_out": summary.get("tokens_failed_out") or 0,
            "cached_in": summary.get("cached_in"),
            "reasoning_out": summary.get("reasoning_out"),
            "cache_hits": summary.get("cache_hits") or summary.get("model_cached") or 0,
            "usage_missing_calls": summary.get("usage_missing_calls") or 0,
            "gen_seconds": summary.get("gen_seconds") or 0,
            "errors": sum((summary.get("errors") or {}).values()),
            "by_cell": summary.get("by_cell") or [],
            "by_role": summary.get("by_role") or {},
            "by_model": summary.get("by_model") or {},
            "by_pair": summary.get("by_pair") or {},
        })
    except Exception:  # noqa: BLE001 — замер не имеет права ломать прогон
        pass


def run_id_for(task: str) -> str:
    """Имя прогона одно на `usage.d`, `timing.d` и папку прогона панели."""
    run_dir = os.environ.get("AURORA_RUN_DIR", "")
    if run_dir:
        return os.path.basename(os.path.normpath(run_dir))
    return utc_slug("%Y%m%d-%H%M%S") + "-" + re.sub(r"[^A-Za-z0-9_.-]+", "-", task)[:60]


def log_timing(project: str, task: str, run_id: str, timing: dict,
               services: dict | None = None) -> None:
    """Положить нормализованную строку времени в `timing.d`; ошибка не роняет прогон."""
    try:
        import timing as T
        run_dir = os.environ.get("AURORA_RUN_DIR", "")
        if run_dir:
            # Папка прогона знает все спаны, включая ранние после предела памяти.
            if T.record_run(project, run_id, run_dir, kind="agent", task=task):
                return
        T.record(project, run_id, timing, services, kind="agent", task=task)
    except Exception:  # noqa: BLE001 — замер не имеет права ломать прогон
        pass


def timing_summary(started: float, ended: float) -> dict:
    """Сводка времени прогона из спанов процесса плюс качество сервисов."""
    import timing as T
    summary = AG.TIMING.summary(active_start=started, active_end=ended,
                                slots=AG.USAGE.get("slots"))
    summary["services"] = T.service_metrics(AG.TIMING.snapshot())
    return summary


def note_empty_run(runs: Path, stamp: str, task: str, project: str = "") -> Path:
    """Холостой прогон — строкой в файл участника, а не отдельным журналом.

    Маршрут гоняет одни и те же задачи оборот за оборотом, и каждый оборот, которому
    нечего делать, писал полноценный файл «переписано: 0 · осталось: 0». Сто двадцать
    три таких файла из трёхсот восьмидесяти одного. Знать, что прогон был и был пустым,
    полезно; заводить под это карточку в базе — нет. Общий legacy `_пустые.md` остаётся
    на месте, а новые строки идут только в часть текущего участника.
    """
    actor_id, _display_name = actor(project or os.getcwd())
    path = runs / EMPTY_DIR / f"{actor_id}.md"
    path.parent.mkdir(parents=True, exist_ok=True)
    if not path.exists():
        path.write_text("# Холостые прогоны\n\nПрогон был, работы не нашлось. "
                        "Отдельный журнал такому не заводится.\n\n", encoding="utf-8")
    with open(path, "a", encoding="utf-8") as f:
        day, hhmm = stamp.split("_")
        f.write(f"- {day} {hhmm[:2]}:{hhmm[2:]} · {task} — работы не нашлось\n")
    return path


def prune_runs(runs: Path, task: str) -> int:
    """Оставить последние KEEP_RUNS журналов задачи, остальные удалить."""
    old = sorted(runs.glob(f"*_{task}.md"))[:-KEEP_RUNS]
    for f in old:
        try:
            f.unlink()
        except OSError:
            pass
    return len(old)
from aurora_common import (local_now, local_view, lock_holder, lock_release, python_executable,  # noqa: E402,F401
                           lock_take, pid_alive, utc_label, utc_slug, utc_stamp, utc_today)
TODAY_STR = utc_today()
ASK_DIR = Path("AuroraKnowledgeDB") / "meta" / "ask"
ASK_TAIL = 4          # столько прошлых пар вопрос-ответ уходит в контекст уточнения
# ASK_ECHO больше нет: обрезание ответа до 700 знаков было ценой текстового пересказа
# истории в промпте. Механизму истории оно не нужно — модель получает реплики целиком.


def human_time(seconds: float) -> str:
    s = int(seconds)
    return f"{s // 60}м {s % 60:02d}с" if s >= 60 else f"{s}с"


def parallel_width(cfg: dict, count: int, role: str = "worker") -> tuple:
    """(слоты, ширина) для шага из `count` единиц работы.

    Одно правило на все длинные шаги: больше слотов, чем работы, заводить незачем, а
    меньше единицы не бывает. Считалось это в трёх местах слово в слово — и хватило бы
    одной правки в одном из них, чтобы разбор источников и разбор синонимов начали
    понимать параллельность по-разному.

    Сами циклы при этом остаются разными, и сводить их не надо: разбор источников гоняет
    независимые элементы, разбор синонимов — группы (внутри группы строго по одному),
    дистилляция — карточки с общим окном. Общая у них ширина, а не устройство.

    `role` — цепочка, в которую шаг ходит за ответом: перепроверка «без опоры» идёт в
    `qa`, и потоков ей столько, сколько держит шлюз `qa`, а не шлюз `worker`.
    """
    if not AG.parallel_on(cfg):
        return [], 1
    slots = AG.pool(cfg, role)
    return slots, (min(len(slots), count) or 1)


def threads_line(cfg: dict, width: int, why_one: str = "") -> str:
    """Строка «сколько потоков и почему» — одна на все длинные шаги.

    Человек у экрана видит бегущие строки и не может отличить шаг, идущий в девять
    потоков, от шага, идущего в один: выглядят они одинаково, а разница — ночь против
    часа. Настроив «одновременно», он вправе знать, где эта настройка работает, а где
    не применяется вовсе.

    Те же слоты уходят в пульс шага (`pulse_threads`): по ним кнопка в шапке панели показывает,
    сколько потоков работает и сколько выпало.
    """
    AG.pulse_threads(cfg, AG.pool(cfg)[:max(1, width)])
    if width > 1:
        # Раскладываем ТЕ слоты, что реально пойдут в работу. Печатали весь пул, и строка
        # противоречила сама себе: «потоков: 30 · слоты по шлюзам: №1×99». Строка эта
        # заведена, чтобы говорить правду о параллельности, и врать ей нельзя вдвойне.
        slots = AG.pool(cfg)[:width]
        return ("  потоков: " + str(width) + " · слоты по шлюзам: "
                + ", ".join(f"№{n}×{slots.count(n)}" for n in sorted(set(slots))))
    if why_one:
        return "  в один поток: " + why_one
    cap = cfg.get("parallel", 1)
    if cap == AG.AUTO:
        # «авто» — не единица: если потоков один, то шлюзы цепочки не объявили ширину
        # (каждому по слоту), а не «в настройке стоит 1».
        if len(AG.pool(cfg)) > 1:
            return ("  в один поток: этот шаг не распараллеливается — «одновременно» = "
                    "авто на него не влияет")
        return ("  в один поток: «одновременно» = авто, но ширина шлюзов не объявлена "
                "или равна 1 (Настройка кита → Модели)")
    if cap > 1:
        return ("  в один поток: этот шаг не распараллеливается — «одновременно» = "
                f"{cap} на него не влияет")
    return ("  в один поток: «одновременно» = 1 в настройке агента (Настройка кита → "
            "Модели)")


def progress(done: int, total: int, started: float) -> str:
    """`[3/15] ████░░░░ 20% · 2м14с · осталось ~9м`.

    Оценка строится на среднем времени уже пройденных шагов — другого источника у нас
    нет: шаги неравны, и обещать точную минуту нечестно. Но порядок величины отвечает
    на единственный вопрос человека у экрана: это работает или это повисло.
    """
    width = 16
    filled = int(width * done / total) if total else 0
    bar = "█" * filled + "░" * (width - filled)
    spent = time.time() - started
    tail = ""
    if done and done < total:
        left = spent / done * (total - done)
        tail = f" · осталось ~{human_time(left)}"
    return f"[{done}/{total}] {bar} {int(100 * done / total) if total else 0}% · " \
           f"{human_time(spent)}{tail}"


def say(line: str) -> None:
    """Строка прогресса — в stderr, сразу.

    Отчёт печатается в конце, и до него агент молчал: на живом прогоне это двадцать
    минут пустой консоли, по которой невозможно отличить работу от зависшего процесса.
    Прогресс идёт в stderr, чтобы не мешаться тем, кто читает stdout как результат
    (MCP берёт stdout), а панель показывает оба потока вместе.
    """
    print(line, file=sys.stderr, flush=True)
SAME_FAIL_LIMIT = 3      # одна и та же команда с теми же аргументами: долбёжка в стену


# ------------------------------------------------------------------ git-чекпойнт

# Переменные, уводящие git в другой репозиторий/индекс. Коммит агента обязан работать с
# индексом проекта, как и панель; временный индекс `_commit_db` передаёт явно через `env`.
GIT_CONTEXT_VARS = ("GIT_DIR", "GIT_COMMON_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE")


def _git_env(extra: dict | None = None) -> dict:
    env = {k: v for k, v in os.environ.items() if k not in GIT_CONTEXT_VARS}
    if extra:
        env.update(extra)
    return env


def git(*args: str, cwd: str = ".", env: dict | None = None) -> tuple:
    p = subprocess.run(["git", *args], cwd=cwd, capture_output=True, text=True, encoding="utf-8",
                       errors="replace", env=_git_env(env))
    return p.returncode, (p.stdout or "").strip(), (p.stderr or "").strip()


# Замок индекса мигает от параллельного `git status` (панель, редактор): такой отказ — не отказ хука.
LOCK_RETRIES = 6      # повторов после первой попытки
LOCK_PAUSE = 0.5      # секунд; пауза растёт: 0,5 · 1 · 1,5 … — всего ~10 с


def _lock_pause(n: int) -> None:
    time.sleep(LOCK_PAUSE * n)


def _git_why(err: str, lock: bool) -> str:
    """Причина отказа git одной строкой для человека; полный вывод остаётся в журнале сбоев.

    Замок: первая строка без абсолютного пути (остальное — совет git «убейте процесс»). Хук: до трёх строк,
    они и несут причину (какой файл, какой секрет)."""
    lines = [l.strip() for l in err.splitlines() if l.strip()]
    if lock:
        return re.sub(r"'[^']*index\.lock'", "index.lock", lines[0] if lines else err)[:200]
    text = " | ".join(lines[:3])
    return text if len(text) <= 200 else text[:199] + "…"


def git_retry(*args: str, cwd: str = ".", env: dict | None = None) -> tuple:
    """`git`, повторённый с паузой, пока ему мешает `index.lock`; любой другой отказ — сразу."""
    for n in range(LOCK_RETRIES + 1):
        rc, out, err = git(*args, cwd=cwd, env=env)
        if rc == 0 or "index.lock" not in err or n == LOCK_RETRIES:
            return rc, out, err
        _lock_pause(n + 1)
    return rc, out, err  # недостижимо; для читателя


# Журнал запусков пишет панель; до 1.158.0 он лежал в папке движка.
ENGINE_JOURNALS = {".aurora/state/run_log.md", "AuroraKnowledgeDB/meta/run_log.md", ".opencode/run_log.md"}
GIT_READ_ONLY = {"GIT_OPTIONAL_LOCKS": "0"}


def _lp():
    """Реестр локальных путей; на старом aurora_common его нет."""
    try:
        from aurora_common import load_local_paths
    except ImportError:
        return None
    return load_local_paths()


def _agent_index_run(root):
    def run(args, env):
        execute = git_retry if args[0] in ("add", "commit", "restore", "read-tree", "write-tree") else git
        return execute(*args, cwd=root, env=env)

    return run


def _checkpoint_refused(detail: str, *, step: str = "индекс", lock: bool = False) -> dict:
    return {"ok": False, "kind": "lock" if lock else "refused", "sha": "", "detail": detail[:2000],
            "why": f"чекпойнт не создан: {step}: {_git_why(detail, lock)}"}


def checkpoint(cwd: str, task: str, enabled: bool) -> dict:
    """Зафиксировать работу человека отдельно, не меняя настоящий stage при отказе."""
    try:
        rc, _out, _err = git("rev-parse", "--is-inside-work-tree", cwd=cwd)
        if rc != 0:
            return {"ok": False, "why": "проект не под git — отката не будет", "sha": ""}
        rc, dirty, err = git("status", "--porcelain", "-uall", cwd=cwd, env=GIT_READ_ONLY)
        if rc != 0:
            return _checkpoint_refused(err, step="status не прошёл", lock="index.lock" in err)
        # Журнал панели меняется после каждого запуска, сам по себе не повод для коммита.
        if dirty and all(line[3:].strip().strip('"') in ENGINE_JOURNALS for line in dirty.splitlines()):
            dirty = ""
        if not enabled or not dirty:
            why = "дерево было чистым" if enabled else (
                "чекпойнт выключен" + (" — дерево грязное, откат будет ручным" if dirty else ""))
            return {"ok": True, "sha": git("rev-parse", "HEAD", cwd=cwd)[1], "committed": 0, "why": why}
        return _checkpoint_write(cwd, task)
    except (OSError, subprocess.SubprocessError) as exc:
        return _checkpoint_refused(str(exc))


def _checkpoint_write(cwd, task):
    lp = _lp()
    if lp is None:
        return _checkpoint_refused("реестр локальных путей (local_paths.py) недоступен — выполните kit:update")
    try:
        scope = lp.boundary(cwd)
        if not scope["ok"] or scope["nested"]:
            return _checkpoint_refused(scope["detail"] or "граница проекта и git не определена")
        with lp.index_transaction(scope["project"], pause=_lock_pause, retries=LOCK_RETRIES) as tx:
            return _checkpoint_prepared(lp, tx, task)
    except lp.IndexRefusal as exc:
        return _checkpoint_refused(str(exc), step=exc.step, lock=exc.lock)


def _checkpoint_prepared(lp, tx, task):
    run = _agent_index_run(tx.root)
    local = lp.prepare_stage(tx, run)
    staged = lp.run_index_step(run, ["diff", "--cached", "--name-only", "--no-renames", "-z"], tx.env())
    paths = lp.exclude_local_deletions(tx, run, [p for p in staged.split("\0") if p], local)
    if not paths:
        return {"ok": True, "sha": tx.head, "committed": 0,
                "why": "нечего фиксировать: только локальные пути"}
    args = ["commit", "-m", f"checkpoint: перед агентом {task} · {utc_label()}"]
    # Снимаем только проверку храповика, штатный хук проверки секретов остаётся.
    attempt = tx.commit(lambda: run(args, {**tx.env(), "AURORA_SKIP_RATCHET": "1"}),
                        lambda: lp.finished_index(tx, local))
    if attempt.error:
        return _checkpoint_refused(attempt.error, step="commit не прошёл", lock="index.lock" in attempt.error)
    if attempt.warning:
        return {"ok": bool(attempt.sha), "kind": "inspect_index", "sha": attempt.sha,
                "why": attempt.warning, "detail": attempt.warning, "index_warning": attempt.warning}
    return {"ok": True, "sha": attempt.sha, "committed": len(paths),
            "why": "работа человека зафиксирована" + (f"; локальных снято: {len(local)}" if local else "")}


def checkpoint_stop_line(cwd: str, cp: dict) -> str:
    """Отказ не предлагает восстанавливать индекс, который чекпойнт не перезаписывал."""
    AG.record_failure("checkpoint", cp.get("why", ""), stage="чекпойнт", cwd=cwd, kind=cp.get("kind", ""),
                      detail=cp.get("detail", ""))
    if cp.get("kind") == "lock":
        return f"{cp['why']}: останавливаюсь; повторите запуск после окончания Git-операции. " \
               "Чекпойнт не менял индекс человека"
    return f"{cp['why']}: останавливаюсь, разбираться человеку"


def _commit_db(root: str, message: str, env: dict) -> tuple:
    """Сохранить прежний режим проверок только для коммита результата агента."""
    rc, out, err = git_retry("commit", "--no-verify", "-m", message, cwd=root, env=env)
    return rc, (out + "\n" + err).strip()


def _result_refused(detail: str) -> dict:
    return {"ok": False, "why": "коммит результата не сделан: " + detail}


def commit_result(cwd: str, task: str, headline: str, enabled: bool) -> dict:
    """Зафиксировать только базу знаний, не присваивая stage за её пределами."""
    if not enabled:
        return {"ok": False, "why": "коммит результата выключен вместе с чекпойнтом"}
    lp = _lp()
    if lp is None:
        return _result_refused("реестр локальных путей (local_paths.py) недоступен — выполните kit:update")
    try:
        scope = lp.boundary(cwd)
        if not scope["ok"] or scope["nested"]:
            return _result_refused(scope["detail"] or "граница проекта и git не определена")
        with lp.index_transaction(scope["project"], pause=_lock_pause, retries=LOCK_RETRIES) as tx:
            return _commit_result_prepared(lp, tx, task, headline)
    except lp.IndexRefusal as exc:
        return {**_result_refused(f"{exc.step} не прошёл: {_git_why(str(exc), exc.lock)}"),
                "kind": "lock" if exc.lock else "refused"}
    except lp.GIT_ERRORS as exc:
        return _result_refused(str(exc))


def _commit_result_prepared(lp, tx, task, headline):
    kb = "AuroraKnowledgeDB"
    run = _agent_index_run(tx.root)
    env = tx.env()
    if not lp.run_index_step(run, ["status", "--porcelain", "--", kb], env):
        return {"ok": True, "sha": "", "why": "агент ничего не изменил"}
    local = lp.prepare_stage(tx, run, within=kb)
    rc, _o, err = run(["diff", "--cached", "--quiet", "--", kb], env)
    if rc not in (0, 1):
        return _result_refused("diff индекса не прошёл: " + _git_why(err, False))
    if rc == 0:
        return {"ok": True, "sha": "", "why": "изменены только локальные пути базы"}
    # Второй индекс для Git commit: HEAD плюс ровно та версия базы, что будет в
    # настоящем индексе. Один add, без повторного чтения изменчивых рабочих файлов.
    tree = lp.run_index_step(run, ["write-tree"], env)
    commit_env = tx.env("commit-db-index")
    lp.run_index_step(run, ["read-tree", tx.head or "--empty"], commit_env)
    lp.run_index_step(run, ["restore", "--staged", f"--source={tree}", "--", kb], commit_env)

    def invoke():
        rc2, err2 = _commit_db(tx.root, f"agent: {task} — {headline}", commit_env)
        return rc2, "", err2

    attempt = tx.commit(invoke, lambda: tx.temp / "index")
    if attempt.error:
        return _result_refused(attempt.error[:200])
    if attempt.warning:
        return {"ok": bool(attempt.sha), "sha": attempt.sha, "why": attempt.warning,
                "index_warning": attempt.warning, "outcome": "inspect_index"}
    return {"ok": True, "sha": attempt.sha, "why": "работа агента зафиксирована"
            + (f"; локальных снято: {len(local)}" if local else "")}


def _publish_result(cwd: str, task: str, headline: str, enabled: bool, *, report: bool = False) -> bool:
    done = commit_result(cwd, task, headline, enabled)
    failed = enabled and (not done["ok"] or bool(done.get("index_warning")))
    reason = done.get("index_warning") or done.get("why") or "коммит результата не подтверждён"
    sha = done.get("sha")
    if failed:
        AG.record_failure("commit_result", reason, stage="коммит результата", cwd=cwd, sha=sha or "")
        next_step = ("повторите запуск после окончания Git-операции" if done.get("kind") == "lock"
                     else "проверьте HEAD и индекс перед повтором")
        say(f"\n=== Результат агента: {reason}" + (f" ({sha})" if sha else "")
            + f". Здесь останавливаюсь, {next_step}.")
    elif report:
        print(f"Результат агента: {reason}" + (f" ({sha[:8]})" if sha else ""))
    return not failed


# ------------------------------------------------------------------ вызов команд

def run_command(cwd: str, script: str, args: list, timeout: int = 300) -> dict:
    """Выполнить команду движка, если она разрешена агенту.
    → {ok, rc, out, refused}; не отработавшая команда (таймаут, нет интерпретатора) — это
    `ok: False, rc: None, why`, а не исключение: оно уносило прогон без отчёта и коммита.
    `timeout: True` — команда не уложилась в срок (её процесс снят)."""
    allowed, why = AG.write_allowed(script, args)
    if not allowed:
        return {"ok": False, "refused": why, "rc": None, "out": ""}
    if _RUN["finishing"]:
        # Остановка идёт: рабочие потоки не начинают новых команд, пока обработчик делает
        # `git add`/`commit` — запись после `add` осталась бы вне коммита агента.
        return {"ok": False, "refused": "остановка", "rc": None, "out": ""}
    path = os.path.join(cwd, ".aurora", "scripts", script)
    if not os.path.isfile(path):
        path = os.path.join(os.path.dirname(os.path.abspath(__file__)), script)
    try:
        p = subprocess.run([python_executable(), path, *args], cwd=cwd,
                           capture_output=True, text=True, encoding="utf-8", errors="replace",
                           timeout=timeout)
    except subprocess.TimeoutExpired as e:
        got = e.stdout if isinstance(e.stdout, str) else (e.stdout or b"").decode("utf-8", "replace")
        why = f"{script} не уложился в {timeout} с"
        AG.record_failure(script, why, stage="команда", cwd=cwd, args=[str(a) for a in args][:6])
        return {"ok": False, "rc": None, "timeout": True, "refused": "", "out": got.strip(),
                "why": why}
    except OSError as e:
        why = f"{script} не запустился: {type(e).__name__}: {e}"[:200]
        AG.record_failure(script, why, stage="команда", cwd=cwd, args=[str(a) for a in args][:6])
        return {"ok": False, "rc": None, "refused": "", "out": "", "why": why}
    return {"ok": p.returncode == 0, "rc": p.returncode,
            "out": ((p.stdout or "") + (p.stderr or "")).strip(), "refused": ""}

class CommandDead(RuntimeError):
    """Команда, чей вывод читают как данные, не отработала (срок, запуск): «пусто» о ней не скажешь."""


def need_ran(res: dict, what: str) -> dict:
    """Ответ команды-читателя; не отработавшая команда — `CommandDead`, а не пустой список.

    Раньше таймаут `kb_fix --aliases` читался как «конфликтов 0 · разводить нечего», а таймаут
    `kb_twins` — как «групп: 0»: отчёт утверждал то, чего никто не измерил."""
    if res.get("rc") is None and res.get("why"):
        raise CommandDead(f"{what}: {res['why']}")
    return res


# ------------------------------------------------------------------ in-process build_plan
#
# T5: solve_source больше не поднимает build_plan.py subprocess'ом на каждую карточку и
# каждый --done — модуль импортируется в процесс, вызываются те же функции (build_card /
# mark_done). Побочные эффекты те же: карточка в базе, отметка в манифесте; холодных
# Popen на карточку нет. Одиночный _BP_LOCK накрывает весь вызов: глобальное состояние
# build_plan — файл манифеста (два потока, одновременно поставившие отметку, держат
# собственные копии словаря, и поздняя запись затёрла бы раннюю — это же пряталось в
# subprocess-режиме T4) — и якорь KB_ROOT, который не по потокам.

_BP_MODULES: dict = {}
_BP_LOCK = threading.Lock()

# Константы по умолчанию для build_plan
_DEFAULT_CARD_SECTION = "Concepts"

def _bp_path(cwd: str) -> str:
    """Тот же файл, что выбрал бы run_command: движок проекта, затем кит."""
    path = os.path.join(cwd, ".aurora", "scripts", "build_plan.py")
    if not os.path.isfile(path):
        path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "build_plan.py")
    return path


def _bp_import(cwd: str):
    """build_plan как модуль в процессе, свой на каждый проект. → модуль.

    Ключ кеша — пара (файл движка, корень проекта), а не один файл. `KB_ROOT` модуля
    мы делаем абсолютным под конкретный проект; при ключе по одному файлу второй проект
    получил бы уже привязанный модуль, проверка `isabs` пропустила бы переякоривание —
    и карточки поехали бы в базу ПЕРВОГО проекта. Один процесс сегодня обслуживает один
    проект, но это свойство вызывающего, а не гарантия, и держаться на нём нельзя.
    """
    path = os.path.abspath(_bp_path(cwd))
    key = (path, os.path.abspath(cwd))
    mod = _BP_MODULES.get(key)
    if mod is None:
        scripts_dir = os.path.dirname(path)
        if scripts_dir not in sys.path:
            sys.path.insert(0, scripts_dir)
        spec = importlib.util.spec_from_file_location(
            "aurora_build_plan_" + re.sub(r"\W", "_", path.lstrip(os.sep))
            + "_" + hashlib.sha1(key[1].encode("utf-8")).hexdigest()[:8], path)
        if spec is None or spec.loader is None:
            raise ImportError(f"build_plan.py не импортируется как модуль: {path}")
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        # KB_ROOT относителен корню проекта (aurora_common), а CWD процесса корнем
        # проекта быть не обязан: якорим к cwd — так subprocess.run(cwd=cwd) вёл
        # подпроцесс. Делаем это один раз, на свежем модуле.
        if not os.path.isabs(mod.KB_ROOT):
            mod.KB_ROOT = os.path.join(cwd, mod.KB_ROOT)
        mod.MANIFEST = os.path.join(mod.KB_ROOT, "meta", "manifest.json")
        _BP_MODULES[key] = mod
    return mod


def _bp_flag(args: list, flag: str, default: str = "") -> str:
    """Значение флага из списка аргументов — чтобы в-процесс совпадало с CLI."""
    if flag in args:
        i = args.index(flag)
        if i + 1 < len(args):
            return args[i + 1]
    return default


LOCK = os.path.join(".aurora", "state", "agent.lock")
LOCK_LEGACY = os.path.join(".opencode", "state", "agent.lock")


def writing_lock(cwd: str, task: str):
    """Замок на пишущий прогон агента. → (взят ли, чем занято). Снимать `release_lock`.

    Отметка `.running.json` в ките защищает только от перезапуска панели: команду,
    запущенную мимо неё — из терминала, из другого харнесса, вторым окном, — не
    останавливало ничто. На живом проекте так и вышло: маршрут панели и терминальный цикл
    строили базу одновременно, два процесса читали и писали один манифест. Обошлось, но
    это была удача: потерянная отметка «разобрано» означает повторный разбор источника и
    двойники карточек.

    Замок лежит в проекте, а не в ките: пишут-то в проект. Мёртвый процесс замок не
    держит — иначе прогон, убитый по Ctrl+C, запирал бы базу навсегда.
    """
    path = os.path.join(cwd, LOCK)
    # Проект, переезжающий с 1.158: прогон прежнего движка держит замок в `.opencode/state`.
    held = lock_holder(os.path.join(cwd, LOCK_LEGACY))
    if not held:
        try:
            # Атомарно (O_EXCL): два прогона, стартовавшие разом, не оба станут владельцами.
            taken, held = lock_take(path, {"task": task, "since": utc_stamp()})
        except OSError:
            return True, ""      # не смогли записать замок — работать это не мешает
        if taken:
            return True, ""
    return False, (f"уже идёт пишущий прогон: {held.get('task')} "
                   f"(pid {held.get('pid')}, с {local_view(held.get('since'))})")


def release_lock(cwd: str) -> None:
    """Снять СВОЙ замок. Чужой не трогаем: читающий прогон, сняв чужой замок, открыл бы
    дверь второму писателю — ровно тому, от чего замок и заведён. Отсутствие файла не
    ошибка: его мог убрать уже завершившийся прогон."""
    lock_release(os.path.join(cwd, LOCK))


# ------------------------------------------------------------------ остановка по сигналу
#
# «Остановить» в панели шлёт SIGTERM. Раннер не умел его принимать: процесс умирал на месте,
# `commit_result` стоял только в хвосте `main()`, и записанные к этому моменту карточки
# оставались в дереве без коммита агента. Следующий чекпойнт фиксировал их как «работу
# человека» — а откат «одной строкой» обещан именно для остановленных прогонов. Теперь сигнал
# принимается: сделанное фиксируется коммитом агента, потомки (адаптер модели, git) снимаются,
# замок отдаётся, выход — с кодом 128+сигнал. Начатые вызовы модели не ждём: остановка по
# просьбе человека не должна зависеть от шлюза; карточки пишутся по одной, целиком.

# Что остановленный пишущий прогон обязан зафиксировать. Заполняется в `main()` после
# чекпойнта: пока пусто, фиксировать нечего (читающие задачи, разбор до первой записи).
_RUN = {"cwd": "", "task": "", "commit": False, "finishing": False}


def arm_stop(cwd: str, task: str, commit: bool) -> None:
    """С этой минуты остановка (сигнал, непойманное исключение) фиксирует сделанное."""
    _RUN.update(cwd=cwd, task=task, commit=commit)


def commit_partial(reason: str) -> dict:
    """Зафиксировать сделанное до остановки отдельным коммитом агента (откат — `git revert`)."""
    if not (_RUN["commit"] and _RUN["cwd"]):
        return {"ok": False, "sha": "", "why": "прогон ещё ничего не писал"}
    return commit_result(_RUN["cwd"], f"agent:{_RUN['task']}", reason, True)


def _say_safe(text: str, stream=None) -> None:
    """Строка в консоль прогона; труба панели могла закрыться — остановке это не мешает."""
    try:
        print(text, file=stream, flush=True)
    except Exception:                # noqa: BLE001 — и RuntimeError «reentrant call» посреди print главного потока
        pass


def _on_stop(signum, _frame) -> None:
    """Обработчик SIGTERM/SIGINT (на Windows — CTRL_BREAK): зафиксировать, прибрать, выйти."""
    if _RUN["finishing"]:
        return                       # повторный сигнал, пока фиксируем, — не мешаем
    _RUN["finishing"] = True
    try:
        import signal
        name = signal.Signals(signum).name
    except (ImportError, ValueError):
        name = str(signum)
    _say_safe(f"\n■ Прогон остановлен сигналом {name}: фиксирую сделанное.")
    # Запись карточки, начатая другим потоком, доходит до конца до коммита (новых не начнут:
    # `finishing`). Замок не отпускаем — процесс уходит. Если его держит сам главный поток,
    # на который пришёл сигнал, — ждём недолго и идём дальше, а не встаём в тупик.
    _BP_LOCK.acquire(timeout=2)
    done = {}
    try:
        done = commit_partial(f"прервано сигналом {name}: сделанное до остановки")
    except BaseException:            # noqa: BLE001 — остановка доводится до выхода при любом сбое
        pass
    if done:
        _say_safe("Результат агента: " + str(done.get("why"))
                  + (f" ({done['sha'][:8]})" if done.get("sha") else ""))
    try:
        release_lock(os.getcwd())
    except BaseException:            # noqa: BLE001
        pass
    try:
        from aurora_common import kill_tree
        kill_tree(os.getpid(), root=False)       # адаптер модели и git держат слоты шлюза
    except BaseException:            # noqa: BLE001
        pass
    os._exit(128 + int(signum))


def install_stop_handlers() -> None:
    """Принимать сигналы остановки. Только из `__main__` (главный поток): тесты вызывают
    `main()` внутри своего процесса и обработчиков не получают."""
    import signal
    for name in ("SIGTERM", "SIGINT", "SIGBREAK"):
        sig = getattr(signal, name, None)
        if sig is not None:
            signal.signal(sig, _on_stop)


class _ThreadRoutedStream:
    """`sys.stdout`/`sys.stderr`, перехват которых действует для одного потока.

    `contextlib.redirect_stdout` подменяет поток вывода всему процессу. Разбор идёт в
    несколько потоков, и подмены переплетались: поток восстанавливал «прежним» буфер
    соседа, и дальше весь вывод процесса уходил в брошенный буфер. На прогоне PRJ-A
    22.09.2026 консоль разбора оборвалась на пятой строке из сорока — без отчёта, итога и
    строки «Источников в плане», по которой маршрут считает остаток цикла.
    """

    def __init__(self, real):
        self._real = real
        self._local = threading.local()

    def _target(self):
        return getattr(self._local, "buf", None) or self._real

    def write(self, s):
        return self._target().write(s)

    def flush(self):
        return self._target().flush()

    def __getattr__(self, name):
        return getattr(self._real, name)


_ROUTE_LOCK = threading.Lock()


@contextlib.contextmanager
def capture_this_thread(out, err):
    """Вывод ЭТОГО потока — в `out`/`err`; остальные потоки печатают как печатали."""
    with _ROUTE_LOCK:
        if not isinstance(sys.stdout, _ThreadRoutedStream):
            sys.stdout = _ThreadRoutedStream(sys.stdout)
        if not isinstance(sys.stderr, _ThreadRoutedStream):
            sys.stderr = _ThreadRoutedStream(sys.stderr)
        so, se = sys.stdout, sys.stderr
    prev = (getattr(so._local, "buf", None), getattr(se._local, "buf", None))
    so._local.buf, se._local.buf = out, err
    try:
        yield
    finally:
        so._local.buf, se._local.buf = prev


def run_build_plan(cwd: str, args: list, timeout: int = 300) -> dict:
    """build_plan.py в-процессе: те же побочные эффекты, без Popen. → как run_command.

    Режимы, которыми пользуется solve_source: --card и --done. Модуль не импортируется —
    прежний путь, subprocess, без падения.

    `timeout` относится только к этому фолбэку, и это названо вслух, а не спрятано:
    прервать синхронный вызов в своём процессе нечем — поток в Python не убить. Цена
    приемлема потому, что в-процессе идёт локальный ввод-вывод (прочитать источник,
    записать карточку), а не обращение к сети: висеть тут может только сломанная
    файловая система, и её таймаут всё равно не чинит.
    """
    allowed, why = AG.write_allowed("build_plan.py", args)
    if not allowed:
        return {"ok": False, "refused": why, "rc": None, "out": ""}
    if _RUN["finishing"]:
        return {"ok": False, "refused": "остановка", "rc": None, "out": ""}

    # Сеть безопасности — только на импорт. Раньше `except Exception` накрывал и сборку,
    # а фолбэк перезапускал ту же команду подпроцессом: падение ПОСЛЕ частичной записи
    # карточки означало вторую запись. Сбой сборки — это сбой шага, а не повод выполнить
    # его ещё раз другим способом.
    try:
        mod = _bp_import(cwd)
    except Exception:  # noqa: BLE001 — модуль не поднялся: прежний путь, без падения
        return run_command(cwd, "build_plan.py", args, timeout=timeout)

    out, err = io.StringIO(), io.StringIO()
    try:
        with capture_this_thread(out, err):
            if "--card" in args:
                # Путь источника остаётся ОТНОСИТЕЛЬНЫМ: он уходит в `source:` карточки
                # и по нему потом сверяется отметка «разобрано». Читать от корня проекта
                # `build_card` умеет сам — через `root`. Так длинная часть работы (чтение
                # источника и запись карточки) обходится без os.chdir: папка процесса
                # общая на все потоки, и менять её ради одного чтения нельзя.
                with _BP_LOCK:
                    rc = mod.build_card(_bp_flag(args, "--card"), _bp_flag(args, "--source"),
                                        _bp_flag(args, "--sections"),
                                        _bp_flag(args, "--to", _DEFAULT_CARD_SECTION),
                                        "--apply" in args, _bp_flag(args, "--summary"),
                                        _bp_flag(args, "--paras"), root=cwd,
                                        by=_bp_flag(args, "--by"))
            elif "--append" in args:
                # Дополнение идёт тем же путём, что и сборка: один процесс, без chdir.
                # Замок общий с `--card` — обе операции пишут карточки, и параллельные
                # потоки не должны сойтись на одном файле.
                with _BP_LOCK:
                    rc = mod.build_card("", _bp_flag(args, "--source"),
                                        _bp_flag(args, "--sections"),
                                        _bp_flag(args, "--to", _DEFAULT_CARD_SECTION),
                                        "--apply" in args, _bp_flag(args, "--summary"),
                                        _bp_flag(args, "--paras"), root=cwd,
                                        append_to=_bp_flag(args, "--append"))
            elif "--done" in args:
                # Путь остаётся относительным: `mark_done` кладёт его КЛЮЧОМ в манифест и
                # сверяет с полем `source:` карточек, где он тоже относительный —
                # абсолютный ключ развалил бы сверку. А читать файл `mark_done` умеет от
                # корня, через `root`: папка процесса общая на все потоки, и уводить её
                # даже на короткую операцию нельзя.
                with _BP_LOCK:
                    manifest = mod.load_manifest()
                    manifest.setdefault("sources", {})
                    rc = mod.mark_done(manifest, _bp_flag(args, "--done"),
                                       int(_bp_flag(args, "--cards", "0") or 0),
                                       _bp_flag(args, "--empty"), root=cwd)
            else:
                raise ValueError("режим не поддерживается в-процессе: " + " ".join(args))
    except Exception as ex:  # noqa: BLE001 — сбой сборки: шаг провален, повтора нет
        # Причина идёт ПЕРВОЙ строкой: отчёт показывает хвост вывода, и трассировка,
        # напечатанная кем-то до нас, вытесняла бы её — в журнале оставалось «~~~~^^^^»,
        # по которому нельзя ни понять, ни воспроизвести. Поймано на живой пересборке.
        why = f"build_plan: {type(ex).__name__}: {ex}"
        return {"ok": False, "rc": 1, "refused": "", "why": why,
                "out": (why + "\n" + (out.getvalue() or "") + (err.getvalue() or "")).strip()}
    return {"ok": rc == 0, "rc": rc,
            "out": ((out.getvalue() or "") + (err.getvalue() or "")).strip(),
            "refused": ""}


# ------------------------------------------------------------------ задача: выделение

MIN_DEFINITION = 20      # короче — не определение, а обрывок фразы
EXTRACT_LIMIT = 6        # сколько сущностей выносить из одной карточки за прогон


def drop_invented_links(thesis: str, root: str) -> tuple:
    """Снять ссылки на карточки, которых нет. → (текст, сколько снято).

    Тезису разрешено связывать — но только с тем, что в базе есть. Ссылка на выдуманное
    имя ведёт в никуда, а `kb:repair --stubs` заводит под неё пустую карточку: база
    растёт именами, которых никто не называл. Имя остаётся в тексте словами, знание не
    страдает.
    """
    import aurora_common as AC
    here = os.getcwd()
    try:
        if root:
            os.chdir(root)
        known = {os.path.basename(p)[:-3]
                 for p in AC.walk_md(AC.KB_ROOT, skip_service=True, skip_archive=True)}
    except OSError:
        return thesis, 0
    finally:
        os.chdir(here)
    dropped = 0

    def sub(m):
        nonlocal dropped
        name = m.group(1).split("#")[0].strip()
        if name in known:
            return m.group(0)
        dropped += 1
        return m.group(2) or name          # подпись, если была, иначе само имя

    fixed = re.sub(r"\[\[([^\]|#]+?)(?:#[^\]|]*)?(?:\|([^\]]*))?\]\]", sub, thesis)
    return fixed, dropped


def thesis_of(text: str) -> str:
    """Тезис карточки — то, что написала модель, до раздела дословного текста."""
    from aurora_common import card_body
    return card_body(text).split("## Источник (перенесено дословно)", 1)[0]


_EXTRACT_LOCK = threading.Lock()   # запись выделенных определений — по одному потоку


def sentences(text: str) -> list:
    """Предложения тезиса как они написаны: по концу фразы и по строкам."""
    return [p.strip() for p in re.split(r"(?<=[.!?;])\s+|\n+", text or "") if p.strip()]


def sentence_key(sentence: str) -> str:
    """Ключ предложения для сравнения: без ссылок-скобок, регистра и лишних пробелов."""
    t = re.sub(r"\[\[[^\]|]+\|([^\]]+)\]\]", r"\1", sentence)
    t = re.sub(r"\[\[([^\]|#]+)(?:#[^\]]*)?\]\]", r"\1", t)
    return " ".join(t.split()).lower()


def examined_thesis(text: str, fm: dict) -> str:
    """Тезис, по которому карточку уже осматривали. Пусто — не осматривали или не восстановить.

    Отметка `extracted` держит дату осмотренного тезиса, а переписанный тезис кладёт
    прежний в историю карточки. Если после осмотра тезис переписан ровно один раз, прежний
    в последней записи истории — тот самый, осмотренный. Переписан дважды и больше — какой
    из прежних видела модель, уже не сказать: осматриваем целиком.
    """
    from aurora_common import FOOTER
    seen = (fm.get("extracted") or "").strip()
    if not seen or FOOTER not in text:
        return ""
    hist = text.split(FOOTER, 1)[1]
    entries = re.findall(r"^- (\d{4}-\d{2}-\d{2}): тезис пересобран.*?<details><summary>"
                         r"прежний тезис</summary>\n(.*?)\n\s*</details>", hist, re.M | re.S)
    after = [body for day, body in entries if day > seen]
    if len(after) != 1:
        return ""
    return "\n".join(line[2:] if line.startswith("  ") else line
                     for line in after[0].splitlines()).strip()


def fresh_part(thesis: str, examined: str) -> str:
    """Предложения тезиса, которых не было в осмотренном. Пусто — нового текста нет."""
    old = {sentence_key(x) for x in sentences(examined)}
    return "\n".join(x for x in sentences(thesis) if sentence_key(x) not in old)


def extract_card(cfg: dict, path: str, call=None, apply: bool = False,
                 deadline: float = 0.0, prefer: int = 0) -> dict:
    """Вынести из карточки чужие определения в их собственные карточки. → шаг отчёта.

    Обратная сторона правила «карточка — сущность»: знание о ФЦОД, попутно объяснённое
    внутри карточки про аналитический баланс, живёт не там. Его найдут по слову «ФЦОД»,
    а лежит оно внутри чужого тезиса — и не найдётся.

    Перенос — механика, а не пересказ: движок ищет присланный моделью кусок в тезисе
    ПОДСТРОКОЙ и переносит его посимвольно. Не нашёл — выделение отменяется целиком, без
    попыток «примерно там же». Так текст не может измениться при переезде: единственное,
    что делает движок, — вырезает и вставляет.

    Текст не может и пропасть. Куда бы он ни ехал — в новую карточку, в пустышку или в
    существующую, — он туда ложится; ход, который вырезал бы кусок и никуда не положил,
    невозможен по построению.
    """
    call = call or AG.call_role
    from aurora_common import (frontmatter,
                               is_placeholder)
    step = {"card": os.path.basename(path)[:-3], "status": "пропущена", "note": "",
            "made": [], "backends": []}
    text = open(path, encoding="utf-8", errors="ignore").read()
    fm = frontmatter(text)
    # Пропуск — это РЕЗУЛЬТАТ осмотра, а не его отсутствие: карточку посмотрели и
    # решили, что выносить нечего. Без отметки она возвращается в очередь при каждом
    # запуске навсегда — отсюда «сколько ни гоняй, всегда куча работы». Отметка держит
    # дату тезиса: перепишут тезис — карточка вернётся сама.
    if is_placeholder(fm, text) or (fm.get("kind") or "").strip().strip('"') != "knowledge":
        step["note"] = "не карточка знания"
        if apply:
            mark_examined(path, fm)
        return step
    thesis = thesis_of(text)
    if len(" ".join(thesis.split())) < 200:
        step["note"] = "тезис короток — выносить нечего"
        if apply:
            mark_examined(path, fm)
        return step

    # Переписанный тезис осматривается только в новой части. Всё, что в нём уже было,
    # модель видела и решила; прогон PRJ-B 24.09.2026 осмотрел 40 переписанных карточек
    # целиком за 15 минут — и не вынес ни одного нового определения (PRJ-A: 0 из 13 и 0 из
    # 14 при повторных осмотрах; при первом — 30 из 478). Нового текста нет — модель не нужна.
    scope = thesis
    was = examined_thesis(text, fm)
    if was:
        scope = fresh_part(thesis, was)
        if not scope:
            step["note"] = "тезис переписан без нового текста — осмотрен прежде"
            if apply:
                mark_examined(path, fm)
            return step
        step["scope"] = "новая часть тезиса"

    root = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(path))))
    known = candidates_block(candidates_for(root, cfg, scope, limit=8, appendable=True))
    title = (fm.get("title") or step["card"]).strip().strip('"')
    r = call(cfg, "planner", [{"role": "user", "content": with_terms(
        PROMPT_EXTRACT.format(title=title, known=known, thesis=(
            scope if scope is thesis else "(только новые предложения переписанного тезиса; "
            "остальное уже осмотрено)\n\n" + scope)[:8000]),
        scope, root)}], deadline=deadline or (time.time() + AG.call_budget(cfg, "planner")),
        prefer=prefer, output_model="ExtractResult")
    step["backends"].append(r.get("backend"))
    if not r["ok"]:
        fail_step(step, model_fail_note(r), r, key="note")
        return step
    data, shape_why = checked_json(r["text"], "ExtractResult")
    plan = (data or {}).get("extract")
    if plan is None:
        fail_step(step, shape_why or "модель ответила не JSON", r, key="note")
        return step
    step.update(apply_extract_plan(root, path, text, thesis, plan, apply))
    return step


def swap_definition(root: str, text: str, term: str, definition: str, keep: str) -> str:
    """Заменить в тезисе определение термина ссылкой на его карточку. → новый тезис (не нашлось — тот же).

    «Термин (расшифровка)» заменяется целиком на ссылку. Иначе от конструкции остаются скобки, и в тексте выходит
    «введена УСН ([[УСН]])» — имя дважды и пустая скобка. Так и вышло на первом живом прогоне.
    """
    if definition not in text:
        return text
    paren = f"{term} ({definition})"
    # Ссылка ведёт на имя карточки, которую перенос найдёт или заведёт, а подпись —
    # слово из текста. Раньше ставилось `[[Итоговый ЭСФ]]` при карточке «Итоговый-ЭСФ»:
    # до хвоста маршрута база жила с битыми ссылками (на PRJ-A 22.09 — 26 штук).
    link = definition_link(root, term)
    if paren in text:
        return text.replace(paren, (keep + " " if keep else "") + link, 1)
    at = text.find(definition)
    start, before = at, text[:at]
    # «Связка», повторяющая текст прямо перед определением, — эхо, а не связка: она и
    # так остаётся в тексте. Вставленная ещё раз, она дала на PRJ-A 22.09 «Закрытие
    # расхождений описывается как Закрытие расхождений описывается как [[…]]».
    if keep and " ".join(before.split()).endswith(" ".join(keep.split())):
        keep = ""
    # Термин прямо перед своим определением уходит вместе с ним, как в «термин
    # (расшифровка)»: иначе «Автоматические связи [[Автоматические связи]]» — имя
    # дважды. Так же и пример из самого задания: «подсистемы ФЦОД, которая является…»
    # давал «подсистемы ФЦОД, [[ФЦОД]]», а задуман «подсистемы [[ФЦОД]]».
    named = re.search(r"(?<!\w)«?" + re.escape(term) + r"»?[\s,—–:-]*$", before)
    if named and not keep:
        start = named.start()
    replacement = (keep + " " if keep else "") + link
    tail = text[at + len(definition):]
    return text[:start] + replacement + tail


def tidy_after_swaps(root: str, thesis_text: str, terms: list) -> str:
    """Определение уехало в свою карточку, и от предложения могла остаться одна ссылка: «[[ДОК]]» или «Заявители —
    [[Заявители]].» (PRJ-C, 1.144.1). Такое предложение уходит, а термин получает ссылку там, где тезис его
    упоминает (`drop_echo_sentences`)."""
    from aurora_common import drop_echo_sentences
    out, _echo = drop_echo_sentences(thesis_text)
    for term in terms:
        link = definition_link(root, term)
        target = link[2:-2].split("|", 1)[0]
        if f"[[{target}" in out:
            continue
        m = re.search(r"(?<![\w\[|])" + re.escape(term) + r"(?![\w\]|])", out)
        if m:
            label = f"[[{target}]]" if target == m.group(0) else f"[[{target}|{m.group(0)}]]"
            out = out[:m.start()] + label + out[m.end():]
    return out


def apply_extract_plan(root: str, path: str, text: str, thesis: str, plan: list,
                       apply: bool) -> dict:
    """Перенести чужие определения по плану модели. → {status, made, note}.

    Одно правило на движок: план даёт и отдельный осмотр (`agent:extract`), и тезис,
    написанный одним проходом (`agent:distill`). Перенос — механика: кусок ищется в тезисе
    подстрокой и переезжает посимвольно; не нашёлся — перенос отменяется целиком.

    Карточку термина пишет единый вход шаблонов. Термин, чью карточку шаблон не принял, остаётся в тезисе как был:
    определение не вырезается, пока ему некуда лечь.
    """
    from aurora_common import card_sources, frontmatter
    out = {"status": "", "made": [], "note": ""}
    new_thesis, made = thesis, []
    for item in plan[:EXTRACT_LIMIT]:
        term = str(item.get("term") or "").strip()
        definition = str(item.get("definition") or "").strip()
        keep = str(item.get("keep") or "").strip()
        if not term or len(definition) < MIN_DEFINITION:
            continue
        if definition not in new_thesis:
            # Кусок не найден дословно: модель его пересказала. Молча взять похожее
            # значило бы переписать знание под видом переноса.
            out["note"] = (out["note"] + f"; «{term}»: определение не найдено дословно"
                           ).strip("; ")
            continue
        if closed_to_definitions(root, term, definition):
            # Словарь и карточку документа модель не пишет: их текст — выгрузка справочника
            # или сам документ. Определения там нет — переносить некуда, и кусок остаётся на
            # месте: вырезать его значило бы потерять. Ссылку на термин поставит связывание.
            out["note"] = (out["note"] + f"; «{term}» — карточка словаря или документа: "
                           "определение оставлено на месте").strip("; ")
            continue
        new_thesis = swap_definition(root, new_thesis, term, definition, keep)
        made.append((term, definition, keep))

    if made:
        new_thesis = tidy_after_swaps(root, new_thesis, [t_ for t_, _d, _k in made])

    if not made:
        out["status"] = "нечего выносить"
        if apply:
            mark_examined(path, frontmatter(text))
        return out

    out["made"] = [term for term, _d, _k in made]
    out["status"] = "вынесено" if apply else "вынес бы"
    if not apply:
        return out

    # Замок на запись: осмотр идёт в несколько потоков, и две карточки могут вынести
    # определение ОДНОГО термина. Без замка оба потока заведут ему карточку — получится
    # две об одном, ровно то, против чего вся накопительная механика. Модель при этом
    # ждёт параллельно: под замком только запись, а она быстрая.
    # Вынесенное знание пришло из тех же документов, что и донор. Без этого новая карточка
    # заводилась с `sources: []`, не доверялась никогда и переживала снос базы.
    donor = card_sources(text)
    with _EXTRACT_LOCK:
        placed, kept_in_thesis = [], []
        for term, definition, keep in made:
            # Ссылка «перенесено из» ведёт по ИМЕНИ карточки, а не по заголовку:
            # заголовок может содержать двоеточие, проценты и запятые, которых в имени
            # файла нет, и такая ссылка не разрешается. Поймано на живой пересборке.
            try:
                place_definition(root, term, definition, os.path.basename(path)[:-3],
                                 donor_sources=donor)
                placed.append((term, definition, keep))
            except REFUSALS as e:
                kept_in_thesis.append(term)
                out["note"] = (out["note"] + f"; «{term}»: шаблон не принял карточку — определение оставлено на "
                               f"месте ({e})").strip("; ")
                AG.record_failure(rel_or_abs(path), str(e), None, "запись по шаблону")
        if kept_in_thesis:
            # Тезис пересчитывается только по тем терминам, чьи карточки легли: остальные определения на месте.
            new_thesis = thesis
            for term, definition, keep in placed:
                new_thesis = swap_definition(root, new_thesis, term, definition, keep)
            if placed:
                new_thesis = tidy_after_swaps(root, new_thesis, [t_ for t_, _d, _k in placed])
            out["made"] = [term for term, _d, _k in placed]
            if not placed:
                out["status"] = "нечего выносить"
                mark_examined(path, frontmatter(text))
                return out
        # Карточку читаем заново: пока модель думала, соседний поток мог дописать в эту же
        # карточку чужое определение (она бывает местом назначения). Запись по тексту,
        # прочитанному до вызова модели, стирала бы его — а из карточки-источника оно уже
        # вырезано: знание пропадало вовсе.
        with CT.card_lock(path):               # перечитать и записать одним заходом: между ними чужая правка не втиснется
            with open(path, encoding="utf-8", errors="ignore") as f:
                fresh = f.read()
            if thesis not in fresh:
                fail_step(out, (out["note"] + "; карточка изменилась во время осмотра — "
                                "тезис не тронут, определения лежат в своих карточках").strip("; "),
                          subject=path)
                return out
            _done, why = CT.try_write_card(path, fresh.replace(thesis, new_thesis, 1), op="body")
        if why:
            # Карточки терминов уже легли, а тезис шаблон не принял: определения живут в двух местах, ничего не
            # потеряно; ссылку поставит связывание. Шаг называет причину.
            return refuse_step(out, (out["note"] + "; " + why).strip("; "), path)
    mark_examined(path, frontmatter(open(path, encoding="utf-8", errors="ignore").read()))
    return out


def mark_examined(path: str, fm: dict) -> None:
    """Отметить, что карточку осматривали по её нынешнему тезису.

    Отметка держит дату тезиса, а не свою: перепишут тезис — она перестанет совпадать, и
    карточка вернётся на осмотр сама. Своя дата этого не умеет, и «осмотрено» пришлось бы
    снимать руками, о чём никто не помнит.
    """
    from aurora_common import with_fields
    stamp = (fm.get("distilled") or "").strip()
    if not stamp:
        return
    with CT.card_lock(path):                  # читать-менять-писать целиком: чужое определение не затрёт отметка
        text = open(path, encoding="utf-8", errors="ignore").read()
        put_header(path, with_fields(text, {"extracted": stamp}), "отметка осмотра")


def canon_term(term: str) -> str:
    """Имя понятия для новой карточки: русское слово — с заглавной, идентификатор — как есть.

    Вынос заводил «текущий-расчёт», «корректировочный-счет-фактура» — имена со строчной,
    каких в базе больше нет. Латиница со строчной (`vat_report`, `kafka-connect`) — это
    имена из кода и схем, их регистр — часть имени, трогать его нельзя.
    """
    term = (term or "").strip()
    if term and term[0].isalpha() and term[0].islower() and "а" <= term[0].lower() <= "я":
        return term[0].upper() + term[1:]
    return term


def term_card(root: str, term: str) -> str:
    """Карточка термина для выноса: по имени и синонимам, затем в другой форме слова.

    Вынос заводил двойников в одном проходе и рядом с уже заведёнными: термин приходит в
    той форме, в какой назван в тексте («заявители», «текущего расчёта»). → путь или пусто.
    """
    sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
    import build_plan as BP
    return BP.find_card(term, root) or BP.find_by_term_key(term, root)


def definition_link(root: str, term: str) -> str:
    """`[[Имя-карточки|термин]]` — на ту карточку, куда `place_definition` положит знание."""
    from aurora_common import card_filename
    existing = term_card(root, term)
    target = (os.path.basename(existing)[:-3] if existing
              else card_filename(canon_term(term)))
    return f"[[{target}]]" if target == term else f"[[{target}|{term}]]"


CLOSED_KINDS = ("dictionary", "document")   # их текст модель не пишет и не пополняет


def closed_to_definitions(root: str, term: str, definition: str) -> bool:
    """Карточка термина — словарь или документ, и этого определения в ней нет?

    Вынос дописывал перенесённое определение в любую найденную карточку. Словарная
    («КПП», kind: dictionary) — выгрузка справочника, карточка документа — сам документ:
    дописанный моделью абзац в них — чужой текст под видом источника. Если определение
    там уже есть, перенос безопасен: в донора встанет ссылка, текст не теряется.
    """
    from aurora_common import card_body, frontmatter, is_placeholder
    existing = term_card(root, term)
    if not existing:
        return False
    text = open(existing, encoding="utf-8", errors="ignore").read()
    fm = frontmatter(text)
    kind = (fm.get("kind") or "").strip().strip('"')
    if kind not in CLOSED_KINDS or is_placeholder(fm, text):
        return False
    return definition.strip() not in card_body(text)


def place_definition(root: str, term: str, definition: str, came_from: str,
                     donor_sources: "list | None" = None) -> str:
    """Положить перенесённое определение в карточку термина (под замком карточек проекта: «нашли — завели» и «прочитали —
    дописали» не разрываются чужой записью, в том числе из другого процесса). → путь. Подробности — `_place_definition`."""
    from aurora_common import KB_ROOT
    with CT.card_lock(os.path.join(root, KB_ROOT, "Concepts", "_")):
        return _place_definition(root, term, definition, came_from, donor_sources)


def _place_definition(root: str, term: str, definition: str, came_from: str,
                      donor_sources: "list | None" = None) -> str:
    """Положить перенесённое определение в карточку термина. → путь.

    Три случая, и ни в одном текст не пропадает: карточки нет — заводим; лежит пустышка
    (её завёл `kb:repair --stubs` под уже существующую ссылку) — наполняем и снимаем
    отметку; карточка есть и с содержанием — дописываем, потому что выбросить принесённое
    значило бы потерять знание при переезде.

    Запись идёт через единый вход шаблонов; не принявший её шаблон поднимает `CT.TemplateViolation`, и вызывающий
    оставляет определение в тезисе донора. Карточка, которую собрал движок из источников донора, несёт
    `built: machine` и дату сверки; у донора без источников метки нет — происхождение неизвестно.
    """
    from aurora_common import KB_ROOT, card_filename
    sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

    base = os.path.join(root, KB_ROOT)
    existing = term_card(root, term)
    line = definition.strip()
    note = f"_Перенесено из [[{came_from}]]._"
    if not existing:
        # Имя — по канону (`canon_term`), а прежнее написание — синонимом: по нему термин
        # назван в тексте, и искать его будут так же.
        name = canon_term(term)
        path = os.path.join(base, "Concepts", card_filename(name) + ".md")
        sources = [x for x in (donor_sources or []) if x]
        reg = CT.registry_for(root)
        fields = {"title": name, "aliases": [term] if name != term else [], "status": "draft", "kind": "knowledge",
                  "sources": sources, "created": TODAY_STR, "updated": TODAY_STR}
        if sources:
            fields.update({"built": "machine", "source_synced": TODAY_STR})
        from aurora_common import with_meeting_mark
        card = with_meeting_mark(CT.render_card("concept", fields, f"# {name.replace(chr(34), chr(39))}\n\n{line}\n\n{note}\n",
                                                reg=reg, gap=1))
        CT.write_card_text(path, card, op="create", reg=reg)
        return path.replace("\\", "/")     # пути движка — в posix-виде, как у `walk_md`

    with CT.card_lock(existing):              # прочитать карточку-приёмник и дописать в неё — одним заходом
        return _place_into(existing, term, line, note, donor_sources)


def _place_into(existing: str, term: str, line: str, note: str, donor_sources: "list | None") -> str:
    """Тело `place_definition` для карточки, которая уже есть (вызывается под замком карточек)."""
    from aurora_common import (card_body, card_sources, frontmatter, is_placeholder, set_field, with_fields,
                               with_sources)
    text = open(existing, encoding="utf-8", errors="ignore").read()
    fm = frontmatter(text)
    if is_placeholder(fm, text):
        # Пустышку наполняем: имя под неё уже занято ссылкой, и знание ехало именно сюда.
        head, _sep, _rest = text.partition("\n---\n")
        new_head = set_field(head[3:] if head.startswith("---") else head,
                             "status", "draft")
        # Снимаем ОБА признака: `is_placeholder` читает и тег. Со снятым одним статусом
        # карточка с определением оставалась пустышкой — вне поиска и вне доли доверия.
        new_head = re.sub(r"(?m)^tags:\s*\[\s*[\"']?заготовка[\"']?\s*\]\s*$", "tags: []", new_head)
        filled = with_sources("---" + new_head + "\n---\n\n" + f"# {term}\n\n{line}\n\n{note}\n",
                              donor_sources or [])
        # Наполняет движок, и пометка происхождения встаёт сейчас, если у карточки есть источники: заготовка прежних
        # версий её не несла.
        if card_sources(filled) and not re.search(r"(?m)^built:", filled.split("\n---", 1)[0]):
            filled = with_fields(filled, {"built": "machine", "source_synced": TODAY_STR})
        from aurora_common import with_meeting_mark
        CT.write_card_text(existing, with_meeting_mark(filled), op="body")
        return existing
    body = card_body(text)
    if line in body:
        return existing          # это же определение там уже есть — второй раз не кладём
    # Дописанное знание пришло из документов донора — ими же пополняется происхождение:
    # карточка накапливает все источники, из которых наполнена (Т-5).
    from aurora_common import with_meeting_mark
    CT.write_card_text(existing, with_meeting_mark(with_sources(text.rstrip("\n") + f"\n\n{line}\n\n{note}\n", donor_sources or [])),
                       op="body")
    return existing


def run_extract(cfg: dict, cwd: str, apply: bool, limit: int = 0, call=None,
                window_min: float = 0) -> dict:
    """Пройти по карточкам знания и вынести из них чужие определения. → сводка.

    `window_min` — окно вместо бюджета шага (`--until-done`): очередь осмотра проходится
    за один запуск целиком, а не бюджетом по двадцать минут на оборот маршрута.
    """
    from aurora_common import frontmatter, is_placeholder, walk_md
    started = time.time()
    minutes = window_min or cfg["budget_min"]
    budget = started + minutes * 60
    todo = []
    for path in walk_md(os.path.join(cwd, "AuroraKnowledgeDB"), skip_service=True,
                        skip_archive=True):
        text = open(path, encoding="utf-8", errors="ignore").read()
        fm = frontmatter(text)
        if (fm.get("kind") or "").strip().strip('"') != "knowledge":
            continue
        if is_placeholder(fm, text):
            continue
        # Тезиса ещё нет — выносить нечего: `agent:distill` пройдёт раньше.
        distilled = (fm.get("distilled") or "").strip()
        if not distilled:
            continue
        # Карточку, осмотренную по этому же тезису, второй раз не смотрим. Без отметки
        # каждый оборот пересборки перебирал бы всю базу заново — на шестнадцати партиях
        # это часы вызовов модели ради ответа «нечего выносить», который уже получен.
        # Тезис переписали — отметка устарела, карточка вернётся на осмотр сама.
        seen_at = (fm.get("extracted") or "").strip()
        if seen_at and seen_at == distilled:
            continue
        todo.append(path)
    todo.sort()
    if limit:
        todo = todo[:limit]

    # Осмотр шёл В ОДИН ПОТОК, тогда как разбор и переосмысление — в несколько. На
    # маленькой базе разницы не видно, на большой она решает всё: на живом проекте в
    # 4500 карточек один оборот пересборки тратил 24 минуты из 33 именно здесь, по сто
    # десять секунд на карточку. Работа тут та же, что у соседей: ждём ответа модели,
    # а ждать можно параллельно.
    #
    # Записи под замком. Две карточки могут вынести определение ОДНОГО термина, и оба
    # потока пойдут заводить ему карточку: без замка получится две карточки об одном —
    # ровно то, против чего вся накопительная механика.
    from concurrent.futures import ThreadPoolExecutor
    slots, width = parallel_width(cfg, len(todo))
    print(f"Карточек к осмотру: {len(todo)} · "
          + (f"окно {human_time(minutes * 60)}" if window_min
             else AG.budget_text(cfg)), flush=True)
    if todo:
        print(threads_line(cfg, width), flush=True)
    steps, done = [], [0]

    def one(idx_path):
        i, path = idx_path
        if time.time() > budget:
            return None
        # Срок карточки — не срок окна: в окне на двенадцать часов лежащий шлюз держал
        # бы одну карточку до утра. Но и не фиксированные два `request_timeout`: вынос
        # рассуждает, и срок ему — по правилу рассуждающего вызова (`AG.call_budget`).
        # На прогоне PRJ-A 22.09 фиксированные 600 с дали 16 сбоев «никто не уложился».
        # Задание идёт на свой слот, как у переосмысления: без `prefer` все потоки
        # начинали с первого шлюза, а кольцо без `prefer` тянуло и тех, кому подмена
        # запрещена.
        st = extract_card(cfg, path, call, apply,
                          deadline=min(budget, time.time() + AG.call_budget(cfg, "planner")),
                          prefer=slots[(i - 1) % len(slots)] if len(slots) > 1 else 0)
        done[0] += 1
        made_names = ", ".join(st.get("made") or []) or st["status"]
        print(f"  [{done[0]}/{len(todo)}] {st['card']} → {made_names}"
              + (f" · {st['note']}" if st.get("note") else ""), flush=True)
        return st

    safe_one = guard_each(one, lambda it: (rel_or_abs(it[1]), {
        "card": os.path.basename(it[1])[:-3], "made": []}))
    with ThreadPoolExecutor(max_workers=max(1, width)) as pool:
        for st in pool.map(safe_one, list(enumerate(todo, 1))):
            if st is not None:
                steps.append(st)
    left = len(todo) - len(steps)
    if left:
        steps.append({"card": "—", "status": "стоп", "made": [],
                      "note": f"время ({human_time(minutes * 60)}) вышло, осталось {left}"})
        print(f"  стоп: бюджет исчерпан, осталось {left}", flush=True)
    made = sum(len(s.get("made") or []) for s in steps)
    # Сколько карточек ждёт тезиса ПОСЛЕ выноса — вместе с теми, что вынос сам завёл. Цикл
    # маршрута берёт последний «остаток» оборота; переосмысление сообщает его до выноса, и
    # на PRJ-A 22.09.2026 цикл счёл работу законченной, оставив две только что заведённые
    # карточки без тезиса до следующего прогона.
    # Дописанные карточки с прежним тезисом ждут шага после цикла (`--defer-refresh`) и
    # остатком оборота не считаются: иначе цикл видел «карточки: 3» оборот за оборотом и
    # выходил с «застоем» (PRJ-A 27.09.2026), хотя работа шла по плану.
    return {"steps": steps, "cards": len(todo), "made": made,
            "distill_left": len(distill_queue(cfg, cwd, defer_refresh=True)) if apply else None,
            "seconds": round(time.time() - started, 1)}


def report_extract(res: dict, apply: bool) -> str:
    L = [f"# Выделение сущностей — {utc_label()}", "",
         f"Просмотрено карточек: **{res['cards']}** · вынесено определений: "
         f"**{res['made']}** · {res['seconds']} с", ""]
    if res.get("distill_left") is not None:
        L += [f"Ждут тезиса, вместе с заведёнными выносом · осталось: {res['distill_left']}", ""]
    if not apply:
        L += ["(dry-run) Ничего не записано. Применить: `--apply`.", ""]
    L += ["Чужое определение — когда внутри рассказа об одном объекте попутно объясняется "
          "другой. Его знание живут не здесь: его ищут по имени объекта, а лежит оно "
          "внутри чужого тезиса и не находится. Перенос дословный: движок вырезает кусок "
          "и вставляет, не меняя ни символа.", ""]
    moved = [s for s in res["steps"] if s.get("made")]
    if moved:
        L += ["| Из карточки | Вынесено |", "|---|---|"]
        for s in moved[:60]:
            L.append(f"| `{s['card']}` | " + ", ".join(f"[[{m}]]" for m in s["made"]) + " |")
        L.append("")
    trouble = [s for s in res["steps"] if s["status"] == "сбой" or s.get("note")]
    if trouble:
        L += ["## Не сделано", ""]
        for s in trouble[:20]:
            L.append(f"- `{s['card']}` — {s['note'] or s['status']}")
        L.append("")
        L.append("«Определение не найдено дословно» значит, что модель его пересказала. "
                 "Перенос отменён намеренно: взять похожее — переписать знание под видом "
                 "переезда.")
    return "\n".join(L)


# ------------------------------------------------------------------ задача: связывание

PROMPT_RELINK = """Ты расставляешь связи в готовом тезисе карточки. Текст тезиса не меняется: ты
только называешь, где в нём упомянуты карточки из списка.

Карточка: {title}
Её тезис (ссылки `[[…]]`, которые в нём уже стоят, поставил движок — их не повторяй):

{thesis}

{known}Найди в тезисе упоминания сущностей из списка и верни JSON:

{{"links": [{{"phrase": "кусок тезиса буква в букву", "card": "Имя карточки из списка"}}]}}

Правила, они же критерии проверки:

1. `phrase` — точный кусок тезиса, как он там написан: тот же падеж, те же буквы. Движок
   ищет его в тексте дословно; не нашёл — связь отброшена.
2. `card` — имя из списка, буква в букву. Карточек не из списка не называй.
3. Одна карточка — одна связь, при первом упоминании. На саму себя карточка не ссылается.
4. Связь — только если фраза называет ИМЕННО эту сущность, а не соседнюю тему.
5. Связывать нечего — верни {{"links": []}}. Это нормальный исход.

Верни только JSON, без пояснений вокруг."""


PROMPT_RELINK_SPLIT = """Ты расставляешь связи в готовом тезисе карточки. Текст тезиса не меняется: ты
только называешь, где в нём упомянуты карточки из списка.

Правила, они же критерии проверки:

1. `phrase` — точный кусок тезиса, как он там написан: тот же падеж, те же буквы. Движок
   ищет его в тексте дословно; не нашёл — связь отброшена.
2. `card` — имя из списка, буква в букву. Карточек не из списка не называй.
3. Одна карточка — одна связь, при первом упоминании. На саму себя карточка не ссылается.
4. Связь — только если фраза называет ИМЕННО эту сущность, а не соседнюю тему.
5. Связывать нечего — верни {{"links": []}}. Это нормальный исход.

Верни только JSON, без пояснений вокруг.

@@ДАННЫЕ@@

Карточка: {title}
Её тезис (ссылки `[[…]]`, которые в нём уже стоят, поставил движок — их не повторяй):

{thesis}

{known}"""


def strip_links(text: str) -> str:
    """Текст без разметки ссылок: `[[Имя|подпись]]` → `подпись`, `[[Имя]]` → `Имя`.

    По нему сверяется, что модель ТОЛЬКО расставила связи. Сравнение посимвольное после
    схлопывания пробелов: перенос строки внутри абзаца — не правка текста, а вёрстка.
    """
    return " ".join(plain_links(text).split())


def plain_links(text: str, readable: bool = False) -> str:
    """Текст со ссылками, развёрнутыми в слова; строки на месте.

    `readable` — для чтения: имя-ссылка без подписи читается словами («Отчет-по-НДС» →
    «Отчет по НДС»). Так тезис читает Момус: ссылку проверил движок (выдуманные снимаются,
    `drop_invented_links`), а судить Момусу — факты. Видя разметку, он считал саму ссылку
    утверждением без опоры: на замере PRJ-A 22.09.2026 — больше половины его находок.
    """
    def word(m):
        if m.group(2):
            return m.group(2)
        return m.group(1).replace("-", " ") if readable else m.group(1)
    return re.sub(r"\[\[([^\]|#]+?)(?:#[^\]|]*)?(?:\|([^\]]*))?\]\]", word, text)


_LINK_ANY = re.compile(r"\[\[([^\]|#]+?)(?:#[^\]|]*)?(?:\|([^\]]*))?\]\]")


def rescue_links(got: str, thesis: str) -> tuple:
    """Связи из ответа, где модель заодно изменила текст, — в исходный тезис. → (текст, n).

    Для каждой ссылки ответа ищем её подпись в исходном тезисе дословно, по границе слова и
    вне уже стоящих ссылок, и оборачиваем первое вхождение. Текст знания не меняется ни на
    символ — меняется только разметка, как и положено связыванию. Не нашлась подпись — эта
    связь не переносится.
    """
    out, moved = thesis, 0
    for m in _LINK_ANY.finditer(got):
        target = m.group(1).strip()
        label = (m.group(2) or m.group(1)).strip()
        if not target or not label:
            continue
        taken = [(x.start(), x.end()) for x in _LINK_ANY.finditer(out)]
        pos = -1
        for hit in re.finditer(re.escape(label), out):
            a, b = hit.start(), hit.end()
            if any(a < e and s < b for s, e in taken):
                continue          # задевает стоящую ссылку хотя бы краем
            if (a and out[a - 1].isalnum()) or (b < len(out) and out[b].isalnum()):
                continue          # середина слова — не упоминание
            pos = a
            break
        if pos < 0:
            continue
        link = f"[[{target}]]" if label == target else f"[[{target}|{label}]]"
        out = out[:pos] + link + out[pos + len(label):]
        moved += 1
    return out, moved


def relink_card(cfg: dict, path: str, call=None, apply: bool = False,
                deadline: float = 0.0, prefer: int = 0) -> dict:
    """Расставить связи в готовом тезисе. Текст не меняется. → шаг отчёта.

    Отдельный ход, а не пересборка тезиса: тексты уже написаны и проверены Момусом,
    переписывать их ради связей значит рисковать знанием там, где риска не требуется.

    С 1.138.0 ход в два шага. Сначала механика ставит ссылки на карточки, чьё имя,
    заголовок или однозначный синоним названы в тексте, — и в других падежах тоже
    (`mechanical_links`). Замер 27.09.2026: так находится 44–92 % ссылок, которые раньше
    ставила модель. Потом модель смотрит на оставшихся кандидатов и возвращает только пары
    «фраза тезиса → карточка»; вставляет их движок, дословно. Раньше модель возвращала
    тезис целиком, и в среднем 7 тысяч токенов ответа на карточку уходили на то, чтобы
    переписать его буква в букву, а правка «заодно» отбрасывала ответ.
    """
    call = call or AG.call_role
    from aurora_common import frontmatter, is_placeholder
    step = {"card": os.path.basename(path)[:-3], "status": "пропущена", "added": 0,
            "note": "", "backends": [], "mechanical": 0}
    sig = _card_sig(path)             # снимок, по которому ставятся связи: запись сверит его с файлом (BL-SEC-15)
    text = open(path, encoding="utf-8", errors="ignore").read()
    fm = frontmatter(text)
    if is_placeholder(fm, text) or (fm.get("kind") or "").strip().strip('"') != "knowledge":
        return step
    whole = thesis_of(text)
    # Заголовок карточки в разметке не нуждается: отрезаем его и приставляем обратно сами —
    # связывать надо текст знания, а не вёрстку вокруг него.
    head, body_start = "", 0
    m = re.match(r"\s*#[^\n]*\n+", whole)
    if m:
        head, body_start = m.group(0), m.end()
    thesis = whole[body_start:]
    if len(" ".join(thesis.split())) < 120:
        step["note"] = "тезис короток"
        return step

    root = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(path))))
    title = (fm.get("title") or step["card"]).strip().strip('"')
    before = len(re.findall(r"\[\[", thesis))
    got, placed = mechanical_links(thesis, root, step["card"])
    step["mechanical"] = len(placed)
    linked = {x.group(1).strip() for x in _LINK_ANY.finditer(got)}
    # Заготовки в цели ссылок не берём: пустая карточка не должна обещать содержание.
    near = candidates_for(root, cfg, title + "\n" + thesis, limit=CANDIDATES, stubs=False)
    near = [c for c in near if c[0] != step["card"] and c[0] not in linked]
    failed = ""
    if near:
        template = (PROMPT_RELINK_SPLIT
                    if os.environ.get("AURORA_AGENT_PREFIX_SPLIT") == "1"
                    else PROMPT_RELINK)
        ask = prompt_messages(template.format(
            title=title, thesis=got, known=links_block(near)))
        r = call(cfg, "worker", ask,
                 deadline=deadline or (time.time() + AG.call_budget(cfg, "worker")),
                 prefer=prefer, output_model="RelinkResult")
        step["backends"].append(r.get("backend"))
        if not r["ok"]:
            if not placed:
                fail_step(step, model_fail_note(r), r, key="note")
                return step
            failed = "модель не ответила: " + model_fail_note(r)
        else:
            data, shape_why = checked_json(r.get("text") or "", "RelinkResult")
            pairs = data.get("links") if isinstance(data, dict) else None
            if not isinstance(pairs, list):
                failed = shape_why or "ответ модели не разобран как JSON"
            else:
                allowed = {n for n, _s, _b in near}
                # Пары вставляются по одной, и каждая сверяется с текстом: пара, которая
                # задела бы текст, пропускается, а не роняет остальные связи карточки.
                for p in pairs:
                    if not isinstance(p, dict):
                        continue
                    card_name = str(p.get("card", "")).strip()
                    phrase = " ".join(str(p.get("phrase", "")).split())
                    if card_name not in allowed or not phrase:
                        continue
                    mark = f"[[{card_name}]]" if phrase == card_name else f"[[{card_name}|{phrase}]]"
                    tried, _n = rescue_links(mark, got)
                    if strip_links(tried) == strip_links(thesis):
                        got = tried
    elif not placed:
        step["note"] = "не с чем связывать"
        return step
    got, invented = drop_invented_links(got, root)
    if strip_links(got) != strip_links(thesis):
        # Вставка разметки текст не меняет — это проверка движка, а не надежда на модель.
        step.update(status="отброшен", note="связывание задело текст — ничего не записано")
        return step
    step["added"] = max(0, len(re.findall(r"\[\[", got)) - before)
    if invented:
        step["note"] = f"снято выдуманных: {invented}"
    if failed:
        # Механика своё сделала, модель — нет: пишем найденное механикой, но карточку не
        # отмечаем связанной — следующий прогон спросит модель снова.
        step["note"] = (step["note"] + "; " if step["note"] else "") + failed
        step["status"] = "отброшен"
    elif step["added"] <= 0:
        step["status"] = "нечего связывать"
        return step
    else:
        step["status"] = "связана" if apply else "связал бы"
    if apply and step["added"] > 0:
        # За тезисом в карточке идёт раздел дословного текста: хвост пустых строк
        # возвращаем, иначе заголовок прилипает к последней фразе.
        from aurora_common import unglue_quotes
        tail = whole[len(whole.rstrip()):]
        written, _n = unglue_quotes(text.replace(whole, head + got.rstrip() + tail, 1))
        try:
            _done, why = CT.try_write_card(path, written, op="body", expect_sig=sig)
        except CARD_BUSY:
            step.update(status=CHANGED, added=0, note="карточка изменена во время связывания — связи не записаны, "
                                                      "карточка вернётся в очередь")
            return step
        if why:
            step["added"] = 0
            return refuse_step(step, why, path, "отброшен")
    return step


_MECH: dict = {}         # {корень: (когда собрано, [(форма, имя карточки, выражение)])}
_MECH_LOCK = threading.Lock()


def _word_rx(w: str) -> str:
    """Слово с окончанием: «проверка» находит «проверки», «проверкой». Короткое — дословно."""
    if len(w) >= 6 and w.isalpha():
        return re.escape(w[:len(w) - 2]) + r"\w{0,4}"
    return re.escape(w)


def _mech_forms(cwd: str) -> list:
    """Формы имён карточек для механического связывания. Раз на прогон, по TTL.

    Форма — имя файла словами, заголовок и синонимы. Синоним, которым назвались две
    карточки, адресом не считается: движок не выбирает за человека, какая имелась в виду.
    Короче пяти знаков — только аббревиатура из заглавных, по границе слова.
    Длинные формы идут первыми: «Акт налоговой проверки» раньше «Налоговой проверки».
    """
    from aurora_common import KB_ROOT, frontmatter, is_placeholder, walk_md
    with _MECH_LOCK:
        got = _MECH.get(cwd)
        if got and time.time() - got[0] <= HYB_TTL:
            return got[1]
        owners: dict = {}
        for p2 in walk_md(os.path.join(cwd, KB_ROOT), skip_service=True, skip_archive=True):
            stem = os.path.basename(p2)[:-3]
            text = open(p2, encoding="utf-8", errors="ignore").read()
            fm = frontmatter(text)
            if is_placeholder(fm, text):
                continue
            # Рубрика («Алгоритмы», «Системы») и оглавление — не сущность: слово «алгоритм»
            # в тезисе не делает их предметом. Замер 27.09.2026: механика связывала с ними
            # каждое упоминание слова; модель такие связи не ставила.
            if ((fm.get("status") or "").strip() == "index" or "тема" in (fm.get("tags") or "")
                    or (fm.get("type") or "").strip() == "moc"):
                continue
            forms = {stem.replace("-", " "), (fm.get("title") or "").strip().strip('"')}
            forms |= set(aliases(text))
            for f in forms:
                f = " ".join(f.split())
                # Короче пяти знаков — только аббревиатура («ФЦОД», «НДС»): её ищем по
                # границе слова, и «ЭСФ» внутри «ЭСФДок» не совпадает.
                if len(f) >= 5 or (len(f) >= 3 and f.isupper()):
                    owners.setdefault(f.lower(), set()).add(stem)
        rows = []
        for form, stems in owners.items():
            if len(stems) != 1:
                continue
            words = re.findall(r"\w+", form)
            if not words:
                continue
            # Окончания — только у имён из нескольких слов. Однословное имя ищется целым
            # словом: с окончанием «Участок» находил «участие» (замер 27.09.2026).
            if len(words) == 1:
                rx = r"(?<!\w)" + re.escape(words[0]) + r"(?!\w)"
            else:
                rx = r"(?<!\w)" + r"[\s\-]+".join(_word_rx(w) for w in words) + r"(?!\w)"
            rows.append((form, next(iter(stems)), re.compile(rx, re.I)))
        rows.sort(key=lambda r: -len(r[0]))
        _MECH[cwd] = (time.time(), rows)
        return rows


def mechanical_links(thesis: str, cwd: str, skip: str) -> tuple:
    """Связи, которые находит механика. → (тезис с разметкой, [имена карточек]).

    Ссылка ставится при первом упоминании, вне уже стоящих ссылок и заголовков, на
    карточку, которой ещё нет в тексте. Совпало имя дословно — `[[Имя]]`, иначе с подписью
    как в тексте: `[[Профиль-абонента|профиля абонента]]`. Текст не меняется ни на символ.
    """
    out = thesis
    have = {x.group(1).strip() for x in _LINK_ANY.finditer(out)}
    placed = []
    for _form, stem, rx in _mech_forms(cwd):
        if stem == skip or stem in have:
            continue
        taken = [(x.start(), x.end()) for x in _LINK_ANY.finditer(out)]
        for hit in rx.finditer(out):
            a, b = hit.start(), hit.end()
            if any(s <= a < e or s < b <= e for s, e in taken):
                continue
            line_start = out.rfind("\n", 0, a) + 1
            if out[line_start:a].lstrip().startswith("#"):
                continue          # заголовок — не упоминание в тексте
            label = out[a:b]
            link = f"[[{stem}]]" if label == stem else f"[[{stem}|{label}]]"
            out = out[:a] + link + out[b:]
            have.add(stem)
            placed.append(stem)
            break
    return out, placed


def run_relink(cfg: dict, cwd: str, apply: bool, limit: int = 0, call=None,
               skip=None) -> dict:
    """Пройти по карточкам знания и расставить связи в готовых тезисах.

    `skip` — карточки, отброшенные уже в этом прогоне: следующий заход их не берёт, а
    очередь держит их до следующего прогона. → ответ захода; `rejected` — отброшенные.
    """
    from aurora_common import frontmatter, is_placeholder, walk_md
    started = time.time()
    budget = started + cfg["budget_min"] * 60
    todo = []
    for path in walk_md(os.path.join(cwd, "AuroraKnowledgeDB"), skip_service=True,
                        skip_archive=True):
        text = open(path, encoding="utf-8", errors="ignore").read()
        fm = frontmatter(text)
        if (fm.get("kind") or "").strip().strip('"') != "knowledge" or is_placeholder(fm, text):
            continue
        if not (fm.get("distilled") or "").strip():
            continue                      # тезиса ещё нет — связывать нечего
        if (fm.get("relinked") or "").strip() == (fm.get("distilled") or "").strip():
            continue                      # уже связывали по этому тезису
        if skip and path in skip:
            continue                      # отброшена в этом прогоне — ждёт следующего
        todo.append(path)
    todo.sort()
    if limit:
        todo = todo[:limit]

    # Связывание шло В ОДИН ПОТОК, тогда как разбор, переосмысление и выделение — в
    # несколько. Работа тут та же самая: ждём ответа модели, а ждать можно параллельно.
    # На живой базе это сто десять секунд на карточку и тридцать часов на тысячу —
    # маршрут «Пересобрать базу с нуля» на этом шаге просто не доходил до конца.
    #
    # Замок не нужен: поток пишет только СВОЮ карточку — тело и отметку. Соседние
    # карточки он читает (список названных в тексте), но не трогает.
    from concurrent.futures import ThreadPoolExecutor
    slots, width = parallel_width(cfg, len(todo))
    print(f"Карточек к связыванию: {len(todo)} · {AG.budget_text(cfg)}", flush=True)
    if todo:
        print(threads_line(cfg, width), flush=True)
    steps, done, rejected = [], [0], []
    # Сбои подряд — это шлюз, а не карточки: так же, как у тезисов. На живом прогоне второй
    # заход связывания потратил двадцать минут на двадцать карточек и не сделал ни одной —
    # слот шлюза был занят, и каждая ждала до пятиминутного срока. Остаток ждёт следующего
    # прогона в очереди: карточка без отметки `relinked` из неё не выпадает.
    fails, fails_lock = {"row": 0, "tripped": False}, threading.Lock()

    def one(idx_path):
        i, path = idx_path
        if time.time() > budget or fails["tripped"]:
            return None
        # Задание — на свой слот, как у переосмысления и выноса (см. там).
        st = relink_card(cfg, path, call, apply, deadline=budget,
                         prefer=slots[(i - 1) % len(slots)] if len(slots) > 1 else 0)
        with fails_lock:
            # «Не уложился в срок» — шлюз жив и отвечает, просто долго: это не отказ, и
            # такой сбой счёт «подряд» не растит (см. `dead_fail`).
            fails["row"] = fails["row"] + 1 if dead_fail(st) else 0
            if fails["row"] >= FAILS_IN_A_ROW and not fails["tripped"]:
                fails["tripped"] = True
                print(f"  {FAILS_IN_A_ROW} сбоя подряд — останавливаюсь: это шлюз, а не "
                      f"карточки ({st['note'][:120]})", flush=True)
        # «пропущена» здесь наравне с остальными: карточку посмотрели и решили не
        # связывать. Не отметить её значит вернуть в очередь навсегда — на живой базе
        # после полного прогона `--until-done` очередь всё равно показывала три штуки,
        # и это были ровно пропущенные.
        # «Отброшен» — нет: связей нет, а работа не сделана. С отметкой карточка уходила из
        # очереди без единой связи (PRJ-A 22.09.2026 — 23 из 187). Теперь она ждёт
        # следующего прогона; в этом её не берут снова (`skip`).
        if apply and st["status"] in ("связана", "нечего связывать", "пропущена"):
            mark_relinked(path)
        if st["status"] == "отброшен":
            rejected.append(path)
        done[0] += 1
        # «+3» без записи читается как сделанная работа. Предпросмотр обязан говорить,
        # что он предпросмотр, в каждой строке — сводку в конце читают не всегда.
        mark = (f"+{st['added']}" if st["added"] else st["status"])
        if st["added"] and not apply:
            mark += " (предпросмотр)"
        print(f"  [{done[0]}/{len(todo)}] {st['card']} → {mark}"
              + (f" · {st['note']}" if st["note"] else ""), flush=True)
        return st

    safe_one = guard_each(one, lambda it: (rel_or_abs(it[1]), {
        "card": os.path.basename(it[1])[:-3], "added": 0}))
    with ThreadPoolExecutor(max_workers=max(1, width)) as pool:
        for st in pool.map(safe_one, list(enumerate(todo, 1))):
            if st is not None:
                steps.append(st)
    left = len(todo) - len(steps)
    if left:
        why = (f"шлюзы не отвечают — {FAILS_IN_A_ROW} сбоя подряд, остаток {left} "
               "свяжет следующий прогон" if fails["tripped"]
               else f"бюджет исчерпан, осталось {left}")
        steps.append({"card": "—", "status": "стоп", "added": 0, "note": why, "backends": []})
        print(f"  стоп: {why}", flush=True)
    added = sum(s["added"] for s in steps)
    return {"steps": steps, "cards": len(todo), "added": added, "left": left,
            "gateways_down": fails["tripped"], "seconds": round(time.time() - started, 1),
            "rejected": rejected}


def mark_relinked(path: str) -> None:
    """Отметить, что связи по этому тезису уже расставляли.

    Как и у выделения, отметка держит дату тезиса: перепишут тезис — карточка вернётся
    на связывание сама, без ручного снятия отметки.
    """
    from aurora_common import frontmatter, with_fields
    with CT.card_lock(path):
        text = open(path, encoding="utf-8", errors="ignore").read()
        stamp = (frontmatter(text).get("distilled") or "").strip()
        if stamp:
            put_header(path, with_fields(text, {"relinked": stamp}), "отметка связывания")


def report_relink(res: dict, apply: bool) -> str:
    L = [f"# Связывание тезисов — {utc_label()}", "",
         f"Карточек просмотрено: **{res['cards']}** · связей поставлено: "
         f"**{res['added']}** · {res['seconds']} с", ""]
    if not apply:
        L += ["(dry-run) Ничего не записано. Применить: `--apply`.", ""]
    mech = sum(s.get("mechanical", 0) for s in res["steps"])
    L += ["Тезис не переписывался. Ссылки на карточки, названные в тексте, поставила механика"
          + (f" ({mech})" if mech else "") + "; остальные модель назвала парами «фраза → "
          "карточка», и движок вставил каждую дословно, сверив, что текст тот же.", ""]
    got = [s for s in res["steps"] if s["added"]]
    if got:
        L += ["| Карточка | Связей |", "|---|---|"]
        L += [f"| `{s['card']}` | +{s['added']} |" for s in got[:60]]
        L.append("")
    bad = [s for s in res["steps"] if s["status"] in ("отброшен", "сбой", "стоп")]
    if bad:
        L += ["## Не сделано", ""]
        L += [f"- `{s['card']}` — {s['note'] or s['status']}" for s in bad[:20]]
        L += ["", "«Отброшен» — ответ модели не разобран или связывание задело бы текст: "
              "ссылки механики записаны, а карточка остаётся в очереди и вернётся следующим "
              "прогоном — связи не стоят того, чтобы ради них менялось знание."]
    return "\n".join(L)


# ------------------------------------------------------------------ задача: раскладка собственной части по шаблону
#
# `agent:conform` (CT-19) доводит то, что механическая миграция (`kb:conform`) не взяла: у машинной карточки знания
# собственная часть не по шаблону — первая строка не определение, лишние или перепутанные разделы. Модель не пишет
# текста: она называет НОМЕРА уже имеющихся строк (определение, продолжение абзаца, строки по разделам типа), а
# заголовки и порядок расставляет скрипт. Скрипт проверяет, что множество строк не изменилось, и только потом пишет.

PROMPT_CONFORM = """Ты раскладываешь готовый текст карточки базы знаний по разделам шаблона. Текст менять нельзя: ты
только указываешь, в каком порядке и под какими заголовками стоят уже имеющиеся строки.

Тип карточки: {type_name}. Разрешённые разделы — только эти и в таком порядке: {sections}.
Строки пронумерованы:

{segments}

Ответь строго одним JSON-объектом:
{{"lead": <номер строки-определения>, "body": [<номера строк, продолжающих первый абзац>],
  "sections": {{"<Раздел>": [<номера строк>], ...}}}}

Правила:
1. lead — строка, которая лучше всего служит определением: что это и чем отличается от соседнего.
2. Каждый номер встречается в ответе ровно один раз: в lead, в body или в одном разделе.
3. Раздел называй только из разрешённых. Нет подходящего раздела — строка идёт в body.
4. Не придумывай строк, не объединяй и не разбивай их."""

CONFORM_PARKED = os.path.join(".aurora", "state", "conform_parked.json")
CONFORM_DONE = "разложена"
CONFORM_PREVIEW = "разложил бы"
CONFORM_DROPPED = "отброшена"
CONFORM_SKIPPED = "пропущена"


def conform_assemble(plan: dict, answer) -> "tuple":
    """План и ответ модели → (новая собственная часть, "") либо ("", причина отказа). Заголовки и порядок разделов
    расставляет скрипт: модель называет только номера. Единицы соединяются так, как они стояли (`kb_conform.join_items`):
    абзацы не склеиваются, абзац после списка не становится продолжением пункта."""
    import kb_conform as KC
    if not isinstance(answer, dict):
        return "", "ответ не разобран как JSON-объект"
    items, ct = plan["items"], plan["ct"]
    n = len(items)

    def number(x, what):
        if isinstance(x, bool):
            raise ValueError(f"{what}: ожидается номер строки")
        if isinstance(x, int):
            return x
        if isinstance(x, str) and x.strip().isascii() and x.strip().isdigit():
            return int(x.strip())
        raise ValueError(f"{what}: ожидается номер строки")

    def numbers(value, what):
        if not isinstance(value, list):
            raise ValueError(f"{what}: ожидается список номеров")
        return [number(x, what) for x in value]

    try:
        lead = number(answer.get("lead"), "lead")
        body_n = numbers(answer.get("body", []), "body")
        sections = answer.get("sections", {})
        if not isinstance(sections, dict):
            raise ValueError("sections: ожидается объект")
        by_section = {}
        for name, value in sections.items():
            key = str(name).strip()
            if key not in ct.sections:
                raise ValueError(f"раздел «{str(name)[:40]}» не из списка типа")
            if key in by_section:
                raise ValueError(f"раздел «{key}» назван дважды")
            by_section[key] = numbers(value, f"sections.{key}")
    except ValueError as e:
        return "", " ".join(str(e).split())[:200]
    seen = [lead] + body_n + [x for v in by_section.values() for x in v]
    if sorted(seen) != list(range(1, n + 1)):
        return "", f"номера строк названы не по одному разу (строк {n}, названо {len(seen)})"
    if not KC.lead_ok(items[lead - 1]):
        return "", "lead — не обычный текст до 600 знаков (заголовок, список, таблица, цитата или слишком длинная)"
    out = KC.join_items(plan, [lead] + body_n)
    for name in ct.sections:
        rows = by_section.get(name)
        if rows:
            out += f"\n\n## {name}\n\n" + KC.join_items(plan, rows)
    if plan["h1"]:
        out = plan["h1"] + "\n\n" + out
    if plan["trailer"]:
        out += "\n\n" + plan["trailer"]
    if plan["marks"]:                      # пометка встречи — последней в собственной части, как её ставит `with_meeting_mark`
        out += "\n\n" + "\n".join(plan["marks"])
    return out, ""


def conform_lines(text: str):
    """Состав строк собственной части для сверки «до/после»: без пустых и без заголовков `## …` (их расставляет скрипт
    или они вне ответа модели)."""
    import collections
    return collections.Counter(ln.strip() for ln in text.split("\n") if ln.strip() and not ln.startswith("## "))


def conform_card(cfg: dict, path: str, call=None, apply: bool = False, deadline: float = 0.0, prefer: int = 0,
                 cwd: str = ".") -> dict:
    """Разложить собственную часть одной карточки по разделам её шаблона. → шаг отчёта.

    Модель называет номера строк (`PROMPT_CONFORM`), текст не пишет. Скрипт сверяет: каждый номер ровно раз; состав строк
    равен исходному; определение — обычный текст до 600 знаков; результат проходит `validate_card(strict)`. Любой
    провал — карточка не меняется, причина в шаге. Успех — запись через вход шаблонов (штамп `template:` ставит он),
    строка в «История изменений».
    """
    import kb_conform as KC
    call = call or AG.call_role
    step = {"card": os.path.basename(path)[:-3], "status": CONFORM_SKIPPED, "note": "", "backends": [], "lines": 0,
            "parked": False}
    text = KC.read_card(path)
    if text is None:
        step.update(note="файл не в UTF-8 или не читается — не трогаю", parked=True)
        return step
    reg = CT.registry_for(cwd)
    rel = os.path.relpath(path, cwd).replace("\\", "/")
    plan = KC.plan_conform(text, reg)
    if isinstance(plan, str):
        step.update(note=plan, parked=True)
        return step
    shown = "\n".join(f"{n}. {t}" if n else f"   [заголовок прежней группы: {t} — в ответ не входит]"
                      for n, t in plan["shown"])
    ct = plan["ct"]
    ask = [{"role": "user", "content": PROMPT_CONFORM.format(
        type_name=ct.name, sections=", ".join(ct.sections) or "— (разделов нет: всё идёт в body)", segments=shown)}]
    r = call(cfg, "worker", ask, deadline=deadline or (time.time() + AG.call_budget(cfg, "worker")), prefer=prefer)
    step["backends"].append(r.get("backend"))
    if not r["ok"]:
        return fail_step(step, model_fail_note(r), r, key="note")
    if KC.read_card(path) != text:          # вызов шёл минуты: человек мог править карточку — его правку не затираем
        step.update(note="файл изменился, пока шёл вызов модели — карточка вернётся в очередь")
        return step
    answer = parse_json(r.get("text") or "")
    new_own, why = conform_assemble(plan, answer)
    if not why and conform_lines(new_own) != conform_lines(plan["own"]):
        why = "состав строк изменился: ответ потерял или добавил строку"
    if why:
        step.update(status=CONFORM_DROPPED, note=why, parked=True)
        AG.record_failure(rel_or_abs(path), why, r, "разбор ответа")
        return step
    new_text = plan["prefix"] + plan["lead_ws"] + new_own + plan["trail_ws"] + plan["after"]
    dropped_heads = sum(1 for n, _t in plan["shown"] if n is None)
    new_text = KC.add_history(new_text, f"- {TODAY_STR}: собственная часть разложена по разделам шаблона "
                                        f"`{ct.template_file}` (строки перенесены без изменения текста"
                                        + ("; заголовки прежних групп заменены разделами шаблона" if dropped_heads else "") + ")")
    bad = [v for v in CT.validate_card(new_text, path=rel, reg=reg, level="strict", raw_ok=CT.thesis_raw_ok(text, new_text))
           if v.severity == "error"]
    if bad:
        why = "результат не проходит шаблон: " + "; ".join(f"{v.code}: {v.message}" for v in bad[:2])
        step.update(status=CONFORM_DROPPED, note=why, parked=True)
        AG.record_failure(rel_or_abs(path), why, r, "проверка результата")
        return step
    step["lines"] = len(plan["items"])
    if not apply:
        step.update(status=CONFORM_PREVIEW, note=f"строк {step['lines']}")
        return step
    if KC.read_card(path) != text:          # и ещё раз перед самой записью
        step.update(note="файл изменился перед записью — карточка вернётся в очередь")
        return step
    done, refusal = CT.try_write_card(path, new_text, op="body")
    if refusal:
        step["parked"] = True
        return refuse_step(step, refusal, path)
    from aurora_common import frontmatter
    if not (frontmatter(KC.read_card(path) or "").get("template") or "").strip():
        step.update(status=CONFORM_DROPPED, note="записана, но штамп не поставлен: карточка не проходит шаблон", parked=True)
        return step
    step.update(status=CONFORM_DONE, note=f"строк {step['lines']}")
    return step


def conform_queue(cwd: str, parked: "dict | None" = None) -> list:
    """Очередь `agent:conform`: карточки без штампа, у которых нарушены только разделы и определение собственной части
    (`kb_conform.queue`), без отложенных. Собирается обходом файлов и стоит даром."""
    import kb_conform as KC
    memory = parked if parked is not None else parked_cards(cwd, CONFORM_PARKED)
    return [p for p, _codes in KC.queue(cwd, CT.registry_for(cwd), parked=lambda p: KC.is_parked(cwd, p, memory))]


def run_conform(cfg: dict, cwd: str, apply: bool, limit: int = 0, call=None, skip=None) -> dict:
    """Пройти по очереди и разложить собственные части. `skip` — карточки, отброшенные в этом прогоне. → ответ захода.

    Отброшенная карточка (модель ошиблась с номерами, результат не прошёл шаблон) откладывается до правки файла: спрашивать
    модель о ней каждую ночь незачем, ответ будет тем же. Сбой шлюза не откладывает — карточка вернётся в очередь."""
    started = time.time()
    budget = started + cfg["budget_min"] * 60
    todo = [p for p in conform_queue(cwd) if not (skip and p in skip)]
    if limit:
        todo = todo[:limit]
    from concurrent.futures import ThreadPoolExecutor
    slots, width = parallel_width(cfg, len(todo))
    print(f"Карточек к раскладке: {len(todo)} · {AG.budget_text(cfg)}", flush=True)
    if todo:
        print(threads_line(cfg, width), flush=True)
    steps, done, rejected = [], [0], []
    fails, fails_lock = {"row": 0, "tripped": False}, threading.Lock()

    def one(idx_path):
        i, path = idx_path
        if time.time() > budget or fails["tripped"]:
            return None
        st = conform_card(cfg, path, call, apply, deadline=budget,
                          prefer=slots[(i - 1) % len(slots)] if len(slots) > 1 else 0, cwd=cwd)
        with fails_lock:
            fails["row"] = fails["row"] + 1 if dead_fail(st) else 0
            if fails["row"] >= FAILS_IN_A_ROW and not fails["tripped"]:
                fails["tripped"] = True
                print(f"  {FAILS_IN_A_ROW} сбоя подряд — останавливаюсь: это шлюз, а не "
                      f"карточки ({st['note'][:120]})", flush=True)
            if st.get("parked"):
                rejected.append(path)
                if apply:
                    park_card(cwd, path, refused=True, store=CONFORM_PARKED)
            done[0] += 1
        print(f"  [{done[0]}/{len(todo)}] {st['card']} → {st['status']}" + (f" · {st['note']}" if st["note"] else ""),
              flush=True)
        return st

    safe_one = guard_each(one, lambda it: (rel_or_abs(it[1]), {"card": os.path.basename(it[1])[:-3], "lines": 0}))
    with ThreadPoolExecutor(max_workers=max(1, width)) as pool:
        for st in pool.map(safe_one, list(enumerate(todo, 1))):
            if st is not None:
                steps.append(st)
    left = len(todo) - len(steps)
    if left:
        why = (f"шлюзы не отвечают — {FAILS_IN_A_ROW} сбоя подряд, остаток {left} разложит следующий прогон"
               if fails["tripped"] else f"бюджет исчерпан, осталось {left}")
        steps.append({"card": "—", "status": "стоп", "note": why, "backends": [], "lines": 0})
        print(f"  стоп: {why}", flush=True)
    made = sum(1 for s in steps if s["status"] in (CONFORM_DONE, CONFORM_PREVIEW))
    return {"steps": steps, "cards": len(todo), "made": made, "left": left, "gateways_down": fails["tripped"],
            "seconds": round(time.time() - started, 1), "rejected": rejected}


def report_conform(res: dict, apply: bool) -> str:
    L = [f"# Раскладка собственной части по шаблону — {utc_label()}", "",
         f"Карточек просмотрено: **{res['cards']}** · разложено: **{res['made']}** · {res['seconds']} с", ""]
    if not apply:
        L += ["(dry-run) Ничего не записано. Применить: `--apply`.", ""]
    L += ["Текст карточки не переписывался: модель называла номера строк, заголовки и порядок разделов расставил "
          "скрипт, а состав строк сверен с исходным.", ""]
    done = [s for s in res["steps"] if s["status"] in (CONFORM_DONE, CONFORM_PREVIEW)]
    if done:
        L += ["| Карточка | Строк |", "|---|---|"]
        L += [f"| `{s['card']}` | {s['lines']} |" for s in done[:60]]
        L.append("")
    bad = [s for s in res["steps"] if s["status"] in (CONFORM_DROPPED, CONFORM_SKIPPED, REFUSED, "сбой", "стоп")]
    if bad:
        L += ["## Не сделано", ""]
        L += [f"- `{s['card']}` — {s['note'] or s['status']}" for s in bad[:20]]
        L += ["", "«Отброшена» — ответ модели не прошёл сверку (номера, состав строк или шаблон): карточка не менялась и "
              "отложена до правки файла. Остаток называет `kb:conform`; закрыть его можно правкой самой карточки."]
    return "\n".join(L)


# ------------------------------------------------------------------ задача: противоречия

PROMPT_CLASH = """Ты ищешь ПРОТИВОРЕЧИЯ между карточками базы знаний об одном предмете.

Ниже несколько карточек, которые движок счёл говорящими об одном. Твоя работа — не
сравнивать формулировки, а найти места, где они утверждают **несовместимое**.

{group}

Противоречие — это когда обе карточки нельзя считать верными одновременно:

  разные числа об одном      «срок 5 дней» и «срок 3 дня» про один и тот же срок;
  разные условия             «признаётся при отгрузке» и «признаётся при оплате»;
  разное подчинение          «формирует УТС» и «формирует ГП-3» про один документ;
  есть/нет                   «интеграция автоматическая» и «обмен только вручную».

Противоречием НЕ является:

  разная подробность         одна говорит короче другой;
  разные стороны предмета    одна про порядок, другая про сроки;
  разные случаи              общее правило и его исключение, названное исключением;
  разные периоды             «было до 2025» и «стало с 2025», если это сказано.

Правила, они же критерии проверки:

1. Цитируй **дословно** обе стороны — по цитате человек найдёт место сам. Пересказ не
   годится: спор о том, чего никто не писал, дороже необнаруженного.
2. Не решай, кто прав. Твоё дело — показать столкновение; какое утверждение верно,
   решает человек по источникам.
3. Ничего не нашёл — так и скажи. Пустой ответ здесь обычен: карточки об одном предмете
   чаще дополняют друг друга, чем спорят.

Ответь строго одним JSON-объектом:

{{"clashes": [{{"cards": ["Имя-А", "Имя-Б"], "about": "<о чём спор, три слова>",
              "a": "<дословная цитата из А>", "b": "<дословная цитата из Б>"}}]}}"""


def neighbours_behind(cwd: str) -> list:
    """[[имя карточки, имя соседа]] — карточка ссылается на соседа, а сосед изменился позже.

    Знание в базе связано, а отметки были привязаны только к самой карточке: `relinked` и
    `extracted` держат дату её собственного тезиса, `ops:gaps` сравнивает карточку с её
    файлом-источником. Соседей не проверял никто. Поправили главную карточку — пять
    ссылающихся на неё продолжают говорить прежнее, и расхождение всплывает у человека,
    а не у движка.

    Считается арифметикой по датам из шапок: `distilled` карточки против `updated`
    соседа, на которого она ссылается. Ни одного обращения к модели — это очередь, а не
    разбор; разбирает её `agent:clashes`, который умеет цитировать обе стороны.
    """
    from aurora_common import (KB_ROOT, frontmatter, is_placeholder, leaf_name,
                               link_refs, walk_md)
    root = os.path.join(cwd, KB_ROOT)
    when, links, checked = {}, {}, {}
    for path in walk_md(root, skip_service=True, skip_archive=True):
        text = open(path, encoding="utf-8", errors="ignore").read()
        fm = frontmatter(text)
        stem = os.path.basename(path)[:-3]
        if is_placeholder(fm, text):
            continue          # у заготовки менять нечего: знания в ней нет
        checked[stem] = (fm.get("neighbours") or "").strip().strip('"')
        # Обе даты — про тезис: «когда сосед сказал о себе иначе». Дата правки
        # (`updated`) здесь не годится, её двигает любой прогон, и метрика зашумляется
        # до бессмысленности — на живой базе так получилось 187 пар из ниоткуда.
        when[stem] = ((fm.get("distilled") or "").strip().strip('"'),
                      (fm.get("distilled") or "").strip().strip('"'))
        links[stem] = {leaf_name(l.split("#")[0].strip()) for l in link_refs(text)}
    out = []
    for stem, refs in sorted(links.items()):
        mine = when.get(stem, ("", ""))[1]
        if not mine:
            continue          # тезиса нет — сравнивать нечего
        # Отметка «соседей смотрели»: до какой их даты дошли. Без неё пара, у которой
        # противоречия нет, возвращалась бы в очередь при каждом прогоне навсегда —
        # тот же изъян, что был у выделения и связывания. «Посмотрели и разошлись» —
        # это результат, и его надо записать.
        seen_upto = checked.get(stem, "")
        for other in sorted(refs):
            if other == stem or other not in when:
                continue
            theirs = when[other][0]
            if theirs and theirs > mine and theirs > seen_upto:
                out.append([stem, other])
    return out


def card_paths(cwd: str) -> dict:
    """{имя карточки: путь} по живой базе, без архива — один обход на весь прогон."""
    from aurora_common import KB_ROOT, walk_md
    return {os.path.basename(p)[:-3]: p
            for p in walk_md(os.path.join(cwd, KB_ROOT), skip_service=True, skip_archive=True)}


def neighbour_stamp(cwd: str, stem: str, paths: dict | None = None) -> str:
    """Дата тезиса соседа — до неё карточка считается сверенной."""
    from aurora_common import frontmatter
    path = (paths if paths is not None else card_paths(cwd)).get(stem)
    if not path:
        return ""
    fm = frontmatter(open(path, encoding="utf-8", errors="ignore").read())
    return (fm.get("distilled") or "").strip().strip('"')


def mark_neighbours(cwd: str, stem: str, upto: str, paths: dict | None = None) -> None:
    """Отметить, до какой даты тезисов соседей карточку уже сверяли.

    Отметка только растёт: старая дата поверх новой вернула бы в очередь соседей,
    которых уже разобрали.
    """
    from aurora_common import frontmatter, with_fields
    path = (paths if paths is not None else card_paths(cwd)).get(stem)
    if not path or not upto:
        return
    with CT.card_lock(path):
        text = open(path, encoding="utf-8", errors="ignore").read()
        if (frontmatter(text).get("neighbours") or "").strip().strip('"') >= upto:
            return
        put_header(path, with_fields(text, {"neighbours": upto}), "отметка соседей")


CLASH_SEEN = os.path.join("AuroraKnowledgeDB", "meta", "clash-seen.json")


def clash_print(cwd: str, group: list) -> str:
    """Отпечаток группы: имена и тела карточек. Изменился текст — группу пора смотреть снова."""
    import build_plan as BP
    from aurora_common import body_hash, card_body
    parts = []
    for name in group[:8]:
        path = BP.find_card(name, cwd)
        text = open(path, encoding="utf-8", errors="ignore").read() if path else ""
        parts.append(f"{name}:{body_hash(card_body(text))}")
    return hashlib.md5("\n".join(parts).encode("utf-8")).hexdigest()[:12]


def load_clash_seen(cwd: str) -> dict:
    try:
        with open(os.path.join(cwd, CLASH_SEEN), encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def save_clash_seen(cwd: str, seen: dict) -> None:
    path = os.path.join(cwd, CLASH_SEEN)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(seen, f, ensure_ascii=False, indent=1, sort_keys=True)
    replace_file(tmp, path)


def read_twin_groups(cwd: str, min_score: float) -> list:
    """Группы из отчёта `kb_twins`: [[имена карточек]]. Разбор один для двойников и споров.

    `--limit 0` обязателен: отчёт по умолчанию печатает сорок групп, а читаем мы именно
    печатное. Без него ход молча брал бы сорок из пятисот и выглядел бы завершённым.
    """
    r = need_ran(run_command(cwd, "kb_twins.py", ["--min", str(min_score), "--limit", "0"]),
                 "группы двойников не прочитаны")
    if not r["ok"]:
        return []
    groups, cur = [], []
    for line in r["out"].splitlines():
        if line.startswith("## "):
            if cur:
                groups.append(cur)
            cur = []
        elif line.startswith("- `"):
            cur.append(line.split("`")[1])
    if cur:
        groups.append(cur)
    return groups


def clash_groups(cwd: str, cfg: dict, limit: int = 0) -> list:
    """[[имена карточек]] — группы, говорящие об одном. Считает `kb_twins`, порог мягче.

    Противоречие живёт там, где карточки об одном предмете, но текст разошёлся. Порог
    двойников (0.6) для этого высок: полностью совпадающие карточки как раз не спорят.
    Берём 0.35 — «об одном предмете, сказано по-разному».
    """
    groups = [g for g in read_twin_groups(cwd, 0.35) if len(g) > 1]
    return groups[:limit] if limit else groups


def solve_clash(cfg: dict, cwd: str, group: list, call=None, deadline: float = 0.0) -> dict:
    """Найти противоречия внутри одной группы. → шаг отчёта. Ничего не правит."""
    call = call or AG.call_role
    step = {"group": group, "clashes": [], "status": "чисто", "why": "", "backends": []}
    from aurora_common import card_body
    import build_plan as BP
    rows, shown = [], {}
    for name in group[:8]:
        path = BP.find_card(name, cwd)
        if not path:
            continue
        text = open(path, encoding="utf-8", errors="ignore").read()
        body = card_body(text).split("## Источник", 1)[0]
        shown[name] = " ".join(body.split())[:1400]       # ровно то, что увидит модель
        rows.append(f"### {name}\n\n" + shown[name])
    if len(rows) < 2:
        step.update(status="пропущена", why="карточек группы уже нет")
        return step

    r = call(cfg, "qa", [{"role": "user", "content": PROMPT_CLASH.format(
        group="\n\n".join(rows))}],
        deadline=deadline or (time.time() + AG.call_budget(cfg, "qa")))
    step["backends"].append(r.get("backend"))
    if not r["ok"]:
        fail_step(step, model_fail_note(r), r, key="why")
        return step
    parsed = parse_json(r["text"])
    found = parsed.get("clashes") if isinstance(parsed, dict) else None
    if not isinstance(found, list):
        fail_step(step, "модель ответила не JSON", r, key="why")
        return step
    known = set(group)
    for c in found:
        if not isinstance(c, dict) or not isinstance(c.get("cards") or [], list):
            continue                      # «clashes»: ["oops"] — не находка, а мусор
        pair = [str(x).strip() for x in (c.get("cards") or [])][:2]
        a, b = str(c.get("a") or "").strip(), str(c.get("b") or "").strip()
        # Цитата обязана быть дословной: спор о том, чего никто не писал, дороже
        # необнаруженного. Не нашли цитату в карточке — находку не берём.
        if len(pair) != 2 or not all(p in known for p in pair) or len(a) < 15 or len(b) < 15:
            continue
        said = " ".join(shown.get(p, "") for p in pair)
        if " ".join(a.split()) not in said or " ".join(b.split()) not in said:
            continue
        step["clashes"].append({"cards": pair, "about": str(c.get("about") or "")[:80],
                                "a": a[:300], "b": b[:300]})
    if step["clashes"]:
        step["status"] = "спор"
    return step


def run_clashes(cfg: dict, cwd: str, limit: int = 0, call=None) -> dict:
    """Пройти по группам карточек об одном и найти противоречия. → сводка."""
    started = time.time()
    budget = started + cfg["budget_min"] * 60
    # Пары «карточка и её изменившийся сосед» идут ПЕРВЫМИ: это адресный вопрос, где
    # расхождение уже вероятно, а групп по совпадению текста в базе тысячи, и до соседей
    # прогон доходил бы через раз. Дубликаты между двумя источниками пар отсеиваем.
    behind = neighbours_behind(cwd)
    behind_keys = {tuple(sorted(b)) for b in behind}
    text_groups = [g for g in clash_groups(cwd, cfg) if tuple(sorted(g)) not in behind_keys]
    # Группу, в которой модель уже не нашла противоречий, повторно не разбираем, пока не
    # изменился текст её карточек: «посмотрели и разошлись» — результат, и его записывают.
    seen = load_clash_seen(cwd)
    prints = {tuple(g): clash_print(cwd, g) for g in text_groups}
    fresh = [g for g in text_groups if seen.get("|".join(sorted(g))) != prints[tuple(g)]]
    groups = behind + fresh
    if limit:
        groups = groups[:limit]
    print(f"Пар «сосед изменился»: {len(behind)} · групп по тексту: {len(fresh)} "
          f"(уже разобрано: {len(text_groups) - len(fresh)}) · {AG.budget_text(cfg)}",
          flush=True)
    # Отметка «соседей смотрели» ставится карточке один раз, когда разобраны ВСЕ её пары, и
    # по самой новой дате соседей: пара за парой она бы опускалась на более старую дату.
    left, stamps, failed = {}, {}, set()
    for g in behind:
        left[g[0]] = left.get(g[0], 0) + 1
    paths = card_paths(cwd)
    steps = []
    for i, g in enumerate(groups, 1):
        if time.time() > budget:
            steps.append({"group": [], "clashes": [], "status": "стоп",
                          "why": f"бюджет исчерпан, осталось {len(groups) - i + 1}",
                          "backends": []})
            break
        s = safe_unit(solve_clash, ", ".join(str(x) for x in g)[:200],
                      {"group": g, "clashes": []}, cfg, cwd, g, call, deadline=budget)
        steps.append(s)
        done = s["status"] not in ("сбой", "стоп")
        if len(g) == 2 and g in behind:
            if done:
                stamps.setdefault(g[0], []).append(neighbour_stamp(cwd, g[1], paths))
                left[g[0]] -= 1
                if left[g[0]] == 0 and g[0] not in failed:
                    mark_neighbours(cwd, g[0], max(stamps[g[0]]), paths)
            else:
                failed.add(g[0])
        elif done and s["status"] == "чисто":
            seen["|".join(sorted(g))] = prints[tuple(g)]
        print(f"  [{i}/{len(groups)}] {', '.join(g[:3])} → "
              + (f"споров {len(s['clashes'])}" if s["clashes"] else s["status"]), flush=True)
    live = {"|".join(sorted(g)) for g in text_groups}
    seen = {k: v for k, v in seen.items() if k in live}
    if seen or os.path.isfile(os.path.join(cwd, CLASH_SEEN)):
        save_clash_seen(cwd, seen)
    found = sum(len(s["clashes"]) for s in steps)
    return {"steps": steps, "groups": len(groups), "found": found,
            "seconds": round(time.time() - started, 1)}


def report_clashes(res: dict) -> str:
    L = [f"# Противоречия в базе — {utc_label()}", "",
         f"Групп об одном предмете: **{res['groups']}** · найдено споров: "
         f"**{res['found']}** · {res['seconds']} с", "",
         "Противоречие — это когда обе карточки нельзя считать верными одновременно. "
         "Кто прав, решает человек по источникам: движок показывает столкновение и "
         "цитирует обе стороны дословно, чтобы спор был проверяем, а не пересказан.", ""]
    for s in res["steps"]:
        for c in s["clashes"]:
            L += [f"## {c['about'] or 'расхождение'}", "",
                  f"- [[{c['cards'][0]}]]: «{c['a']}»",
                  f"- [[{c['cards'][1]}]]: «{c['b']}»", ""]
    if not res["found"]:
        L.append("Противоречий не найдено. Это обычный исход: карточки об одном предмете "
                 "чаще дополняют друг друга, чем спорят.")
    bad = [s for s in res["steps"] if s["status"] in ("сбой", "стоп")]
    if bad:
        L += ["", "## Не проверено", ""] + [f"- {s['why']}" for s in bad[:10]]
    return "\n".join(L)


# ------------------------------------------------------------------ задача: двойники

PROMPT_TASKS = """Ты решаешь судьбу карточки, сделанной из задачи Jira.

Задача — это работа, а не предмет. «Разработать таблицу X», «Протестировать форму Y»,
«Форкнуть репозиторий Z» — сущность здесь X, Y и Z, а не работа над ними. Знание о
предмете должно лежать в карточке предмета и накапливаться там: сведения о задаче —
её код, ссылка, что именно по предмету делается — часть этого знания, а не отдельная
карточка.

КАРТОЧКА:

{card}

{candidates}

Ответь строго одним JSON-объектом.

Предмет уже есть в базе (карточка из списка выше) — знание задачи дописывается в неё:

{{"into": "<имя существующей карточки предмета>", "why": "<одна фраза>"}}

Предмета в базе нет, но эта карточка и есть про него — её надо назвать по предмету:

{{"subject": "<имя предмета: «Таблица X», а не «Разработка таблицы X»>",
  "why": "<одна фраза>"}}

Карточка говорит не о работе, а о самом предмете, и названа правильно — оставить как есть:

{{"keep": true, "why": "<одна фраза: что в ней за знание>"}}

Правила, они же критерии проверки:

1. `into` только на карточку ИЗ СПИСКА выше, дословно её именем. Имя не из списка —
   ответ отбрасывается целиком.
2. Предмет — то, о чём знание, а не то, что с ним делают. Отглагольное существительное
   в начале имени («Разработка», «Тестирование», «Проработка», «Форк») — верный признак,
   что названа работа.
3. Сомневаешься, один ли это предмет с карточкой из списка, — не сливай: отвечай
   `subject` или `keep`. Слитое по ошибке разъединять придётся руками.
"""


def dead_fail(step: dict) -> bool:
    """Сбой, который говорит о лежащем шлюзе, а не о медленном ответе.

    Предохранитель «три сбоя подряд — это шлюз, а не карточки» срабатывал и на «не уложился
    в срок»: на прогоне PRJ-A 22.09.2026 связывание само загрузило обе локальные машины,
    ответы пошли медленно — и предохранитель остановил шаг, оставив 428 карточек. Медленный
    ответ — это живой шлюз; такой сбой идёт в отчёт карточкой, а не в счёт отказов.
    """
    return step.get("status") == "сбой" and not step.get("slow")


def model_fail_note(r: dict) -> str:
    """Почему не вышел вызов модели — что ответил каждый бэкенд и чем кончилось.

    Раньше в отчёт шла последняя пара строк журнала вызова, а там почти всегда общее
    «дедлайн исчерпан: ни один бэкенд не ответил осмысленно». На прогоне PRJ-A
    22.09.2026 99 карточек упали с этой строкой, и по журналам нельзя было понять, что
    сказал каждый шлюз. Берём строки про бэкенды (они начинаются с «№») и итог.
    """
    log = [str(l) for l in (r.get("log") or []) if str(l).strip()]
    per = []
    for line in log:
        if line.startswith("№") and line not in per:
            per.append(line)
    tail = log[-1] if log else "причина не названа"
    parts = per[-3:] + ([tail] if tail not in per else [])
    return "; ".join(parts)[:500]


def fails_line(cwd: str) -> list:
    """Строка итога: сколько сбоев записано и где лежат подробности. Сбоев нет — пусто."""
    if not AG.FAILS["n"]:
        return []
    path = AG.FAILS["path"]
    try:
        path = os.path.relpath(path, cwd).replace("\\", "/")
    except ValueError:
        pass
    return [f"  Подробности сбоев ({AG.FAILS['n']}): {path} — ход вызова по шлюзам, размер "
            f"запроса, срок, ответ модели"]


def rel_or_abs(path: str) -> str:
    """Путь от текущей папки, а если нельзя — как есть. На Windows `relpath` падает,
    когда путь и текущая папка на разных дисках: журнал сбоев не должен ронять шаг."""
    try:
        return os.path.relpath(path).replace("\\", "/")
    except ValueError:
        return str(path)


REFUSED = "отклонена шаблоном"       # статус шага: шаблон типа не принял запись карточки
REFUSALS = (CT.TemplateViolation, CT.UnknownCardType)    # нарушение шаблона и тип вне реестра или выключенный


def refuse_step(step: dict, why: str, path: str, status: str = REFUSED) -> dict:
    """Запись карточки отвергнута шаблоном типа: шаг получает причину, журнал сбоев — запись о ней.

    Это не сбой шлюза и не потеря: «сбой» считается предохранителем «три подряд — шлюз лежит» и останавливает
    прогон, а карточка с нарушением шаблона — своя, и остальные идут дальше.
    """
    step.update(status=status, note=str(why)[:300])
    AG.record_failure(rel_or_abs(path), str(why), None, "запись по шаблону")
    return step


def put_header(path: str, new_text: str, what: str) -> bool:
    """Отметка в шапке (`extracted`, `relinked`, …) через вход записи. → записана ли. Отказ — строкой в stderr: отметка
    не поставлена, карточка вернётся в очередь, а прогон идёт дальше."""
    _done, why = CT.try_write_card(path, new_text, op="header")
    if why:
        print(f"  ! {what} не записана: {why}", file=sys.stderr)
    return not why


def fail_step(step: dict, why: str, r: dict | None = None, subject: str = "",
              key: str = "note", stage: str = "", **extra) -> dict:
    """Шаг не удался: причина — в шаг (её печатает строка хода), подробности — в журнал.

    В журнал сбоев прогона (`failures.jsonl` в папке прогона) идёт то, чего строка
    консоли вместить не может: весь ход вызова по бэкендам, размер запроса, срок, сколько
    было попыток, а если ответ пришёл, но не разобран, — сам ответ и хвост рассуждений.
    `stage` — где сломалось: вызов модели или разбор ответа.
    """
    step.update({"status": "сбой", key: why})
    if r is not None:
        step["slow"] = bool(r.get("timed_out"))
    name = subject or step.get("card") or step.get("source") or step.get("alias") or ""
    if isinstance(name, (list, tuple)):
        name = ", ".join(map(str, name))
    name = str(name)
    if os.path.isabs(name):
        name = rel_or_abs(name)
    AG.record_failure(name, why, r, stage or ("ответ модели" if r and r.get("ok") else
                                              "вызов модели" if r is not None else "запись"),
                      **extra)
    return step


def crash_step(subject: str, e: BaseException, **base) -> dict:
    """Единица работы упала исключением → шаг «сбой» с причиной; трассировка — в журнал сбоев.

    Одна нечитаемая карточка или ответ модели не той формы не должны ронять прогон (в том
    числе ночной `--until-done`) и уносить отчёт, оракул и коммит: исключение, всплывшее из
    пула, прерывало `pool.map`, а выход из `with` дорабатывал всю очередь. Широкий перехват
    прячет настоящий дефект кода только от консоли: он виден в `failures.jsonl` и в итоге
    прогона, а одинаковые сбои подряд останавливают прогон, как и прежде.
    """
    import traceback
    why = f"{type(e).__name__}: {e}"[:300]
    AG.record_failure(subject, why, stage="исключение", traceback=traceback.format_exc()[-4000:])
    step = {"backends": [], **base}
    step.update(status="сбой", note=why[:160])
    return step


def safe_unit(fn, subject: str, base: dict, *args, **kw) -> dict:
    """Вызов единицы последовательного цикла (`solve_twins`, `solve_golden`, …) с границей
    исключений: упавшая единица — шаг «сбой» с причиной в `why` и трассировкой в журнале сбоев,
    остальные идут дальше. Тот же закон, что у пулов (`guard_each`)."""
    try:
        return fn(*args, **kw)
    except BrokenPipeError:
        raise                       # труба панели закрыта: прогон брошен — это конец, а не сбой единицы
    except Exception as e:                                  # noqa: BLE001 — граница единицы работы
        step = crash_step(subject, e, **base)
        step["why"] = step["note"]
        return step


def guard_each(fn, describe):
    """Обернуть единицу работы пула: исключение → `crash_step` вместо падения прогона.
    `describe(item)` → (что назвать в журнале сбоев, поля шага по умолчанию)."""
    def run(item):
        try:
            return fn(item)
        except BrokenPipeError:
            raise                   # труба панели закрыта: прогон брошен — это конец, а не сбой единицы
        except Exception as e:                              # noqa: BLE001 — граница единицы работы
            subject, base = describe(item)
            return crash_step(subject, e, **base)
    return run


def fail_why(res: dict) -> str:
    """Почему команда не прошла — словами команды, а не «команда не прошла».

    Отчёт, который прячет причину, стоит человеку целого захода вслепую: на живом
    прогоне «переименование: команда не прошла» скрывало готовый ответ движка — имя уже
    занято, и это слияние, а не переименование.
    """
    if res.get("refused"):
        return str(res["refused"])[:200]
    if res.get("rc") is None and res.get("why"):
        return str(res["why"])[:200]          # команда не отработала: таймаут, нет интерпретатора
    lines = [l.strip() for l in str(res.get("out") or "").splitlines() if l.strip()]
    # Команда называет причину своей строкой «kb_fix: …» — берём её, а не хвост отчёта:
    # хвост это середина таблицы, по которой искать нечего.
    said = [l for l in lines if ":" in l.split(" ")[0]]
    return (said[-1] if said else (lines[-1] if lines else "причина не названа"))[:200]


def jira_task_cards(cwd: str) -> list:
    """Карточки-знания, сделанные из задач Jira. Считаем тем же правилом, что линтер.

    Своё правило здесь разошлось бы с линтером: он назвал бы артефактом то, что ход
    уже разобрал, — и ошибка осталась бы висеть навсегда.
    """
    sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
    from aurora_common import KB_ROOT, card_sources, config_value, frontmatter, walk_md
    from kb_lint import artifact_kind
    root = os.path.join(cwd, KB_ROOT)
    key = (config_value("project_key") or "").strip()
    jira_re = re.compile(rf"(?i)^{re.escape(key)}-\d+") if key else None
    out = []
    from aurora_common import service_dirs
    tasks = tuple(d + "/" for d in service_dirs("tasktracker", cwd))
    for path in walk_md(root, skip_service=True, skip_archive=True):
        text = open(path, encoding="utf-8", errors="ignore").read()
        fm = frontmatter(text)
        if (fm.get("kind") or "").strip().strip('"') != "knowledge":
            continue
        stem = os.path.basename(path)[:-3]
        section = os.path.relpath(os.path.dirname(path), root).split(os.sep)[0]
        kind = artifact_kind(stem, (fm.get("title") or stem).strip().strip('"'),
                             (card_sources(text) or [""])[0], section, jira_re, tasks)
        if kind == "задача Jira":
            out.append(path)
    return sorted(out)


def near_named(cwd: str, cfg: dict, subject: str, skip: str) -> list:
    """Карточки, которые могут оказаться тем же предметом. → [(имя, раздел, о чём)].

    Сперва здесь стояло совпадение подстроки: «Таблица X» пересекается с «X». Оно и
    находит мало, и врёт — «Реестр НДС» пересекается с «НДС», а это разные вещи. Ищем
    той же гибридной выборкой, что отвечает в «Спросить»: слова ловят имя собственное,
    вектора — смысл, а решает всё равно модель, глядя на найденное.
    """
    rows = hybrid_rank(cwd, subject, 12, skip=skip)
    if rows:
        return rows
    # Индекса нет — остаётся прежнее пересечение имён: хуже, но лучше, чем ничего.
    from aurora_common import KB_ROOT, fold_hard, walk_md
    root = os.path.join(cwd, KB_ROOT)
    want = fold_hard(subject)
    out = []
    for p in walk_md(root, skip_service=True, skip_archive=True):
        name = os.path.basename(p)[:-3]
        if name == skip:
            continue
        f = fold_hard(name)
        if len(f) >= 4 and (f in want or want in f):
            out.append((name, os.path.relpath(os.path.dirname(p), root), ""))
    return out[:12]


def task_body_stamp(text: str) -> str:
    """Отпечаток тела карточки: правка текста снимает отметку «оставлена» сама."""
    import hashlib
    from aurora_common import card_body
    return hashlib.sha1(" ".join(card_body(text).split()).encode("utf-8")).hexdigest()[:12]


def mark_task_kept(path: str) -> None:
    """Запомнить, что карточку из задачи осмотрели и оставили: по этому тексту не спрашиваем."""
    from aurora_common import with_fields
    with CT.card_lock(path):
        text = open(path, encoding="utf-8", errors="ignore").read()
        put_header(path, with_fields(text, {"tasks_kept": task_body_stamp(text)}), "отметка «оставлена»")


def task_kept(path: str) -> bool:
    from aurora_common import frontmatter
    text = open(path, encoding="utf-8", errors="ignore").read()
    return (frontmatter(text).get("tasks_kept") or "").strip().strip('"') == task_body_stamp(text)


def solve_task_card(cfg: dict, cwd: str, path: str, apply: bool, call=None,
                    deadline: float = 0.0) -> dict:
    """Перенести знание задачи в карточку предмета. → шаг отчёта."""
    call = call or AG.call_role
    from aurora_common import card_body, frontmatter
    stem = os.path.basename(path)[:-3]
    step = {"card": stem, "status": "оставлена", "into": "", "why": "", "backends": []}
    text = open(path, encoding="utf-8", errors="ignore").read()
    body = " ".join(card_body(text).split())[:1200]
    title = (frontmatter(text).get("title") or stem).strip().strip('"')
    rows = [r for r in candidates_for(cwd, cfg, f"{title}. {body[:400]}")
            if r[0] != stem]
    r = call(cfg, "critic", [{"role": "user", "content": PROMPT_TASKS.format(
        card=f"### {title}\n\n{body}", candidates=candidates_block(rows))}],
        deadline=deadline or (time.time() + AG.call_budget(cfg, "critic")))
    step["backends"].append(r.get("backend"))
    if not r["ok"]:
        fail_step(step, model_fail_note(r), r, key="why")
        return step
    verdict = parse_json(r["text"])
    if not isinstance(verdict, dict) or not (verdict.get("into") or verdict.get("subject")
                                             or verdict.get("keep") is True):
        # Ни переноса, ни имени, ни явного «оставить»: это не вердикт. Молчаливое «оставлена»
        # без отметки отправляло карточку к модели на каждом прогоне.
        fail_step(step, "ответ модели не разобран: нет решения", r, key="why")
        return step
    step["why"] = str(verdict.get("why") or "")[:200]

    into = str(verdict.get("into") or "").strip()
    subject = str(verdict.get("subject") or "").strip()
    if not into and not subject:
        if apply:
            mark_task_kept(path)
        return step
    if into:
        if into not in {n for n, _s, _b in rows}:
            fail_step(step, f"названа карточка не из списка: «{into}»", r, key="why")
            return step
        step["into"] = into
        step["status"] = "перенесено" if apply else "перенёс бы"
        if apply:
            res = run_command(cwd, "kb_fix.py", ["--dupes", "--merge", into, stem,
                                                 "--apply", "--allow-dirty"])
            if not res["ok"]:
                fail_step(step, "перенос: " + fail_why(res), key="why")
        return step
    if subject:
        # Имя предмета сначала спрашиваем у базы. Модель видит только список близких
        # карточек, и предмет, до которого список не дотянулся, она объявляет новым: на
        # живом прогоне так рядом с карточкой «ПериодыСтавки» появилась «Таблица ПериодыСтавки» —
        # раскол одной сущности надвое, ровно то, против чего всё устройство. Карточка
        # под этим именем есть — значит это перенос, а не переименование, и решает это
        # движок, а не модель.
        import build_plan as BP
        hit = BP.find_card(subject, cwd)
        if not hit:
            # Имя предмета не нашлось дословно — но модель могла назвать его иначе, чем
            # база: «Таблица ПериодыСтавки» против карточки «ПериодыСтавки». Пересечение имён — не
            # доказательство («Реестр НДС» пересекается с «НДС», а это разные вещи»),
            # поэтому не решаем сами, а переспрашиваем, показав именно эти карточки.
            near = near_named(cwd, cfg, subject, stem)
            if near:
                r2 = call(cfg, "critic", [{"role": "user", "content": PROMPT_TASKS.format(
                    card=f"### {title}\n\n{body}", candidates=candidates_block(near))}],
                    deadline=deadline or (time.time() + AG.call_budget(cfg, "critic")))
                step["backends"].append(r2.get("backend"))
                if r2["ok"]:
                    v2 = parse_json(r2["text"]) or {}
                    again = str(v2.get("into") or "").strip()
                    if again in {n for n, _s, _b in near}:
                        hit = BP.find_card(again, cwd)
                        step["why"] = (str(v2.get("why") or step["why"]))[:200]
        if hit and os.path.abspath(hit) != os.path.abspath(path):
            into = os.path.basename(hit)[:-3]
            step["into"] = into
            step["status"] = "перенесено" if apply else "перенёс бы"
            step["why"] = (step["why"] + " · карточка предмета уже есть — перенос").strip()
            if apply:
                res = run_command(cwd, "kb_fix.py", ["--dupes", "--merge", into, stem,
                                                     "--apply", "--allow-dirty"])
                if not res["ok"]:
                    fail_step(step, "перенос: " + fail_why(res), key="why")
            return step
        step["into"] = subject
        step["status"] = "переименована" if apply else "переименовал бы"
        if apply:
            res = run_command(cwd, "kb_fix.py", ["--rename", stem, subject,
                                                 "--apply", "--allow-dirty"])
            if not res["ok"]:
                fail_step(step, "переименование: " + fail_why(res), key="why")
        return step
    return step


def run_tasks(cfg: dict, cwd: str, apply: bool, limit: int = 0, call=None) -> dict:
    """Пройти по карточкам, сделанным из задач Jira, и вернуть знание предмету."""
    started = time.time()
    budget = started + cfg["budget_min"] * 60
    todo = [p for p in jira_task_cards(cwd) if not task_kept(p)]   # оставленные не переспрашиваем
    if limit:
        todo = todo[:limit]
    print(f"Карточек из задач: {len(todo)} · {AG.budget_text(cfg)}", flush=True)
    steps, left = [], 0
    for i, path in enumerate(todo, 1):
        if time.time() > budget:
            left = len(todo) - i + 1
            steps.append({"card": "—", "status": "стоп", "into": "",
                          "why": f"бюджет исчерпан, осталось {left}", "backends": []})
            print(f"  стоп: бюджет исчерпан, осталось {left}", flush=True)
            break
        if not os.path.exists(path):
            continue          # предыдущий шаг увёл её в архив слиянием
        st = safe_unit(solve_task_card, rel_or_abs(path),
                       {"card": os.path.basename(path)[:-3], "into": ""},
                       cfg, cwd, path, apply, call, deadline=budget)
        steps.append(st)
        print(f"  [{i}/{len(todo)}] {st['card']} → {st['status']}"
              + (f" в «{st['into']}»" if st["into"] else "")
              + (f" · {st['why']}" if st["why"] else ""), flush=True)
    moved = sum(1 for st in steps if st["status"] in ("перенесено", "перенёс бы"))
    # Переименование — такая же правка базы, как перенос. Считать только переносы значит
    # записать имена и не закоммитить их: следующий прогон упрётся в грязное дерево.
    renamed = sum(1 for st in steps if st["status"] in ("переименована", "переименовал бы"))
    return {"steps": steps, "cards": len(todo), "moved": moved, "renamed": renamed,
            "left": left, "seconds": round(time.time() - started, 1)}


def report_tasks(res: dict, apply: bool) -> str:
    L = [f"# Задачи Jira, осевшие карточками — {utc_label()}", "",
         f"Карточек просмотрено: **{res['cards']}** · знание возвращено предмету: "
         f"**{res['moved']}** · переименовано по предмету: **{res['renamed']}** · "
         f"{res['seconds']} с", ""]
    if not apply:
        L += ["(dry-run) Ничего не записано. Применить: `--apply`.", ""]
    L += ["Задача — это работа, а не предмет. Её код и ссылка остаются в карточке "
          "предмета: по ним считается доверие и строится таблица связей.", ""]
    rows = [st for st in res["steps"] if st["into"]]
    if rows:
        L += ["| Карточка | Куда | Почему |", "|---|---|---|"]
        L += [f"| `{st['card']}` | `{st['into']}` | {st['why']} |" for st in rows[:40]]
        L.append("")
    bad = [st for st in res["steps"] if st["status"] in ("сбой", "стоп", "оставлена")]
    if bad:
        L += ["## Не перенесено", ""]
        L += [f"- `{st['card']}` — {st['why'] or st['status']}" for st in bad[:20]]
    return "\n".join(L)


PROMPT_TWINS = """Ты решаешь судьбу карточек, которые говорят об одном и том же.

Движок нашёл группу карточек с сильно совпадающим текстом. Твоя работа — сказать, **одна
это сущность или разные**, и если одна, то какую карточку оставить.

{group}

Правила, они же критерии проверки:

1. Одна сущность — один объект, о котором знание. Разные названия одного объекта, разные
   формулировки одного процесса, выписка и её источник — это ОДНА сущность.
2. Разные сущности — объект и действие над ним («Профиль абонента» и «Смена профиля»),
   общее правило и частный случай с собственными условиями, две системы с похожими
   описаниями. Совпадение текста тут — следствие общего шаблона, а не общего смысла.
3. Оставлять надо ту, чьё **имя точнее называет сущность**, а не самую длинную. Длина
   часто значит, что в карточку попал лишний текст источника.
4. Сомневаешься — НЕ сливай. Разъехавшееся знание человек сведёт, а слитое по ошибке
   разъединять придётся вручную, восстанавливая, что откуда.

Ответь строго одним JSON-объектом:

{{"merge": true, "keep": "<имя карточки, которую оставить>", "why": "<одна фраза>"}}

либо, если сущности разные:

{{"merge": false, "why": "<чем они отличаются, одна фраза>"}}"""


PROMPT_TWINS_BATCH = """Ниже — несколько независимых групп карточек с похожим текстом.
Для каждой реши: одна это сущность или разные, и если одна — какую оставить.

{groups}

Правила те же, что для одной группы:
1. Разные названия одного объекта — одна сущность.
2. Объект и действие над ним, общее правило и частный случай — разные.
3. Оставлять ту, чьё имя точнее называет сущность, а не самую длинную.
4. Сомневаешься — не сливай.

Ответь строго JSON:
{{"groups": [{{"id": 1, "same": true, "keep": "<имя из группы>", "why": "<одна фраза>"}}]}}"""


PROMPT_TRANSLIT = """Карточка названа латиницей, а её содержание — на русском. Это
транслит: русское имя записали латинскими буквами при выгрузке из источника.

Верни имя ПО-РУССКИ — то, как это понятие называют в тексте.

Имя карточки: {stem}
Заголовок:    {title}
Начало текста:
{body}

Правила:
- код артефакта, номер и латинскую аббревиатуру оставь как есть: «SPR-001-Statusy-tarifa»
  → «SPR-001 Статусы тарифа», а не «СПР-001 Статусы тарифа»;
- если имя НЕ транслит, а английские слова или идентификатор («SystemId», «Epic 3»,
  «DevOps»), переводить нечего — верни пустую строку;
- ничего не придумывай: имя обязано быть тем же понятием, а не пересказом.

Ответ — строго JSON: {{"cyrillic": "<имя по-русски или пустая строка>"}}"""


PROMPT_TRANSLIT_BATCH = """Ниже — карточки, названные латиницей, а их содержание на русском.
Для каждой верни русское имя или пометь, что переводить нечего.

{items}

Правила те же, что для одной карточки:
- код артефакта и латинскую аббревиатуру оставь как есть;
- «Card-09» — это транслит русского «Карточка 9», а не английское слово: переводи;
- not_translit = true только когда и заголовок, и тело — английский текст,
  код или технический идентификатор;
- имя — то же понятие, а не пересказ.

Ответ — строго JSON:
{{"items": [{{"id": 1, "cyrillic": "<имя или пусто>", "not_translit": false}}]}}"""


def solve_translit(cfg: dict, path: str, call=None, deadline: float = 0.0) -> dict:
    """Спросить у модели русское имя для транслитерованной карточки. → шаг отчёта."""
    from aurora_common import card_body, frontmatter
    call = call or AG.call_role
    stem = os.path.basename(path)[:-3]
    step = {"stem": stem, "cyrillic": "", "status": "пропущена", "why": "", "backends": []}
    text = open(path, encoding="utf-8", errors="ignore").read()
    fm = frontmatter(text)
    title = (fm.get("title") or stem).strip().strip('"')
    body = " ".join(card_body(text).split())[:600]
    r = call(cfg, "fast", [{"role": "user", "content": PROMPT_TRANSLIT.format(
        stem=stem, title=title, body=body)}],
        deadline=deadline or (time.time() + AG.call_budget(cfg, "fast")))
    step["backends"].append((r.get("backend"), r.get("model")))
    if not r["ok"]:
        fail_step(step, model_fail_note(r), r, key="why")
        return step
    data = parse_json(r["text"])
    if not isinstance(data, dict) or "cyrillic" not in data:
        # Без ключа это не «не транслит», а непонятный ответ: пустое имя навсегда вносило
        # карточку в словарь как не подлежащую переводу.
        fail_step(step, "ответ модели не разобран: нет поля cyrillic", r, key="why")
        return step
    said = str(data.get("cyrillic") or "").strip()
    if not said:
        step.update(status="не транслит", why="английские слова или идентификатор")
        return step
    if not re.search(r"[а-яА-ЯёЁ]", said):
        fail_step(step, f"в ответе нет кириллицы: «{said[:60]}»", r, key="why")
        return step
    step.update(status="переведено", cyrillic=said)
    return step


BATCH_TRANSLIT = 20


def solve_translit_batch(cfg: dict, paths: list, call=None, deadline: float = 0.0):
    """Перевести до 20 имён одним вызовом. → список шагов или None (тогда по одному).

    Ошибка батча не приговор: не разобрался ответ, пропал id, модель перепутала
    нумерацию — эти имена уходят в одиночный путь, и качество остаётся прежним.
    """
    from aurora_common import card_body, frontmatter
    call = call or AG.call_role
    items, steps = [], []
    for i, path in enumerate(paths, 1):
        stem = os.path.basename(path)[:-3]
        text = open(path, encoding="utf-8", errors="ignore").read()
        fm = frontmatter(text)
        items.append({"id": i, "stem": stem,
                      "title": (fm.get("title") or stem).strip().strip('"'),
                      "body": " ".join(card_body(text).split())[:500]})
        steps.append({"stem": stem, "cyrillic": "", "status": "пропущена",
                      "why": "", "backends": []})
    r = call(cfg, "fast", [{"role": "user", "content": PROMPT_TRANSLIT_BATCH.format(
        items=json.dumps(items, ensure_ascii=False))}],
        deadline=deadline or (time.time() + AG.call_budget(cfg, "fast")),
        output_model="TranslitBatch")
    if not r.get("ok"):
        return None
    data, _why = checked_json(r.get("text") or "", "TranslitBatch")
    if not data:
        return None
    got = {int(x["id"]): x for x in data.get("items") or []
           if isinstance(x, dict) and isinstance(x.get("id"), int)}
    for i, step in enumerate(steps, 1):
        x = got.get(i)
        step["backends"].append((r.get("backend"), r.get("model")))
        if not x:
            step.update(status="сбой", why="имени нет в ответе батча")
            continue
        said = str(x.get("cyrillic") or "").strip()
        if x.get("not_translit"):
            step.update(status="не транслит", why="английские слова или идентификатор")
        elif not said:
            step.update(status="сбой", why="в ответе батча нет имени")
        elif not re.search(r"[а-яА-ЯёЁ]", said):
            step.update(status="сбой", why=f"в ответе нет кириллицы: «{said[:60]}»")
        else:
            step.update(status="переведено", cyrillic=said)
    return steps


def run_translit(cfg: dict, cwd: str, apply: bool, limit: int = 0, call=None) -> dict:
    """Заполнить словарь имён для карточек, названных транслитом. → сводка.

    Словарь заполнялся человеком, и потому не заполнялся: на живой базе в нём было ноль
    строк при девяти транслитерованных карточках. Перевод — работа со смыслом, её делает
    модель; переименование по заполненному словарю остаётся за `kb:translit --rename`.

    Пара пишется в словарь, а не сразу в имя файла: по ней ищут сущность и те места,
    которые ничего не переименовывают, — ссылка кириллицей обязана находить карточку,
    названную латиницей, ещё до всякого переименования.
    """
    import kb_translit as KT
    started = time.time()
    budget = started + cfg["budget_min"] * 60
    root = os.path.join(cwd, "AuroraKnowledgeDB")
    dict_path = os.path.join(root, "meta", "translit.md")
    rows = KT.read_dict(dict_path)
    todo = [path for path, stem in KT.latin_cards(root) if not rows.get(stem)]
    total = min(len(todo), limit or cfg["max_steps"])
    say(f"Карточек с латинским именем без перевода: {len(todo)} · в этот прогон: {total}")
    steps = []

    def accept(st: dict, n: int) -> None:
        steps.append(st)
        say(f"  {progress(n, total, started)} · {st['stem']} → "
            + (st["cyrillic"] or st["status"]) + where(st))
        if st["status"] == "переведено" and not KT.is_identifier(st["stem"]):
            rows[st["stem"]] = st["cyrillic"]
        elif st["status"] == "не транслит":
            # Вердикт запоминается: без него те же имена уходили модели на каждом ремонте.
            rows[st["stem"]] = KT.NOT_TRANSLIT

    # Батч включён по умолчанию: живой замер на 20 карточках дал 20/20 переводов
    # одним вызовом против 14/20 шестнадцатью. Ошибка батча уходит в одиночный путь,
    # а `AURORA_AGENT_BATCH_TRANSLIT=0` возвращает прежний путь.
    batch = os.environ.get("AURORA_AGENT_BATCH_TRANSLIT", "1") != "0"
    if batch and total > 1:
        for start in range(0, total, BATCH_TRANSLIT):
            if time.time() > budget:
                steps.append({"stem": "", "cyrillic": "", "status": "стоп",
                              "why": f"бюджет {cfg['budget_min']} мин исчерпан",
                              "backends": []})
                break
            chunk = todo[start:start + BATCH_TRANSLIT]
            try:
                got = solve_translit_batch(cfg, chunk, call, deadline=budget)
            except Exception as e:                              # noqa: BLE001
                say(f"  батч имён не вышел ({type(e).__name__}) — по одному")
                got = None
            if got is None:
                got = [safe_unit(solve_translit, rel_or_abs(path),
                                 {"stem": os.path.basename(path)[:-3], "cyrillic": ""},
                                 cfg, path, call, deadline=budget) for path in chunk]
            else:
                # Ответ батча бывает частичным: имя потерялось или пришло без кириллицы.
                # Такие имена доспрашиваем по одному — один битый пункт не тянет за собой
                # остальные девятнадцать.
                for idx, st in enumerate(got):
                    if st.get("status") != "сбой" or time.time() > budget:
                        continue
                    got[idx] = safe_unit(solve_translit, rel_or_abs(chunk[idx]),
                                         {"stem": os.path.basename(chunk[idx])[:-3],
                                          "cyrillic": ""},
                                         cfg, chunk[idx], call, deadline=budget)
            for offset, st in enumerate(got):
                accept(st, start + offset + 1)
    else:
        for i, path in enumerate(todo[:total], 1):
            if time.time() > budget:
                steps.append({"stem": "", "cyrillic": "", "status": "стоп",
                              "why": f"бюджет {cfg['budget_min']} мин исчерпан",
                              "backends": []})
                break
            st = safe_unit(solve_translit, rel_or_abs(path),
                           {"stem": os.path.basename(path)[:-3], "cyrillic": ""},
                           cfg, path, call, deadline=budget)
            accept(st, i)
    if apply and steps:
        KT.write_dict(rows, dict_path)
    done = sum(1 for s in steps if s["status"] == "переведено")
    return {"steps": steps, "cards": len(todo), "translated": done,
            "seconds": round(time.time() - started, 1)}


def report_translit(res: dict, apply: bool) -> str:
    L = [f"# Словарь имён — {utc_label()}", "",
         f"Карточек латиницей: **{res['cards']}** · переведено: **{res['translated']}** "
         f"· {res['seconds']} с", ""]
    if not apply:
        L += ["(dry-run) Словарь не записан. Применить: `--apply`.", ""]
    L += ["Пара пишется в словарь, а не сразу в имя файла: по словарю сущность находят и "
          "те места, которые ничего не переименовывают. Ссылка кириллицей обязана "
          "находить карточку, названную латиницей, ещё до переименования. Переименовать "
          "по заполненному словарю: `kb:translit --rename --apply`.", ""]
    for s in res["steps"][:80]:
        if s["status"] == "переведено":
            L.append(f"- `{s['stem']}` → **{s['cyrillic']}**")
        elif s["stem"]:
            L.append(f"- `{s['stem']}` — {s['status']}"
                     + (f": {s['why']}" if s["why"] else ""))
        else:
            L.append(f"- {s['status']}: {s['why']}")
    return "\n".join(L)


def twin_groups(cwd: str, min_score: float = 0.6, limit: int = 0) -> list:
    """Группы карточек-двойников по содержимому. Считает `kb_twins`, здесь — разбор."""
    groups = read_twin_groups(cwd, min_score)
    # Живые карточки, названные формами одного слова («Заявители» и «Заявитель»): текст у
    # них разный, и сходство по тексту их не находит, а правило слить их не вправе. Судит
    # модель — до 1.146.0 `kb:dedupe` отдавал эти пары человеку.
    wf = run_command(cwd, "kb_fix.py", ["--word-forms"])
    if wf["ok"]:
        try:
            known = {tuple(sorted(g)) for g in groups}
            for g in json.loads(wf["out"].strip().splitlines()[-1]):
                if len(g) > 1 and tuple(sorted(g)) not in known:
                    groups.append(g)
        except (ValueError, IndexError):
            pass
    groups = [g for g in groups if len(g) > 1]
    groups = [g for g in groups if not decided_apart(cwd, g)]
    return groups[:limit] if limit else groups


def decided_apart(cwd: str, group: list) -> bool:
    """Группу уже разбирали и признали разными сущностями? Тогда не спрашиваем снова.

    Похожесть по тексту никуда не девается, поэтому одна и та же группа выпадала в
    очередь каждый оборот маршрута и каждый раз стоила вызова модели. Вердикт записан
    в самих карточках — значит, и очередь читает его оттуда.
    """
    import build_plan as BP
    for name in group:
        path = BP.find_card(name, cwd)
        if not path:
            return False
        text = open(path, encoding="utf-8", errors="ignore").read()
        if not apart_names(text) >= {n for n in group if n != name}:
            return False
    return True


APART_HEAD = "## Не путать"


def apart_names(text: str) -> set:
    """Кого карточка уже объявила «не путать» — по разделу с вердиктом."""
    if APART_HEAD not in text:
        return set()
    tail = text.split(APART_HEAD, 1)[1].split("\n## ", 1)[0]
    return set(re.findall(r"\[\[([^\]|#]+)", tail))


def mark_apart(cwd: str, group: list, why: str) -> int:
    """Записать в сами карточки, что они об РАЗНЫХ сущностях, и почему. → сколько задето.

    Вердикт «оставлены раздельно» жил только в журнале прогона. Журнал живёт неделю, а
    карточка — всё время проекта, и следующий прогон спрашивал модель ровно о той же
    группе заново. Хуже того: человек, открывший карточку, не видел, что вопрос уже
    разбирали, — и разбирал его в третий раз. Решение о сущности принадлежит сущности.
    """
    import build_plan as BP
    touched = 0
    for name in group:
        path = BP.find_card(name, cwd)
        if not path:
            continue
        text = open(path, encoding="utf-8", errors="ignore").read()
        others = [n for n in group if n != name]
        if apart_names(text) >= set(others):
            continue
        line = ", ".join(f"[[{n}]]" for n in others)
        block = f"\n\n{APART_HEAD}\n\n{line} — другие сущности." + (f" {why}" if why else "")
        if APART_HEAD in text:
            head, rest = text.split(APART_HEAD, 1)
            body, tail = (rest.split("\n## ", 1) + [""])[:2]
            text = head + APART_HEAD + body.rstrip() + f"\n\n{line} — другие сущности." \
                   + (f" {why}" if why else "") + ("\n\n## " + tail if tail else "\n")
        else:
            text = text.rstrip() + block + "\n"
        # В `related:` лезть не надо: граф берёт связи и из тела тоже, а шапку с
        # блочным списком легко испортить. Вики-ссылка в разделе — уже ребро графа.
        _done, refusal = CT.try_write_card(path, text, op="body")
        if refusal:
            print(f"  ! «Не путать» не записано в {os.path.basename(path)}: {refusal}", file=sys.stderr)
            continue
        touched += 1
    return touched


def solve_twins(cfg: dict, cwd: str, group: list, apply: bool, call=None,
                deadline: float = 0.0) -> dict:
    """Решить судьбу одной группы двойников. Решает модель, не человек. → шаг отчёта.

    Пересборка базы с нуля не должна упираться в вопрос «сливать или нет»: он задавался
    человеку сотнями раз и означал, что прогон встал. Судить о том, одна это сущность или
    разные, можно по тексту — а значит, это работа модели.

    Слияние выполняет `kb:dedupe --merge`: тело проигравшей уезжает в раздел «Слияние»,
    синонимы объединяются, входящие ссылки переписываются, сама она уходит в архив со
    ссылкой на победителя. Ничего не удаляется безвозвратно.
    """
    call = call or AG.call_role
    step = {"group": group, "status": "оставлено", "keep": "", "why": "", "backends": []}
    from aurora_common import KB_ROOT, card_body, frontmatter
    import build_plan as BP
    rows = []
    for name in group[:12]:
        path = BP.find_card(name, cwd)
        if not path:
            continue
        text = open(path, encoding="utf-8", errors="ignore").read()
        fm = frontmatter(text)
        rows.append(f"### {name}\n"
                    f"раздел: {os.path.relpath(os.path.dirname(path), os.path.join(cwd, KB_ROOT))}"
                    f" · статус: {(fm.get('status') or '—').strip()}\n\n"
                    + " ".join(card_body(text).split())[:900])
    if len(rows) < 2:
        step.update(status="пропущена", why="карточек группы уже нет")
        return step

    r = call(cfg, "critic", [{"role": "user", "content": PROMPT_TWINS.format(
        group="\n\n".join(rows))}],
        deadline=deadline or (time.time() + AG.call_budget(cfg, "critic")))
    step["backends"].append(r.get("backend"))
    if not r["ok"]:
        fail_step(step, model_fail_note(r), r, key="why")
        return step
    verdict = parse_json(r["text"])
    if not isinstance(verdict, dict) or not isinstance(verdict.get("merge"), bool):
        # Не ответ, а мусор: «извините, не могу» нельзя принять за «это разные сущности» —
        # такой вердикт записывался в карточки раздела «Не путать» и закрывал группу навсегда.
        fail_step(step, "ответ модели не разобран: нет решения «merge»", r, key="why")
        return step
    return apply_twins_verdict(cwd, group, step, verdict, apply, r=r)


def apply_twins_verdict(cwd: str, group: list, step: dict, verdict: dict,
                        apply: bool, r=None) -> dict:
    """Записать решение по группе: развести, оставить или слить. Общее у одного и батча."""
    step["why"] = str(verdict.get("why") or "")[:200]
    if not verdict.get("merge"):
        if apply:
            step["apart"] = mark_apart(cwd, group, step["why"])
        return step
    keep = str(verdict.get("keep") or "").strip()
    if keep not in group:
        why = f"названа карточка не из группы: «{keep}»"
        if r is not None:
            fail_step(step, why, r, key="why")
        else:
            step.update(status="сбой", why=why)
        return step
    step["keep"] = keep
    losers = [n for n in group if n != keep]
    step["status"] = "слито" if apply else "слил бы"
    if not apply:
        return step
    for drop in losers:
        args = ["--dupes", "--merge", keep, drop, "--apply", "--allow-dirty"]
        res = run_command(cwd, "kb_fix.py", args)
        if not res["ok"]:
            fail_step(step, key="why",
                        why=f"слияние {drop}: " + (res.get("why") or res["out"][:200]))
            return step
    return step


BATCH_TWINS = 5


def _twin_rows(cwd: str, group: list) -> list:
    """Тексты карточек группы для промпта: имя, раздел, статус, начало тела."""
    from aurora_common import KB_ROOT, card_body, frontmatter
    import build_plan as BP
    rows = []
    for name in group[:12]:
        path = BP.find_card(name, cwd)
        if not path:
            continue
        text = open(path, encoding="utf-8", errors="ignore").read()
        fm = frontmatter(text)
        rows.append(f"### {name}\n"
                    f"раздел: {os.path.relpath(os.path.dirname(path), os.path.join(cwd, KB_ROOT))}"
                    f" · статус: {(fm.get('status') or '—').strip()}\n\n"
                    + " ".join(card_body(text).split())[:900])
    return rows


def solve_twins_batch(cfg: dict, cwd: str, groups: list, apply: bool,
                      call=None, deadline: float = 0.0):
    """Решить до 5 групп одним вызовом. → список шагов или None (тогда по одной)."""
    call = call or AG.call_role
    items, blocks = [], []
    for i, group in enumerate(groups, 1):
        rows = _twin_rows(cwd, group)
        if len(rows) < 2:
            items.append({"id": i, "group": group, "rows": rows})
            continue
        items.append({"id": i, "group": group, "rows": rows})
        blocks.append(f"## Группа {i}\n\n" + "\n\n".join(rows))
    if not blocks:
        return None
    r = call(cfg, "critic", [{"role": "user", "content": PROMPT_TWINS_BATCH.format(
        groups="\n\n".join(blocks))}],
        deadline=deadline or (time.time() + AG.call_budget(cfg, "critic")),
        output_model="TwinsBatch")
    if not r.get("ok"):
        return None
    data, _why = checked_json(r.get("text") or "", "TwinsBatch")
    if not data:
        return None
    got = {int(x["id"]): x for x in data.get("groups") or []
           if isinstance(x, dict) and isinstance(x.get("id"), int)}
    steps = []
    for item in items:
        group, rows = item["group"], item["rows"]
        step = {"group": group, "status": "оставлено", "keep": "", "why": "",
                "backends": [r.get("backend")]}
        if len(rows) < 2:
            step.update(status="пропущена", why="карточек группы уже нет")
            steps.append(step)
            continue
        x = got.get(item["id"])
        if not x:
            step.update(status="сбой", why="группы нет в ответе батча")
            steps.append(step)
            continue
        verdict = {"merge": bool(x.get("same")), "keep": str(x.get("keep") or ""),
                   "why": str(x.get("why") or "")}
        steps.append(apply_twins_verdict(cwd, group, step, verdict, apply, r=r))
    return steps


def run_twins(cfg: dict, cwd: str, apply: bool, limit: int = 0, call=None) -> dict:
    """Пройти по группам двойников и решить каждую моделью. → сводка."""
    started = time.time()
    budget = started + cfg["budget_min"] * 60
    groups = twin_groups(cwd, limit=limit)
    steps = []
    # Батч включён по умолчанию: живой замер на пяти группах дал те же 5 слияний,
    # один вызов вместо пяти и вдвое меньше времени. `=0` возвращает одиночный путь.
    batch = os.environ.get("AURORA_AGENT_BATCH_TWINS", "1") != "0"
    if batch:
        for start in range(0, len(groups), BATCH_TWINS):
            if time.time() > budget:
                steps.append({"group": [], "status": "стоп", "keep": "", "why":
                              f"бюджет {cfg['budget_min']} мин исчерпан, осталось "
                              f"{len(groups) - start}", "backends": []})
                break
            chunk = groups[start:start + BATCH_TWINS]
            try:
                got = solve_twins_batch(cfg, cwd, chunk, apply, call, deadline=budget)
            except Exception as e:                              # noqa: BLE001
                say(f"  батч двойников не вышел ({type(e).__name__}) — по одной")
                got = None
            if got is None:
                got = [safe_unit(solve_twins, ", ".join(str(x) for x in g)[:200],
                                 {"group": g, "keep": ""}, cfg, cwd, g, apply, call,
                                 deadline=budget) for g in chunk]
            else:
                # Группа, которой не нашлось места в ответе (или модель назвала карточку
                # не из неё), решается отдельно: батч не имеет права молча её потерять.
                for idx, st in enumerate(got):
                    if st.get("status") != "сбой" or time.time() > budget:
                        continue
                    got[idx] = safe_unit(solve_twins, ", ".join(str(x) for x in chunk[idx])[:200],
                                         {"group": chunk[idx], "keep": ""}, cfg, cwd,
                                         chunk[idx], apply, call, deadline=budget)
            steps.extend(got)
    else:
        for i, g in enumerate(groups, 1):
            if time.time() > budget:
                steps.append({"group": [], "status": "стоп", "keep": "", "why":
                              f"бюджет {cfg['budget_min']} мин исчерпан, осталось "
                              f"{len(groups) - i + 1}", "backends": []})
                break
            steps.append(safe_unit(solve_twins, ", ".join(str(x) for x in g)[:200],
                                   {"group": g, "keep": ""}, cfg, cwd, g, apply, call,
                                   deadline=budget))
    merged = sum(1 for s in steps if s["status"] in ("слито", "слил бы"))
    return {"steps": steps, "groups": len(groups), "merged": merged,
            "apart": sum(s.get("apart") or 0 for s in steps),
            "seconds": round(time.time() - started, 1)}


def report_twins(res: dict, apply: bool) -> str:
    L = [f"# Двойники по содержимому — {utc_label()}", "",
         f"Групп: **{res['groups']}** · слито: **{res['merged']}**"
         + (f" · разведено с записью в карточки: **{res['apart']}**" if res.get("apart") else "")
         + f" · {res['seconds']} с", ""]
    if not apply:
        L += ["(dry-run) Ничего не слито. Применить: `--apply`.", ""]
    L += ["Решает модель, а не человек: вопрос «одна это сущность или разные» решается по "
          "тексту, и упирать в него пересборку базы значит останавливать прогон сотни раз. "
          "Слияние обратимо — тело проигравшей уезжает в раздел «Слияние», сама она "
          "в архив со ссылкой на победителя.", ""]
    for s in res["steps"][:60]:
        if s["status"] in ("слито", "слил бы"):
            L.append(f"- **{s['keep']}** ← " + ", ".join(n for n in s["group"]
                                                         if n != s["keep"])
                     + (f" — {s['why']}" if s["why"] else ""))
        elif s["status"] == "оставлено":
            L.append(f"- оставлены раздельно: " + ", ".join(s["group"][:4])
                     + (f" — {s['why']}" if s["why"] else ""))
        else:
            L.append(f"- {s['status']}: {s['why']}")
    return "\n".join(L)


# ------------------------------------------------------------------ задача: эталон

PROMPT_GOLDEN = """Ты сверяешь контрольный вопрос базы знаний с кандидатами в ответ.

Эталон — список вопросов, на которые база обязана отвечать, и карточек, где лежит ответ.
Карточка, на которую указывал вопрос, пропала: её слили, переименовали или разобрали заново.
Движок нашёл похожие карточки. Твоя работа — сказать, **в какой из них лежит эталонный
ответ**, или что ни в одной.

Вопрос: {question}
Эталонный ответ: {answer}
Пропавшая карточка: {lost}

Кандидаты:

{candidates}

Правила, они же критерии проверки:

1. Подходит карточка, из текста которой эталонный ответ **следует**: те же факты, та же
   сущность. Похожая тема, соседний процесс, общий раздел — не ответ.
2. Эталон — измерительный прибор. Подогнать его под базу значит перестать замечать, что
   знание потеряно. Ответа нет ни в одном кандидате — так и скажи: пустой ответ честнее.
3. Выбирай из кандидатов, не придумывай имён.

Ответь строго одним JSON-объектом:

{{"card": "<имя карточки из кандидатов или пустая строка>", "why": "<одна фраза>"}}
"""


def solve_golden(cfg: dict, cwd: str, row: dict, apply: bool, call=None,
                 deadline: float = 0.0) -> dict:
    """Решить одну строку эталона с пропавшей целью. → шаг отчёта.

    До 4.10.2026 переезд цели предлагался списком, а принимал его человек — и строки
    копились: на PRJ-C 14 вопросов месяц указывали на пропавшие карточки, а замер качества
    поиска по ним мерил пустоту. Теперь судит модель, но строго: переписывается только
    строка, ответ на которую есть в тексте кандидата (решение пользователя 4.10.2026).
    """
    call = call or AG.call_role
    step = {"num": row.get("num"), "status": "оставлено", "card": "", "why": "",
            "lost": row.get("lost") or [], "backends": []}
    from aurora_common import card_body
    import build_plan as BP
    blocks = []
    for name in row.get("candidates") or []:
        path = BP.find_card(name, cwd)
        if path:
            text = open(path, encoding="utf-8", errors="ignore").read()
            blocks.append(f"### {name}\n\n" + " ".join(card_body(text).split())[:1200])
    if not blocks:
        step.update(status="без кандидата", why="поиск не нашёл живой карточки по вопросу")
        return step
    r = call(cfg, "critic", [{"role": "user", "content": PROMPT_GOLDEN.format(
        question=row.get("q", ""), answer=row.get("answer", "") or "—",
        lost=", ".join(step["lost"]), candidates="\n\n".join(blocks))}],
        deadline=deadline or (time.time() + AG.call_budget(cfg, "critic")))
    step["backends"].append(r.get("backend"))
    if not r["ok"]:
        fail_step(step, model_fail_note(r), r, key="why")
        return step
    verdict = parse_json(r["text"])
    if not isinstance(verdict, dict) or "card" not in verdict:
        fail_step(step, "ответ модели не разобран: нет поля «card»", r, key="why")
        return step
    card = str(verdict.get("card") or "").strip()
    step["why"] = str(verdict.get("why") or "")[:200]
    if not card:
        return step                      # ответа нет ни в одном — строка остаётся
    if card not in (row.get("candidates") or []):
        fail_step(step, f"названа карточка не из кандидатов: «{card}»", r, key="why")
        return step
    step.update(card=card, status="переведено" if apply else "перевёл бы")
    if apply:
        res = run_command(cwd, "kb_search_quality.py",
                          ["--golden-remap", "--set", f"{row['num']}={card}", "--apply"])
        if not res["ok"]:
            # Причина — первой строкой вывода команды, а не его хвостом: хвост трассировки
            # («~~~~^^^^») ничего не называет.
            fail_step(step, key="why", why=res.get("refused")
                        or ((res["out"] or "").strip().splitlines() or ["?"])[0][:200])
    return step


def run_golden(cfg: dict, cwd: str, apply: bool, limit: int = 0, call=None) -> dict:
    """Эталон с пропавшими целями: сначала механика (слияния, синонимы), потом модель."""
    started = time.time()
    budget = started + cfg["budget_min"] * 60
    followed = run_command(cwd, "kb_search_quality.py",
                           ["--golden-remap", "--follow"] + (["--apply"] if apply else []))
    moved = len(re.findall(r"^- строка \d+:", followed.get("out") or "", re.M))
    got = need_ran(run_command(cwd, "kb_search_quality.py", ["--golden-remap", "--json"], timeout=900),
                   "строки эталона не прочитаны")
    # Вывод — stdout вместе с stderr: предупреждение «индекса нет» может встать после JSON.
    rows = []
    for line in reversed((got.get("out") or "").splitlines()):
        if line.startswith("["):
            try:
                rows = json.loads(line)
            except ValueError:
                rows = []
            break
    if limit:
        rows = rows[:limit]
    steps = []
    for i, row in enumerate(rows, 1):
        if time.time() > budget:
            steps.append({"num": None, "status": "стоп", "card": "", "lost": [], "why":
                          f"бюджет {cfg['budget_min']} мин исчерпан, осталось "
                          f"{len(rows) - i + 1}", "backends": []})
            break
        steps.append(safe_unit(solve_golden, f"эталон {row.get('num')}",
                               {"num": row.get("num"), "card": "", "lost": row.get("lost") or []},
                               cfg, cwd, row, apply, call, deadline=budget))
    done = sum(1 for s in steps if s["status"] in ("переведено", "перевёл бы"))
    return {"steps": steps, "rows": len(rows), "moved": moved, "remapped": done,
            "failed": "" if got["ok"] else (got.get("refused")
                                            or ((got["out"] or "").strip().splitlines() or ["?"])[0]),
            "seconds": round(time.time() - started, 1)}


def report_golden(res: dict, apply: bool) -> str:
    L = [f"# Эталон: пропавшие цели — {utc_label()}", "",
         f"Переведено по имени (слияние, синоним): **{res['moved']}** · строк для модели: "
         f"**{res['rows']}** · переведено моделью: **{res['remapped']}** · {res['seconds']} с", ""]
    if res.get("failed"):
        L += [f"Предложения не собраны: {res['failed']}", ""]
    if not apply:
        L += ["(предпросмотр) Эталон не тронут. Применить: `--apply`.", ""]
    L += ["Строка переписывается, только если ответ на вопрос есть в тексте карточки-кандидата. "
          "Нет ни в одной — строка остаётся, и линтер честно показывает потерянное знание.", ""]
    for s in res["steps"][:60]:
        if s["status"] in ("переведено", "перевёл бы"):
            L.append(f"- строка {s['num']}: {', '.join(s['lost'])} → **{s['card']}** — {s['why']}")
        elif s["status"] == "оставлено":
            L.append(f"- строка {s['num']}: ответа нет ни в одном кандидате — {s['why']}")
        else:
            L.append(f"- строка {s['num']}: {s['status']} — {s['why']}")
    return "\n".join(L)


# ------------------------------------------------------------------ задача: синонимы

CONFLICT_RE = re.compile(r"^- «([^»]+)» → (.+)$", re.M)


def read_conflicts(cwd: str) -> list:
    """[(синоним, [карточки])] — из движка, не от модели.

    Берём машинный список: человеческий отчёт режется до 15 строк, и агент, читая его,
    отчитывался бы обо всех увиденных, не зная, что остальные ему не показали.
    """
    r = need_ran(run_command(cwd, "kb_fix.py", ["--aliases", "--json"]),
                 "конфликты синонимов не прочитаны")
    try:
        data = json.loads(r["out"].strip() or "[]")
        return [(d["alias"], d["cards"]) for d in data]
    except (ValueError, KeyError, TypeError):
        out = []                                   # старый движок в проекте — читаем текст
        for alias, cards in CONFLICT_RE.findall(r["out"]):
            out.append((alias, [c.strip() for c in cards.split(",") if c.strip()]))
        return out


# Линтер не отработал (срок, запуск). Не путать с -1: так линтер отвечает, когда ошибок в выводе
# нет вовсе (старый движок без него) — тот случай прогон не краснит.
LINT_DEAD = -2


def lint_conflicts(cwd: str) -> int:
    """Оракул: сколько конфликтов синонимов видит линтер. Проверяет факт, а не мнение.
    -1 — линтер не отработал (срок, запуск): «0 конфликтов» о нём сказать нельзя."""
    r = run_command(cwd, "kb_lint.py", [])
    if r.get("rc") is None and r.get("why"):
        return -1
    m = re.search(r"одинаковые alias у разных карточек:\s*(\d+)", r["out"])
    return int(m.group(1)) if m else 0


def shown_errors(n: int) -> str:
    """Число из счёта движка для отчёта (ошибки базы, источники плана, конфликты); не измеренное
    (-1, `LINT_DEAD`) — «н/д», а не «-2» и не «-1 → 3»."""
    return str(n) if n >= 0 else "н/д"


def oracle_blind(res: dict, apply: bool) -> bool:
    """Оракул ослеп: линтер не отработал (срок, запуск) до или после работы, либо до неё отвечал,
    а после — нет. «Ошибок не прибавилось» тут не вывод, а незнание — прогон успехом не называем.
    Старый движок без линтера (-1 и до, и после) слепым не считается: он не отвечал и прежде."""
    before, after = res["before"]["errors"], res["after"]["errors"]
    return bool(apply and (before >= 0 > after or LINT_DEAD in (before, after)))


def lint_errors(cwd: str, orphans: bool = True) -> int:  # noqa: C901
    """Ошибок базы по линтеру. `orphans=False` — без «карточек без связей».

    Разбор заводит карточки, а связи им ставит следующий шаг (`agent:relink`): новая
    карточка сразу после разбора без связей по замыслу. Оракул разбора считал её ухудшением
    базы — на PRJ-A 22.09.2026 «ошибок стало больше: 10 → 13» ровно на три заведённые
    карточки, и разбор выходил с кодом 1 при чистой работе.
    """
    r = run_command(cwd, "kb_lint.py", ["--summary"] if orphans else [])
    if r.get("rc") is None and r.get("why"):
        return LINT_DEAD                          # не отработал: частичный вывод не в счёт
    m = re.search(r"ошибок (\d+)", r["out"])
    if not m:
        return -1
    n = int(m.group(1))
    if not orphans:
        o = re.search(r"карточки без связей:\s*(\d+)", r["out"])
        n -= int(o.group(1)) if o else 0
    return n


PROMPT_WORKER = """Ты разбираешь конфликт синонимов в базе знаний проекта.

Синоним «{alias}» принадлежит сразу нескольким карточкам, поэтому ссылка по нему
неоднозначна — движок не может выбрать, какая карточка имелась в виду.

Карточки — имя, тип и начало тела (в скобках — точное имя для ответа):
{cards}

Суди по СОДЕРЖАНИЮ карточек, а не по их именам: имена похожи именно потому, что кто-то
не смог их различить.

Твоё решение — одно из двух, и это главный выбор:

1. РАЗНЫЕ сущности (например, алгоритм и система, требование и экранная форма). Тогда
   уточни синоним у каждой карточки так, чтобы он отражал именно её. Уточнение должно
   быть осмысленным: «Курс валют ЦБ (сервис)» — годится, «SPR-001 (Statuses)» — нет,
   это маскировка названием папки, а не смысл. Различать кодом карточки («… (код 005)»,
   «… (REJ_007)») запрещено: код ничего не говорит человеку, который ищет знание.
   Уточнение должно называть то, ЧЕМ карточки отличаются по существу: этап процесса,
   вид нарушения, роль в системе.

2. ОДНА И ТА ЖЕ сущность, записанная дважды (одно определение, один справочник, один
   процесс — просто в разных разделах или на разных языках). Тогда НЕ выдумывай
   различий: это дубль, его должен слить человек командой kb:dedupe. Твоя работа —
   честно это назвать.

Ответь строго одним JSON-объектом, без пояснений вокруг:

{{"verdict": "distinct", "renames": [{{"card": "<имя карточки>", "new": "<новый синоним>"}}]}}
или
{{"verdict": "duplicate", "reason": "<чем карточки совпадают, одна фраза>"}}

Правила для renames: по одной записи на карточку, которой синоним нужен уточнённый;
в поле "card" копируй имя из скобок ДОСЛОВНО, ничего не сокращая и не переставляя;
новый синоним не должен совпадать с существующими у других карточек."""

PROMPT_CRITIC = """Ты проверяешь решение по конфликту синонимов в базе знаний, ДО записи.

Синоним: «{alias}»
Карточки:
{cards}

Предложенное решение:
{proposal}

Проверь три вещи:
1. Если предложено «distinct» — точно ли это разные сущности? Если карточки описывают
   одно и то же, решение неверно: это дубль.
2. Если предложены уточнения — осмысленны ли они? Суффикс раздела или технический
   префикс вместо смысла — плохое уточнение.
3. Если предложено «duplicate» — точно ли карточки об одном и том же?

Ответь строго одним JSON-объектом:
{{"ok": true}}
или
{{"ok": false, "why": "<что не так, одна фраза>", "better": "distinct|duplicate"}}"""

def parse_json(text: str) -> dict | None:
    """Достать JSON из ответа модели: она любит обрамлять его текстом или ```-оградой.

    Жадный шаблон «от первой `{` до последней `}`» ломался ровно на тех ответах, которые
    модель пишет чаще всего: рассуждение с фигурными скобками перед ответом, пояснение со
    скобкой после него. На живом проекте так падала страница-лента на каждом обороте, и
    маршрут вставал. Объект ищем разбором с каждой `{` — первый целый словарь и есть ответ.
    """
    text = re.sub(r"<think>.*?</think>", "", text or "", flags=re.S)
    text = re.sub(r"^```(?:json)?|```$", "", text.strip(), flags=re.M).strip()
    decoder = json.JSONDecoder()
    for m in re.finditer(r"\{", text):
        try:
            obj, _end = decoder.raw_decode(text, m.start())
        except ValueError:
            continue
        if isinstance(obj, dict):
            return obj
    return None


def checked_json(text: str, model: str) -> tuple[dict | None, str]:
    """Разобрать JSON и проверить форму. → (данные, причина отказа).

    Форма — из `agent_schemas`, один перечень на адаптер и прямой HTTP. Проверка
    снисходительная: обязательные поля и типы, лишние пояснения рядом разрешены.
    """
    data = parse_json(text)
    if data is None:
        return None, "ответ модели не разобран как JSON"
    if not model:
        return data, ""
    try:
        import agent_schemas
        ok, why = agent_schemas.validate(model, data)
    except Exception:                                  # noqa: BLE001
        return data, ""       # старая копия кита без схем — работаем как прежде
    return (data, "") if ok else (None, f"ответ не прошёл форму {model}: {why}")


def card_excerpt(cwd: str, rel: str, chars: int = 700) -> str:
    """Тип, заголовок и начало тела карточки — то, по чему только и можно судить о смысле."""
    path = Path(cwd) / "AuroraKnowledgeDB" / f"{rel}.md"
    if not path.is_file():
        return ""
    try:
        text = path.read_text(encoding="utf-8")
    except OSError:
        return ""
    kind = re.search(r"^type:\s*(.+)$", text, re.M)
    body = body_of(text)
    body = re.sub(r"\[\[([^\]|]+)(?:\|[^\]]*)?\]\]", r"\1", body)      # ссылки мешают читать
    body = "\n".join(l for l in body.splitlines() if l.strip())[:chars]
    return (f"  тип: {kind.group(1).strip()}\n" if kind else "") + \
           "\n".join("  " + l for l in body.splitlines())


def solve_conflict_safe(cfg: dict, cwd: str, alias: str, cards: list, *args, **kw) -> dict:
    """`solve_conflict` с границей исключений: конфликт, на котором разбор упал, — шаг «сбой»."""
    try:
        return solve_conflict(cfg, cwd, alias, cards, *args, **kw)
    except BrokenPipeError:
        raise                       # труба панели закрыта: прогон брошен — это конец, а не сбой единицы
    except Exception as e:                                  # noqa: BLE001 — граница единицы работы
        return crash_step(alias, e, alias=alias, cards=cards, degraded=False)


def solve_conflict(cfg: dict, cwd: str, alias: str, cards: list, apply: bool,
                   use_critic: bool, call=None, deadline: float | None = None) -> dict:
    """Разобрать один конфликт. → {status, note, backend, model, degraded}."""
    call = call or AG.call_role
    # Модель называет карточку так, как увидела её в списке, — поэтому точное имя даём
    # отдельно и просим копировать дословно: «Получение-курсов-валют» вместо
    # «ALG-309-Получение-курсов-валют» стоило одного молча несделанного шага.
    #
    # И главное — тело карточки. По одним именам файлов различить смысл нельзя, и первый
    # живой прогон это показал: получались «(код 005)» и «(код 007)» — различение
    # техническим кодом вместо смысла, то есть ровно тот ai-slop, которого мы избегаем.
    listing = "\n".join(f"- {c}  (точное имя: {c.rsplit('/', 1)[-1]})\n{card_excerpt(cwd, c)}"
                        for c in cards)
    step = {"alias": alias, "cards": cards, "status": "", "note": "",
            "backends": [], "degraded": False}

    r = call(cfg, "worker", [{"role": "user", "content":
                              PROMPT_WORKER.format(alias=alias, cards=listing)}],
             deadline=deadline)
    if not r["ok"]:
        fail_step(step, model_fail_note(r), r, key="note")
        return step
    step["backends"].append((r["backend"], r["model"]))
    step["tps"] = r.get("tps") or step.get("tps") or 0
    step["degraded"] = r["backend"] != 1
    proposal = parse_json(r["text"])
    if not proposal or "verdict" not in proposal:
        fail_step(step, "ответ модели не разобран как JSON", r, key="note")
        return step

    if use_critic:
        c = call(cfg, "critic", [{"role": "user", "content": PROMPT_CRITIC.format(
            alias=alias, cards=listing, proposal=json.dumps(proposal, ensure_ascii=False))}],
            deadline=deadline)
        if c["ok"]:
            step["backends"].append((c["backend"], c["model"]))
            step["degraded"] = step["degraded"] or c["backend"] != 1
            verdict = parse_json(c["text"]) or {}
            if verdict.get("ok") is False:
                step.update(status="отклонено критиком",
                            note=(verdict.get("why") or "критик не согласен"))
                return step

    if proposal["verdict"] == "duplicate":
        # Карточки об одном и том же — это двойники, и сливает их движок тем же путём, что и
        # `agent:twins`: тело проигравшей уезжает в раздел «Слияние», синонимы объединяются,
        # ссылки переписываются, сама она — в архив. Знание не теряется, и человек здесь
        # не нужен (принцип 29.09.2026: «на человеке» — пробел движка).
        from aurora_common import fold
        names = [c.rsplit("/", 1)[-1] for c in cards]
        keep = next((n for n in names if fold(n) == fold(alias)), names[0])
        merged = []
        for drop in [n for n in names if n != keep]:
            if apply:
                res = run_command(cwd, "kb_fix.py", ["--dupes", "--merge", keep, drop,
                                                     "--apply", "--allow-dirty"])
                if not res["ok"]:
                    fail_step(step, key="note", why=f"слияние {drop} → {keep} не прошло: "
                                + (res.get("why") or res["out"][:200]))
                    return step
            merged.append(drop)
        step.update(status="слито" if apply else "слил бы",
                    note=f"оставлена {keep}, слиты: {', '.join(merged)} — "
                         + (proposal.get("reason") or "карточки об одном и том же")[:120])
        return step

    renames = [x for x in (proposal.get("renames") or [])
               if x.get("card") and x.get("new")]
    if not renames:
        fail_step(step, "verdict=distinct, но уточнений не предложено", r, key="note")
        return step

    done = []
    for item in renames:
        args = ["--set-alias", item["card"], "--old", alias, "--new", item["new"]]
        if apply:
            args.append("--apply")
            args.append("--allow-dirty")   # чекпойнт уже зафиксировал состояние
        res = run_command(cwd, "kb_fix.py", args)
        if res.get("refused"):
            fail_step(step, "команда отклонена: " + res["refused"], key="note")
            return step
        if not res["ok"]:
            fail_step(step, key="note",
                        why="команда не выполнила правку: "
                             + (res.get("why") or res["out"][:200]))
            return step
        done.append(f"{item['card']} → «{item['new']}»")
    step.update(status="уточнено" if apply else "уточнил бы", note="; ".join(done))
    return step


# ------------------------------------------------------------------ задача: сборка

SOURCE_RE = re.compile(r"^- (?:🆕|♻️)\s*\[([^\]]+)\]\s*(.+?)\s*\((\d+) КБ\)\s*$", re.M)
SECTION_RE = re.compile(r"^\s{2}(\d+)\.\s+(.+?)\n\s+(\d+) симв\.\s*·\s*(.*)$", re.M)


def read_partition(cwd: str, partition: int) -> list:
    """[(группа, путь, КБ)] — что разбирать: весь план по порядку или одна партия.

    Партии придуманы под контекст модели, которой человек отдаёт задание целиком. Агент
    берёт по одному источнику, и деление ему только мешает: партия кончалась, в ней
    оставалось два источника без структуры, и каждый следующий прогон брал те же два и
    отчитывался «разобрано 0». Поэтому по умолчанию агент идёт по плану подряд.
    """
    args = ["--partition", str(partition)] if partition else ["--tasks", "0"]
    r = run_command(cwd, "build_plan.py", args)
    return [(g, path, int(kb)) for g, path, kb in SOURCE_RE.findall(r["out"])]


def read_sections(cwd: str, source: str) -> list:
    """Раскадровка источника: [(номер, заголовок, символов, превью)]."""
    # Агент не открывает источник — он судит только по этому тексту. На коротком превью
    # первый же прогон объявил пустым нормальный справочник: «содержимого не видно».
    r = run_command(cwd, "build_plan.py", ["--slice", source, "--slice-chars", "900"])
    head = r["out"].split("ЗАДАНИЕ АССИСТЕНТУ", 1)[0]
    return [(int(n), title.strip(), int(size), prev.strip())
            for n, title, size, prev in SECTION_RE.findall(head)]


def defer(cwd: str, source: str, step: dict, apply: bool,
          lead: str = "заголовков нет, карточку пишут чтением") -> dict:
    """Отложить источник человеку — и убрать его из очереди плана.

    Раньше такой источник просто оставался в плане, и следующая партия бралась за него
    снова. В проекте, где голова плана — полторы сотни справочников без заголовков, это
    значило вечный цикл на первых пятнадцати: ночной прогон разбирал ноль карточек из
    тысячи трёхсот и останавливался, объявляя тупик. Тупика нет — есть работа, которую
    агент делать не вправе, и её надо отложить, а не упереться в неё.

    Отметка честная: причина написана словами и начинается с «ОТЛОЖЕНО ЧЕЛОВЕКУ». Это та же
    отметка `--done --empty`, что и у пустого источника: `kb:build --reopen` её не снимает,
    источник вернётся в план при правке файла (изменился хеш).
    """
    if apply:
        step["deferred"] = True
        run_command(cwd, "build_plan.py",
                    ["--done", source, "--empty",
                     f"ОТЛОЖЕНО ЧЕЛОВЕКУ: {lead} — "
                     + str(step.get("note", ""))[:120]])
    return step


# Слова, по которым видно: упала связь, а не источник. Таймаут, отказ соединения, «ни один
# бэкенд не ответил» — это про контур, и следующий источник упадёт ровно так же.
OFFLINE_SIGNS = ("timed out", "timeout", "connection error", "connection refused",
                 "ни один бэкенд", "temporarily unavailable", "failed to establish",
                 "name or service not known", "ssl", "network is unreachable",
                 "обрыв связи")      # метка `agent_core.LINK_FAILURE` в итоговой строке вызова
OFFLINE_WAIT = 300          # секунд между попытками достучаться: VPN поднимают минутами
OFFLINE_TRIES = 24          # два часа ожидания; дольше — это не обрыв, а выключенный шлюз
LINK_POLL = 15.0            # секунд между перепроверками связи, когда её ждут по проверке соединений


def wait_for_link(deadline: float, tried: int = 0) -> bool:
    """Переждать обрыв связи по проверке соединений → True, если ждали ею; False — причина ей не известна.

    Проверка включена и знает, что недоступны все провайдеры моделей: ждём их возвращения, перепроверяя каждые 15 секунд,
    а не вслепую по пять минут. Предел тот же, что у прежнего ожидания: в маршруте, доводящем дело до конца, — окно
    прогона, иначе — те же `OFFLINE_TRIES` пауз. Проверка выключена или все живы (беда не из связи) — False, и вызывающий
    ждёт по-старому (`OFFLINE_WAIT`)."""
    try:
        import conn_gate as G
    except ImportError:
        return False
    cap = deadline if AG.persist_mode() else min(deadline, time.time() + OFFLINE_WAIT * max(1, OFFLINE_TRIES - tried))
    return G.wait_llm_back(cap, poll=LINK_POLL, say=lambda t: say(f"=== {t}"))


def until_done(cwd: str, a, task: str, run_batch, report, headline, passed,
               remaining=None) -> dict:
    """Заходы до конца очереди — одно правило для задач, чья очередь — карточки.

    Каждый заход со своим коммитом: откатывается любой, прерванный прогон не теряет
    сделанного. Между заходами очередь пересчитывает сам заход — обходом файлов, даром.
    Стоп — когда очередь пуста, когда шлюзы легли, когда заход не прошёл ни одной
    карточки (обрыв связи — ждём и продолжаем с того же места) и когда закрылось окно.

    `run_batch()` → ответ захода с `left` и `steps`; `passed(res)` — сколько карточек
    заход прошёл. `remaining()` — настоящий остаток очереди для сообщений об остановке, когда
    `left` захода его не равен (заход не берёт уже пробованные): на PRJ-A 22.09.2026 было
    «остаток 379 доделает следующий прогон» при 478 в очереди.
    → {res: последний, results: все, batches: заходов, texts: отчёты}.
    """
    def left_now(res):
        return remaining() if remaining else res["left"]

    deadline = time.time() + a.hours * 3600
    batch, texts, waits, results = 0, [], 0, []
    stopped = ""          # "checkpoint" или "commit_result" — Git не дал продолжить
    while True:
        batch += 1
        say(f"\n=== заход {batch} · до конца окна "
            f"{human_time(max(0, deadline - time.time()))}")
        res = run_batch()
        results.append(res)
        if res.get("stopped") == "commit_result":
            stopped = "commit_result"  # периодическая публикация внутри захода уже остановилась
            break
        texts.append(report(res))
        if not _publish_result(cwd, f"agent:{task}", f"заход {batch}: {headline(res)}", not a.no_checkpoint):
            stopped = "commit_result"
            break
        if not res["left"]:
            say(f"\n=== очередь пройдена: заходов {batch}")
            break
        if res.get("gateways_down"):
            # Предохранитель в заходе уже сработал: следующий заход упрётся в те же
            # занятые слоты и снова прождёт по сроку на каждую карточку.
            say(f"\n=== заход {batch}: шлюзы не отвечают — {FAILS_IN_A_ROW} сбоя подряд. "
                f"Останавливаюсь, остаток {left_now(res)} доделает следующий прогон")
            break
        if passed(res) <= 0:
            # Ни одной карточки за заход — это не «мало работы», а стоп. Обрыв связи
            # лечится ожиданием, как у первичной сборки: очередь держит отметки, поэтому
            # продолжаем ровно с той же карточки.
            if looks_offline(res) and (waits < OFFLINE_TRIES or AG.persist_mode()) \
                    and time.time() < deadline:
                waits += 1
                say(f"\n=== связь потеряна (попытка {waits}"
                    + ("" if AG.persist_mode() else f" из {OFFLINE_TRIES}") + "): "
                    f"жду {OFFLINE_WAIT // 60} мин и продолжаю с той же карточки")
                if not wait_for_link(deadline, waits):
                    time.sleep(OFFLINE_WAIT)
                continue
            say(f"\n=== заход {batch} не прошёл ни одной карточки"
                + (f", связь не вернулась за {waits * OFFLINE_WAIT // 60} мин"
                   if waits else "") + ": останавливаюсь, разбираться человеку")
            break
        waits = 0
        if time.time() > deadline:
            say(f"\n=== окно {a.hours} ч закрылось: заходов {batch}, "
                f"осталось карточек {left_now(res)}")
            break
        if not a.no_checkpoint:
            cp = checkpoint(cwd, f"agent:{task}", True)
            if not cp["ok"] or cp.get("index_warning"):
                # Без чекпойнта следующий заход писал бы по несохранённой работе человека.
                say("\n=== " + checkpoint_stop_line(cwd, cp))
                stopped = "checkpoint"
                break
    return {"res": res, "results": results, "batches": batch, "texts": texts, "stopped": stopped}


def lap_steps(cfg: dict, pending: int = 0) -> int:
    """Сколько источников разбирать за один запуск разбора: не меньше полной волны пула.

    Лимит шагов (15 по умолчанию) ставили, когда разбор шёл в один поток. При пуле в 24
    потока он оставлял девять свободными и резал 42 источника на три оборота маршрута, а
    каждый оборот заново гонит типы, тезисы, вынос, индекс, связи и карты (PRJ-B
    24.09.2026). Источники одной волны друг друга всё равно не видят: индекс для следующей
    партии обновляется между оборотами — так что волна целиком ничего не теряет.

    `pending` — сколько источников ждёт в плане. Если их больше одной волны, партия
    растягивается до двух волн (и не больше 96): второй оборот стоит не только разбора,
    но и полного круга тезисов, выноса, связей и карт. Живой прогон 08.11.2026: 24 источника
    за 17 минут, а следующий круг по 7 карточкам — ещё 9 минут; две волны подряд дешевле
    двух кругов. Предел `budget_min` при этом остаётся главным: партия не бесконечна.
    """
    width = AG.effective_width(cfg)
    wave = max(cfg["max_steps"], width)
    if pending <= wave:
        return wave
    return min(pending, max(wave, min(2 * width, 96)))


def distill_every(cfg: dict) -> int:
    """Через сколько записанных тезисов фиксировать проход до конца очереди.

    Проход идёт часами, и прерванный не должен терять сделанного. Коммит на каждую
    карточку засорил бы историю сотнями записей; раз в четыре ширины пула — это минуты
    работы и не больше нескольких десятков коммитов на всю очередь.
    """
    width = AG.effective_width(cfg)
    return max(cfg["max_steps"], 4 * width)


def looks_offline(res: dict) -> bool:
    """Партия встала из-за связи, а не из-за содержания источников.

    Живой случай: ночью отвалился VPN. Три источника упали по таймауту, остались в голове
    плана, и каждая следующая партия бралась за них снова. Прогона хватило до утра, но
    работы в нём не было — цикл остановился, а 667 источников остались неразобранными.

    Обрыв связи лечится ожиданием, а не вмешательством человека: это ровно та ситуация,
    где докачка файла продолжается сама. Отличаем по тексту сбоя — у сетевых ошибок он
    свой и на содержание источника не похож.
    """
    notes = " ".join(str(s.get("note", "")) for s in res.get("steps", [])
                     if s.get("status") == "сбой").lower()
    return bool(notes) and any(w in notes for w in OFFLINE_SIGNS)


def where(step: dict) -> str:
    """Кто и по какому маршруту это сделал: модель, номер бэкенда, скорость.

    Ночной прогон идёт часами и молча меняет исполнителя: первый бэкенд занят — работа
    уходит на второй, тот отвечает вдвое медленнее, и человек видит только, что «стало
    долго». Строка отвечает на три вопроса сразу: какая модель, через какой бэкенд и с
    какой скоростью. Скорость — из `usage` самого сервера; не отдал — не показываем.
    """
    used = step.get("backends") or []
    if not used:
        return ""
    n, model = used[-1][0], used[-1][1]
    tail = f" · {step['tps']} ток/с" if step.get("tps") else ""
    rest = f" (+{len(used) - 1} на проверке)" if len(used) > 1 else ""
    return f"  [{model} · бэкенд №{n}{tail}{rest}]"


def used_model(step: dict) -> str:
    """Имя модели, ответившей на шаге. Пусто — если ответа не было."""
    used = step.get("backends") or []
    return str(used[-1][1]) if used and len(used[-1]) > 1 else ""


def critic_disputed_before(cwd: str, source: str) -> bool:
    """Критик уже отклонял разбор этого же текста источника — прошлым оборотом или прогоном."""
    import build_plan as BP
    try:
        data = json.load(open(os.path.join(cwd, BP.FAILURES), encoding="utf-8"))
    except (OSError, ValueError):
        return False
    rec = (data or {}).get(source.replace("\\", "/")) or {}
    try:
        same = rec.get("hash") == BP.file_hash(os.path.join(cwd, source))
    except OSError:
        return False
    return same and str(rec.get("note") or "").strip() != "" and bool(rec.get("critic"))


def defer_if_content_fail(cwd: str, source: str, step: dict, apply: bool) -> None:
    """Учесть сбой разбора по содержанию: после нескольких подряд план отложит источник.

    Источник, на который модель раз за разом не даёт разбираемого ответа, оставался в
    плане навсегда: «осталось» не убывало, и маршрут вставал застоем на каждом обороте.
    На живом проекте так одна страница-лента держала «Обновить базу» четыре прогона
    подряд. Сбой связи сюда не идёт — он не про источник, и откладывать его нельзя.
    Пишет только главный поток: учёт сбоев — отдельный файл, с манифестом не гоняется.
    """
    if not apply or not step.get("content_fail"):
        return
    args = ["--failed", source, "--note", step["note"][:300]]
    if step.get("status") == "отклонено критиком":
        args.append("--critic")
    r = run_command(cwd, "build_plan.py", args)
    last = ((r.get("out") or "").strip().splitlines() or [""])[-1]
    if last:
        say(f"      {last}")


def build_left(cwd: str) -> tuple:
    """(осталось, обработано) по счёту движка.

    Оракул считает по «обработано»: «осталось» умеет расти само — правка источника
    возвращает его в план значком ♻️, и прогон, сделавший всё правильно, выглядел бы
    сбойным просто потому, что рядом кто-то поправил файл.
    """
    r = run_command(cwd, "build_plan.py", ["--status"])
    if r.get("rc") is None and r.get("why"):
        return (-1, -1)
    left = re.search(r"осталось:\s*(\d+)", r["out"])
    done = re.search(r"обработано:\s*(\d+)", r["out"])
    return (int(left.group(1)) if left else -1, int(done.group(1)) if done else -1)


# ------------------------------------------------------------------ словарь в промпт

# Словарь проекта читается один раз на процесс: он не меняется, пока идёт разбор, а
# обход базы на каждую карточку стоил бы дороже самого разбора.
_TERMS: dict = {}
_TERMS_ROOT = None


def terms_of(root: str = "") -> dict:
    """Расшифровки сокращений проекта. Кэш на процесс."""
    global _TERMS, _TERMS_ROOT
    import aurora_common as AC
    key = os.path.abspath(root or ".")
    if _TERMS_ROOT != key:
        base = os.path.join(root, AC.KB_ROOT) if root else AC.KB_ROOT
        _TERMS, _TERMS_ROOT = AC.project_terms(base), key
    return _TERMS


def with_terms(prompt: str, text: str, root: str = "") -> str:
    """Промпт со словарём проекта впереди — и с запретом придумывать расшифровки.

    Разбор источника видит текст, но не видит базы. Встретив незнакомое сокращение,
    модель придумывает правдоподобную расшифровку — не по злому умыслу, а потому что
    промпт требует определения, а сказать «не знаю» ей никто не разрешал. На живом
    проекте так родились два выдуманных значения одной аббревиатуры; они разошлись по
    карточкам и читаются как факт.

    Лечится двумя вещами сразу, и обе тут: **дать** то, что база уже знает, и **явно
    разрешить не знать остальное**. Одного списка мало — сокращений всегда больше, чем
    записано; одного запрета мало — модель начнёт оставлять как есть даже то, что в базе
    расшифровано.
    """
    import aurora_common as AC
    return AC.terms_block(text, terms_of(root)) + "\n" + prompt


# ------------------------------------------------------------------ кандидаты из базы

CANDIDATES = 12         # сколько существующих карточек показать разбору
CAND_SUMMARY = 110      # длина фразы о сути в списке кандидатов


# Гибридная выборка — та же, которой отвечает «Спросить» и собирается контекст перед
# производством: слова с весом по редкости (IDF) плюс добавка от векторов. Своя копия
# ранжирования разошлась бы с настоящей, поэтому берём ту.
_HYB: dict = {}          # {корень проекта: (когда собрано, карточки ctx_pack)}
_HYB_LOCK = threading.Lock()
# Обзор базы живёт до конца партии, а не две минуты. Замер на 2661 карточке:
# load_cards + measure_rarity — 5,5 с, и прежний TTL 120 с заставлял пересобирать обзор
# восемь раз за один `agent:build` (17 минут). Источники одной волны друг друга всё
# равно не видят (см. `lap_steps`), поэтому устаревание внутри партии ничего не ломает;
# между партиями кеш снимает `drop_hyb_cache` — следующая волна видит записанное.
HYB_TTL = 1800.0


def drop_hyb_cache(root: str = "") -> None:
    """Снять обзор базы: перед новой партией он должен увидеть записанные карточки."""
    with _HYB_LOCK:
        if root:
            _HYB.pop(os.path.abspath(root), None)
        else:
            _HYB.clear()


def hybrid_rank(cwd: str, query: str, limit: int, skip: str = "",
                stubs: bool = True, appendable: bool = False) -> list:
    """[(имя, раздел, о чём)] — карточки, близкие запросу по словам И по смыслу.

    Слова ловят имя собственное, вектора — смысл. Порознь каждый способ промахивается
    по-своему: вектора не подняли карточку «ПериодыСтавки» по запросу «разработка
    таблицы ПериодыСтавки», и модель, не увидев её, завела вторую карточку про ту же
    таблицу.

    Замер на живой базе, сорок коротких запросов с именем предмета: чистые вектора
    довели предмет до списка 39 раз из 40, гибрид — 40 из 40. До починки шкалы
    (`ctx_pack.fuse`) гибрид давал те же 39, но терял ДРУГУЮ карточку — это и был
    признак, что складывались несравнимые величины, а не два взгляда на одно.
    """
    import ctx_pack as P
    sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
    import aurora_common as AC
    here = os.getcwd()
    try:
        os.chdir(cwd or here)
        cards = _hyb_cards(cwd or here, P)
        try:
            rr = AG.config().get("rerank") or {}
        except Exception:                                      # noqa: BLE001
            rr = {}
        return _pick(P.fuse(cards, query[:2000], limit=limit * 4, rerank=rr),
                     limit, skip, AC, stubs, appendable)
    except Exception:                                          # noqa: BLE001
        return []          # подсказка не обязана работать: без неё разбор идёт как прежде
    finally:
        os.chdir(here)


def _hyb_cards(root: str, P) -> dict:
    """Обзор базы для гибридной выборки. Собирается раз на прогон, освежается по TTL."""
    root = os.path.abspath(root)
    with _HYB_LOCK:
        got = _HYB.get(root)
        if not got or time.time() - got[0] > HYB_TTL:
            cards = P.load_cards()
            P.measure_rarity(cards)
            _HYB[root] = (time.time(), cards)
            return cards
        return got[1]


def _pick(ranked: list, limit: int, skip: str, AC, stubs: bool = True, appendable: bool = False) -> list:
    """Отобрать годных в кандидаты. → [(имя, раздел, о чём)].

    Заготовки здесь НУЖНЫ, хотя из ответа человеку они исключены. Это разные вопросы:
    «что показать в ответе» и «куда положить новое знание». Заготовка — имя, которое
    база уже застолбила, и на неё уже показывают ссылки; знание о том же предмете обязано
    лечь в неё, а не завести второе имя. Пока их отсюда выбрасывали, разбор заготовок не
    видел и заводил рядом новую карточку — а заготовка оставалась пустой навсегда, и
    ссылки на неё вели в никуда.

    В строке кандидата заготовка помечена: модель должна понимать, что содержания там
    нет, и решать по имени и по тем, кто на неё ссылается.

    `appendable` — кандидаты принимают знание (`into`): зеркало записи (`kb:record`) пересоздаётся из мастера в `Raw/`, дописанное
    в него пропало бы, а единица цитируемого документа, решение и вопрос закрыты (`aurora_common.is_closed_card`), поэтому в
    такой список они не входят. Для ссылок они годятся, как любая карточка.
    """
    out = []
    for weight, c in ranked:
        if weight <= 0 or len(out) >= limit:
            break
        rel = c.path.replace("\\", "/")
        # Архив и карты содержания — не кандидаты. `ctx_pack` их не отсеивает: паку они
        # не мешают, а тут слитая карточка снова предлагалась бы как живая.
        if "/_archive/" in rel or rel.split("/")[1:2] == ["MOC"]:
            continue
        if c.stem == skip:
            continue
        if appendable and AC.is_closed_card(c.fm, c.text, c.section):
            continue
        stub = AC.is_placeholder(c.fm, c.text)
        if stub and not stubs:
            continue
        section = AC.section_of(c.path)
        brief = (c.summary or "")[:CAND_SUMMARY]
        if stub:
            # Кто на неё ссылается — единственное, по чему видно, в каком смысле имя
            # застолбили. По ним модель и решает, то же это понятие или соседнее.
            refs = [m for m in AC.link_refs(c.text)][:6]
            brief = ("ЗАГОТОВКА: имя занято, знания нет"
                     + (" · ссылаются: " + ", ".join(refs) if refs else ""))
        out.append((c.stem, section, brief))
    return out


def candidates_for(cwd: str, cfg: dict, query: str, limit: int = CANDIDATES,
                   stubs: bool = True, appendable: bool = False) -> list:
    """[(имя, раздел, о чём)] — карточки базы, близкие к теме источника.

    Разбор идёт вслепую: модель видит текст источника и не видит базы. Встретив
    сущность, про которую карточка уже есть, она заводит вторую — под другим именем,
    потому что первое занято. На живом проекте так появились двенадцать карточек об
    одном процессе.

    Ищем той же гибридной выборкой, что отвечает в «Спросить»: слова ловят имя
    собственное, вектора — смысл. Нет индекса или сеть недоступна — выборка идёт по
    одним словам и список всё равно есть: подсказка улучшает разбор, но не является
    его условием.
    """
    return hybrid_rank(cwd, query, limit, stubs=stubs, appendable=appendable)


def links_block(rows: list) -> str:
    """Список карточек, на которые можно ссылаться, — для тезиса и связывания.

    Не `candidates_block`: тот написан для разбора источников и велит «вернуть `into`»,
    если секция про ту же сущность. Тезис получал его до 1.118.0 — и модель честно
    отвечала «into: <имя>» первой строкой тезиса.
    """
    if not rows:
        return ""
    return "КАРТОЧКИ БАЗЫ, НА КОТОРЫЕ МОЖНО ССЫЛАТЬСЯ:\n\n" + "\n".join(
        f"  {n}" + (f" — {b}" if b else "") for n, _sec, b in rows) + "\n\n"


def candidates_block(rows: list) -> str:
    """Блок для промпта. Пусто — блока нет вовсе: пустой список сбивает с толку."""
    if not rows:
        return ""
    lines = ["В БАЗЕ УЖЕ ЕСТЬ КАРТОЧКИ ПО БЛИЗКИМ ТЕМАМ:", ""]
    for name, section, brief in rows:
        lines.append(f"  {name}  [{section}]" + (f" — {brief}" if brief else ""))
    lines += [
        "",
        "Если секция говорит про ТУ ЖЕ САМУЮ сущность, что одна из них, — не заводи новую",
        "карточку. Верни `into` с её именем: движок допишет знание в неё, и оно окажется",
        "там, где его будут искать.",
        "",
        "«Та же сущность», а не «та же тема». Разные сущности — «Профиль абонента» и",
        "«Смена профиля абонента»: второе это процесс, а не объект. Одна сущность —",
        "«Профиль абонента» и «Профиль абонента при расторжении договора»: второе имя",
        "описывает тот же объект в частном случае, и знание о нём принадлежит первой",
        "карточке.",
        "",
        "Карточка, помеченная ЗАГОТОВКА, — это имя, которое база уже застолбила: на него",
        "ссылаются, а содержания в нём нет. Если твоя секция про ЭТО понятие, верни `into`",
        "с её именем — знание ляжет туда, куда уже ведут ссылки, и переписывать их не",
        "придётся. Проверить помогает список «ссылаются»: посмотри, в каком смысле имя",
        "упомянуто у них. Смысл другой — заводи свою карточку («Уплата НДС» рядом с",
        "заготовкой «НДС»), а заготовку не трогай.",
        "",
        "Сомневаешься — заводи новую: лишнюю карточку человек сольёт, а знание, дописанное",
        "не в ту, ищи потом по всей базе.",
        "",
    ]
    return "\n".join(lines)


FEED_RULE = """

ОСОБОЕ ПРАВИЛО ДЛЯ ЭТОГО ИСТОЧНИКА: это ЛЕНТА (новости, пресс-релизы).

Событие карточкой не становится. «Встреча делегации», «Назначен заместитель», «Принял
участие в совещании», «Поступления за месяц» — это хроника: завтра выйдет следующая
заметка, и карточка устареет, не успев пригодиться.

Карточку заводи ТОЛЬКО если заметка вводит ПРЕДМЕТ и говорит о нём по существу: новый
порядок, система, документ, орган, процедура, обязанность, срок. Тогда карточка
называется предметом, а не заголовком заметки: «Пилотный проект внедрения онлайн-касс»,
а не «1 июня стартует пилотный проект».

Если предмета нет и вся заметка — событие, верни пустой список карточек: `{"cards": []}`.
Это правильный ответ, а не отказ от работы."""


def source_is_feed(cwd: str, source: str) -> bool:
    """Помечен ли источник как лента. Отметку ставит зеркало при выгрузке."""
    path = os.path.join(cwd, source)
    if not os.path.isfile(path):
        return False
    try:
        with open(path, encoding="utf-8", errors="ignore") as f:
            head = f.read(8000)
    except OSError:
        return False
    # Шапку режет разбор (`\n---` в начале строки), а не подстрока `---`: заголовок страницы
    # «Новости --- архив» обрывал шапку, и отметка ленты терялась.
    from aurora_common import head_scalar, split_frontmatter
    head, _rest = split_frontmatter(head)
    return head is not None and (head_scalar(head, "feed") or "").lower() == "true"


# ------------------------------------------------------------------ правила шаблонов в запросах модели (CT-11)

# Выдержка из инструкции «Как определить тип карточки» для запросов разбора. Шаги — по важности: тип выбирают по
# шагу 2, спорные пары решает шаг 3; шаги 0 и 6 повторяют правила самого запроса разбора (задача — не сущность,
# одна сущность — одна карточка) и уходят первыми, когда выдержка не влезает в бюджет. Для инструкции кита рост
# запроса разбора вместе с перечнем разделов — около трёх с половиной тысяч знаков (предел плана — четыре); у инструкции
# проекта без заголовков шагов выдержка до `GUIDE_HEADLESS_CHARS`.
GUIDE_PROMPT_STEPS = (2, 3, 0, 6)
GUIDE_PROMPT_CHARS = 3600
GUIDE_HEADLESS_CHARS = 6000          # инструкция проекта без заголовков шагов — целиком, но не длиннее
TYPE_RULES_CHARS = 880               # правило 6 тезиса: с подписью не больше 960 знаков
DEFAULT_BUILD_SECTION = "Concepts"   # раздел, если модель его не назвала (как до реестра)
_RULES_CACHE: dict = {}


CARD_WRITING_TASKS = ("build", "distill", "extract", "relink", "twins", "tasks", "aliases", "clashes", "translit",
                      "conform", "decide")


def registry_gate(cwd: str = ".") -> str:
    """Причина, по которой карточки писать нельзя, или пустая строка. Шаблоны найдены, но ни один не принят: каждая запись
    будет отвергнута, и платные вызовы модели ушли бы впустую (очередь тезисов сожгли бы за ночь без единой записи)."""
    reg = CT.registry_for(cwd or ".")
    if reg.types or not reg.found_files:
        return ""
    why = "; ".join(reg.problems[:3]) or "паспорта шаблонов не приняты"
    return (f"шаблоны карточек найдены ({reg.found_files}), но ни один не принят: {why} — модель не зовётся, пока записывать "
            "нечем. `kb:cards --list` называет причину, `kit:update` вернёт шаблоны")


def build_sections(cwd: str = ".") -> list:
    """[(раздел, тип)] — куда разбор источников вправе класть карточки: включённые типы классов `entity` и `source`
    из реестра проекта, кроме тех, что ведёт только свой скрипт. Шаблонов нет ни в проекте, ни в ките — прежние восемь
    разделов (`card_types.LEGACY_SECTION_TYPE` без записей и спецификаций)."""
    reg = CT.registry_for(cwd or ".")
    types = [t for t in reg.allowed_for_build() if t.section]
    if types:
        order = {t: i for i, t in enumerate(CT.KIT_TYPE_ORDER)}
        types.sort(key=lambda t: (order.get(t.id, len(order)), t.id))
        return [(t.section, t.id) for t in types]
    skip = set(CT.UNMANAGED_SECTION_TYPES) | {"Decisions", "Questions", "MOC"}
    return [(sec, tid) for sec, tid in CT.LEGACY_SECTION_TYPE.items() if sec not in skip]


SECTION_LIST_CHARS = 1500            # перечень разделов в запросе: свой тип проекта не раздувает запрос без предела


def types_for_prompt(cwd: str = ".") -> str:
    """Значения поля `to` для запроса модели: «"Concepts" (concept), "Processes" (process), …» — из реестра проекта.
    Значение в кавычках: модель переписывает его целиком, без скобок. Выключенный тип в перечень не входит, свой тип
    проекта входит; перечень не длиннее `SECTION_LIST_CHARS` (допустимые разделы проверяет `check_cards` по полному
    списку)."""
    out, size = [], 0
    for sec, tid in build_sections(cwd):
        item = f'"{sec}" ({tid})'
        if size + len(item) + 2 > SECTION_LIST_CHARS:
            out.append("…")
            break
        out.append(item)
        size += len(item) + 2
    return ", ".join(out)


def guide_for_prompt(cwd: str = ".") -> str:
    """Выдержка из инструкции «Как определить тип карточки» (файл проекта, иначе кита): шаги 0, 2, 3, 6.

    В таблицах вычёркиваются строки типов, которых разбор не предлагает: выключенных, цитируемых документов, записей
    и карт. Шаги берутся по важности (`GUIDE_PROMPT_STEPS`), пока влезают в `GUIDE_PROMPT_CHARS`; в запросе они идут
    в исходном порядке. У инструкции проекта нет заголовков «## Шаг N.» — берётся весь текст, не длиннее
    `GUIDE_HEADLESS_CHARS`. Инструкции нет вовсе — пустая строка.
    """
    text = CT.guide_text(cwd or ".").strip()
    if not text:
        return ""
    marks = list(CT.GUIDE_STEP_RE.finditer(text))
    if not marks:
        return text[:GUIDE_HEADLESS_CHARS].rstrip()
    reg = CT.registry_for(cwd or ".")
    known, offered = set(reg.types), {t.id for t in reg.allowed_for_build()}
    steps = {}
    for i, m in enumerate(marks):
        stop = marks[i + 1].start() if i + 1 < len(marks) else len(text)
        nxt = CT.GUIDE_HEAD_RE.search(text, m.end())
        steps.setdefault(int(m.group(1)), text[m.start():min(stop, nxt.start()) if nxt else stop])

    def keep(line: str) -> bool:
        if not line.startswith("|"):
            return True
        ids = {x[5:] if x.startswith("akdb_") else x for x in re.findall(r"`([^`\n]+)`", line)} & known
        return ids <= offered

    picked, used = {}, 0
    for n in GUIDE_PROMPT_STEPS:
        body = steps.get(n)
        if not body:
            continue
        body = re.sub(r"\n{3,}", "\n\n", "\n".join(ln for ln in body.split("\n") if keep(ln))).strip()
        if used + len(body) + 2 > GUIDE_PROMPT_CHARS:
            break                        # менее важный шаг на место не влезшего более важного не берётся
        picked[n] = body
        used += len(body) + 2
    if not picked:                       # шаг 2 один длиннее бюджета: лучше его начало, чем ничего
        first = next((steps[n] for n in GUIDE_PROMPT_STEPS if steps.get(n)), "")
        return first.strip()[:GUIDE_PROMPT_CHARS].rstrip()
    return "\n\n".join(picked[n] for n in sorted(picked))


def guide_block(cwd: str = ".") -> str:
    """Блок инструкции для запроса разбора: пустая строка, если инструкции нет, иначе заголовок и выдержка."""
    got = guide_for_prompt(cwd)
    return ("\n\nИнструкция выбора раздела (раздел базы — это тип карточки, записанный папкой):\n\n" + got) if got else ""


def type_rules_for(cwd: str = ".", card_type: str = "") -> str:
    """Правила собственной части карточки типа `card_type` (блок AKDB:PROMPT шаблона) одним абзацем, не длиннее
    `TYPE_RULES_CHARS`. Типа нет в реестре, шаблон не читается — пустая строка."""
    reg = CT.registry_for(cwd or ".")
    if not card_type or reg.get(card_type) is None:
        return ""
    hit = _RULES_CACHE.get((id(reg), card_type))
    if hit is not None and hit[0] is reg:
        return hit[1]
    try:
        own = " ".join(CT.prompt_extract(card_type, reg, common=False).split())
    except OSError:
        own = ""
    if len(own) > TYPE_RULES_CHARS:
        cut = own[:TYPE_RULES_CHARS]
        own = cut[:cut.rfind(". ") + 1] if ". " in cut else cut.rstrip()
    if len(_RULES_CACHE) > 64:
        _RULES_CACHE.clear()
    _RULES_CACHE[(id(reg), card_type)] = (reg, own)
    return own


TYPE_RULES_LEAD = "\n6. Форма тезиса для типа этой карточки: "


def type_rules_line(cwd: str, card_type: str, lead: str = TYPE_RULES_LEAD) -> str:
    """Правило 6 для запроса тезиса: «\n6. Форма тезиса для типа этой карточки: …» или пустая строка. `lead` — подпись
    (в запросе пересборки правил 1–5 нет, и подпись без номера)."""
    rules = type_rules_for(cwd, card_type)
    return f"{lead}{rules}" if rules else ""


PROMPT_DATA_MARK = "\n\n@@ДАННЫЕ@@\n\n"


def prompt_messages(text: str, prefix: str = "") -> list:
    """Промпт → сообщения. Под флагом стабильная часть уходит в system, данные — в user.

    Prefix caching на шлюзе работает по началу запроса. Пока правила, шаблон и примеры
    стоят первыми и не меняются от вызова к вызову, они кешируются; источник, карточки и
    словарь проекта идут в user и кеш не ломают. Без флага поведение прежнее: одна
    реплика пользователя.
    """
    static, dynamic = "", text.strip()
    if PROMPT_DATA_MARK in text:
        before, after = text.split(PROMPT_DATA_MARK, 1)
        if os.environ.get("AURORA_AGENT_PREFIX_SPLIT") == "1":
            static, dynamic = before.strip(), after.strip()
        else:
            # Без флага промпт остаётся одной репликой, но служебная метка границы
            # модели не нужна: она — разметка движка, а не часть задания.
            dynamic = (before.strip() + "\n\n" + after.strip()).strip()
    user = (prefix + "\n" + dynamic).strip() if prefix else dynamic
    return ([{"role": "system", "content": static},
             {"role": "user", "content": user}] if static
            else [{"role": "user", "content": user}])


PROMPT_BUILD = """Ты разбираешь источник на карточки знаний.

Тело карточек переносит скрипт — писать текст не нужно. Реши ровно две вещи:
**где границы темы** и **как она называется**.

Правила, по которым тебя будут проверять:
- **карточка — это сущность, а не пересказ документа.** Про один объект говорят разные
  документы, и все они дописываются в ОДНУ карточку — она накапливает знание о нём. Пять
  карточек «Профиль абонента», «Профиль абонента (из ТЗ)», «Профиль в договоре» — это
  расколотое знание: ссылки разойдутся по копиям, правка ляжет в одну, остальные
  продолжат говорить прежнее;
- одна карточка — одна атомарная тема. Пересказ файла целиком карточкой не является;
- каждая секция попадает максимум в ОДНУ карточку. Две карточки из одних и тех же
  секций — это одно тело под двумя именами, разбор с таким пересечением отклоняется;
- "summary" — одна фраза о сути, а не пересказ заголовка. По ней карточку будут находить,
  не открывая: «Курс ЦБ берётся на дату подачи, а не на дату оплаты» годится,
  «Карточка про курс валют» — нет;
- имя карточки — то, что человек будет искать: суть темы, а не заголовок секции и не
  имя файла. Никаких «Часть 1», «Раздел 3», «Таблица 2». Номер страницы Confluence
  (цифры в имени файла или папки пути) именем не бывает; название страницы, если оно
  указано под источником, подсказывает предмет;
- имя пиши на языке источника и его буквами: транслит («Nachisleniya-KBK-OP» вместо
  «Начисления на КБК ОП») делает карточку недостижимой — в других карточках понятие
  названо кириллицей, и ссылка по нему не сойдётся;
- код документа в имя не тащи: «AC-3.4.2 Отправка начислений на КБК ОП» — это имя
  бумаги, а карточка называется «Отправка начислений на КБК ОП». Код останется в
  синонимах, и ссылка `[[AC-3.4.2]]` продолжит работать. Карточка знания — про объект,
  а не про документ, в котором объект описан;
- секции, которые знанием не являются (оглавление, история изменений, служебные
  таблицы, ссылки «см. рисунок»), просто не включай ни в одну карточку;
- **задача о выполнении работы — не сущность, но и не мусор.** «Разработать таблицу X»,
  «Протестировать форму Y», «Форкнуть репозиторий Z» — сущность здесь X, Y и Z, а не
  работа над ними. Отдельной карточкой такая задача выходит пересказом заголовка:
  «Разработка таблицы X — задача PRJ-000. В источнике прямо указано: разработка таблицы
  X». Знания в ней нет, и линтер честно назовёт её артефактом в базе знаний.
  Но сведения о задаче — её код, ссылка, что по предмету делается — полезны: по ним
  считается доверие и строится таблица связей. Поэтому они **дописываются в карточку
  предмета**: `into` с её именем, если предмет есть в списке выше. Предмета в базе нет —
  карточку делай про **предмет**: «Таблица X», а не «Разработка таблицы X»; если в задаче
  есть и описание предмета (как устроена таблица, какие поля, откуда данные), оно ложится
  в ту же карточку. Пустым (`empty`) такой источник не считается: терять привязку к
  задаче нельзя;
- раздел базы (`to`) — одно из значений: {section_list}. Раздел — это тип карточки,
  записанный папкой: выбирай его по существу и по инструкции ниже, придумывать раздел и
  подбирать «похожий» нельзя.{guide}

Ответь строго одним JSON-объектом, без пояснений вокруг:

{{"cards": [{{"title": "<имя>", "sections": "1,3-5", "to": "<раздел>",
             "summary": "<одна фраза: что человек узнает из этой карточки>"}}]}}

Карточка, которая уже есть в базе (см. список выше), записывается иначе — без имени,
раздела и summary: у неё они свои, и переписывать их незачем.

{{"cards": [{{"into": "<имя существующей карточки>", "sections": "3-5"}}]}}

Оба вида можно смешивать в одном ответе: часть секций дописывается в существующие
карточки, часть образует новые.

Отмечать источник пустым можно ТОЛЬКО если в секциях действительно нет знания:
пустая страница, одно оглавление, только служебная информация. Текст секций показан
не целиком — обрыв на «…» это не отсутствие содержимого, а показ по первым символам.
Если тема видна — собирай карточку.

{{"empty": "<почему знания не вышло, одна фраза>"}}

@@ДАННЫЕ@@

Источник: {source}
Ниже — его секции (номер, заголовок, размер, начало текста):

{sections}"""

PROMPT_NO_SECTIONS = """Ты решаешь судьбу источника, у которого нет структуры.

Источник: {source}
Его текст целиком (или начало, если он длинный):

{text}

Заголовков и секций в нём движок не нашёл, поэтому нарезать его на карточки нельзя.
Ответь на один вопрос: есть ли здесь знание, ради которого стоит завести карточку?

Знанием НЕ является: страница-оглавление со ссылками, пустая заготовка, служебная
шапка без содержимого, «страница в разработке», один заголовок без текста.

Знание ЕСТЬ, если в тексте описан факт, правило, процедура, определение или данные —
даже коротко.

Ответь строго одним JSON-объектом:

{{"empty": "<почему знания нет, одна фраза>"}}
или
{{"keep": "<что за знание здесь есть, одна фраза>"}}"""

PROMPT_BUILD_CRITIC = """Ты проверяешь разбор источника на карточки ДО записи в базу.

Источник: {source}
Секции:
{sections}

Предложенный разбор:
{proposal}

Ты проверяешь ТОЛЬКО границы тем, имена и то, куда знание кладут:

1. Нет ли карточки, которая просто пересказывает файл целиком (все секции в одной
   карточке при разных темах — это она).
2. Осмысленны ли имена: по имени должно быть понятно, какое знание внутри. Не годятся
   имена, не называющие предмет: «Таблица 1», «Раздел 2», «Приложение», «Часть 3», а
   также имя файла в его файловом виде — с расширением, датой выгрузки, версией,
   подчёркиваниями вместо пробелов («Otchet_v2_2026-08-final.docx»), и номер страницы
   Confluence («123456», «page_123456»).

   СОВПАДЕНИЕ С НАЗВАНИЕМ СТРАНИЦЫ — НЕ ПОВОД ОТКЛОНИТЬ. В зеркале Confluence имя файла
   обычно и есть заголовок страницы (у глубокой ветки — её номер, название тогда указано
   под источником), а заголовок обычно и называет предмет: «Варианты
   расписания запуска алгоритмов» — хорошее имя карточки, хотя файл называется так же.
   Спрашивай себя не «похоже ли на имя файла», а «понятно ли по имени, о чём карточка».
3. Подходит ли раздел базы каждой карточке.
4. **Не заводится ли новое имя под сущность, которая в базе уже есть.** Список
   существующих карточек показан выше; запись `{{"into": "<имя>"}}` означает «дописать
   в неё». Новая карточка под тем же объектом — это расколотое знание: ссылки разойдутся
   по копиям, правка ляжет в одну, остальные продолжат говорить прежнее.
   Отклоняй, если имя новой карточки называет ТОТ ЖЕ объект, что карточка из списка.
   Не отклоняй, если объекты разные: «Профиль абонента» и «Смена профиля» — разное.
5. **Не дописывают ли знание в чужую карточку.** `into` на карточку про другой объект
   хуже лишнего имени: знание уедет туда, где его не найдут, и смешается с чужим.

Чего проверять НЕ надо, и за что отклонять нельзя:

- служебный текст ВНУТРИ секции — история изменений, метаданные страницы, инструкции по
  правке, «см. рисунок ниже». Секции переносятся целиком и дословно, вырезать куски из
  тела на этом шаге нельзя, а шаблон страницы движок уже спрятал из превью. Отклонять
  из-за этого — значит требовать невозможного, источник просто останется неразобранным;
- стиль, формулировки и полнота текста: тело не пишется, оно переносится;
- секции, целиком служебные, уже отсеяны движком до тебя.

Ответь строго JSON: {{"ok": true}} или {{"ok": false, "why": "<что не так, одна фраза>"}}"""


PROMPT_BUILD_CRITIC_SPLIT = """Ты проверяешь разбор источника на карточки ДО записи в базу.

Ты проверяешь ТОЛЬКО границы тем, имена и то, куда знание кладут:

1. Нет ли карточки, которая просто пересказывает файл целиком (все секции в одной
   карточке при разных темах — это она).
2. Осмысленны ли имена: по имени должно быть понятно, какое знание внутри. Не годятся
   имена, не называющие предмет: «Таблица 1», «Раздел 2», «Приложение», «Часть 3», а
   также имя файла в его файловом виде — с расширением, датой выгрузки, версией,
   подчёркиваниями вместо пробелов («Otchet_v2_2026-08-final.docx»), и номер страницы
   Confluence («123456», «page_123456»).

   СОВПАДЕНИЕ С НАЗВАНИЕМ СТРАНИЦЫ — НЕ ПОВОД ОТКЛОНИТЬ. В зеркале Confluence имя файла
   обычно и есть заголовок страницы (у глубокой ветки — её номер, название тогда указано
   под источником), а заголовок обычно и называет предмет: «Варианты
   расписания запуска алгоритмов» — хорошее имя карточки, хотя файл называется так же.
   Спрашивай себя не «похоже ли на имя файла», а «понятно ли по имени, о чём карточка».
3. Подходит ли раздел базы каждой карточке.
4. **Не заводится ли новое имя под сущность, которая в базе уже есть.** Список
   существующих карточек — в блоке данных ниже; запись `{{"into": "<имя>"}}` означает
   «дописать в неё». Новая карточка под тем же объектом — это расколотое знание: ссылки
   разойдутся по копиям, правка ляжет в одну, остальные продолжат говорить прежнее.
   Отклоняй, если имя новой карточки называет ТОТ ЖЕ объект, что карточка из списка.
   Не отклоняй, если объекты разные: «Профиль абонента» и «Смена профиля» — разное.
5. **Не дописывают ли знание в чужую карточку.** `into` на карточку про другой объект
   хуже лишнего имени: знание уедет туда, где его не найдут, и смешается с чужим.

Чего проверять НЕ надо, и за что отклонять нельзя:

- служебный текст ВНУТРИ секции — история изменений, метаданные страницы, инструкции по
  правке, «см. рисунок ниже». Секции переносятся целиком и дословно, вырезать куски из
  тела на этом шаге нельзя, а шаблон страницы движок уже спрятал из превью. Отклонять
  из-за этого — значит требовать невозможного, источник просто останется неразобранным;
- стиль, формулировки и полнота текста: тело не пишется, оно переносится;
- секции, целиком служебные, уже отсеяны движком до тебя.

Ответь строго JSON: {{"ok": true}} или {{"ok": false, "why": "<что не так, одна фраза>"}}

@@ДАННЫЕ@@

Источник: {source}
Секции:
{sections}

Предложенный разбор:
{proposal}"""


# Секции, которые знанием не являются никогда: так устроен экспорт Confluence. Обе
# модели спорили о них каждый второй источник — worker включал, критик отклонял. Спор
# о постоянном списке — работа для кода, а не для двух моделей.
#
# Заголовок сравнивается ЦЕЛИКОМ. До 1.145.0 хватало куска слова — «истори», «инструкц»,
# «комментари», — и служебными становились сущности и документы: «Core_История версии
# заявки», «ER_AS_История импорта», 67 секций «Уникальный идентификатор и историчность»,
# «Основной сценарий №3. Работа с комментарием», документ заказчика «Инструкция:
# подписание заявки с МЧД». На PRJ-C так выпало 235 секций из 133 файлов, и модель честно
# выносила «знания нет» о тексте, которого не видела.
SERVICE_SECTION = re.compile(
    r"(история изменени[йя]( страницы| документа)?|история версий|история правок|"
    r"журнал изменений|changelog|change log|версии страницы|оглавление|содержание|"
    r"мета-?данные( страницы)?|комментарии|правила ведения( страницы)?|"
    r"как заполнять( страницу| шаблон)?|инструкция по заполнению)")


PROMPT_TEMPLATE_KINDS = """Ниже — абзацы и строки, которые дословно повторяются на десятках страниц
вики проекта.

Часть из них — служебный текст шаблона страницы: инструкции авторам («Указать название
страницы…», «При правках… писать комментарий»), незаполненные подсказки («(Опционально)
Вставить ссылку…»), метаданные правки страницы (автор, дата, номер версии, «Создание
страницы»), пустые заготовки таблиц. Другая часть — знание о системе, честно повторённое в
нескольких документах: правило, формат, требование, описание поля.

Для каждого номера реши: служебный это текст или знание. Сомневаешься — знание: спрятать
знание от автора тезиса хуже, чем показать ему лишний абзац.

{items}

Ответь строго JSON: {{"service": [номера служебных]}}"""

TEMPLATE_KINDS = os.path.join(".aurora", "cache", "template_kinds.json")
_SERVICE_BLOCKS: dict = {}


def service_template(cfg: dict, cwd: str, call=None) -> dict:
    """{абзац: канон} — повторы шаблона, которые модель признала служебным текстом.

    Повтор бывает инструкцией авторам и бывает знанием: «Отчёт состоит из ячеек, значения
    которых заполняются статическим и динамическим текстом» стоит в 34 постановках PRJ-A и
    есть правило. Раскадровка прячет от модели любой повтор — иначе он тянет знание сорока
    страниц в одну карточку. Автор тезиса видит всё, кроме служебного: спрятать от него
    знание значит написать тезис без сути. Различает смысл, поэтому решает модель — один
    раз на абзац, ответ хранится в кэше проекта.
    """
    import json
    from aurora_common import template_blocks
    blocks = template_blocks(cwd)
    path = os.path.join(cwd, TEMPLATE_KINDS)
    try:
        kinds = json.load(open(path, encoding="utf-8"))
    except (OSError, ValueError):
        kinds = {}
    todo = [p for p in blocks if p not in kinds]
    call = call or AG.call_role
    for i in range(0, len(todo), 60):
        part = todo[i:i + 60]
        items = "\n".join(f"{n}. {p[:300]}" for n, p in enumerate(part, 1))
        r = call(cfg, "worker", [{"role": "user", "content":
                                  PROMPT_TEMPLATE_KINDS.format(items=items)}],
                 deadline=time.time() + AG.call_budget(cfg, "worker"))
        if not r.get("ok"):
            break                       # без ответа ничего не записываем: спросим снова
        ans = parse_json(r.get("text") or "") or {}
        service = {int(n) for n in ans.get("service") or [] if str(n).isdigit()}
        for n, p in enumerate(part, 1):
            kinds[p] = "service" if n in service else "knowledge"
    if todo:
        try:
            os.makedirs(os.path.dirname(path), exist_ok=True)
            json.dump(kinds, open(path, "w", encoding="utf-8"), ensure_ascii=False)
        except OSError:
            pass
    return {p: c for p, c in blocks.items() if kinds.get(p) == "service"}


def hide_quotes_template(quotes: str, sources: list, root: str,
                         blocks: dict | None = None) -> str:
    """Раздел дословного текста без шаблона страницы — по блокам своих источников.

    Каждый блок подписан путём источника; канон абзаца — свой у каждого, и блок
    канонического источника свой абзац сохраняет. Безымянный блок первого разбора —
    текст первого источника карточки.
    """
    import build_plan as BP
    from aurora_common import hide_template, template_blocks
    blocks = template_blocks(root) if blocks is None else blocks
    if not blocks or not (quotes or "").strip():
        return quotes or ""
    marks = list(BP.BLOCK_MARK_RE.finditer(quotes))
    first = (sources or [""])[0]
    if not marks:
        return hide_template(quotes, first, root, blocks)
    out = [hide_template(quotes[:marks[0].start()], first, root, blocks)]
    for i, m in enumerate(marks):
        end = marks[i + 1].start() if i + 1 < len(marks) else len(quotes)
        key = m.group(1).strip()
        own = first if key == BP.FIRST_PARSE else key
        out.append(m.group(0) + "\n\n" + hide_template(quotes[m.end():end], own, root,
                                                         blocks).strip("\n") + "\n\n")
    return "".join(out)


def is_service_section(title: str) -> bool:
    low = re.sub(r"^[\s#*\d.)]+|[\s:.*]+$", "", (title or "").strip().lower())
    return bool(SERVICE_SECTION.fullmatch(low))


def section_set(spec: str) -> set:
    """«1,3-5» → {1,3,4,5}. Мусор молча пропускаем: его поймает проверка на пустоту."""
    out = set()
    for part in str(spec).replace(" ", "").split(","):
        if "-" in part:
            a, _, b = part.partition("-")
            if a.isdigit() and b.isdigit():
                out.update(range(int(a), int(b) + 1))
        elif part.isdigit():
            out.add(int(part))
    return out


def critic_cards(cards: list, critic_new: bool = False) -> list:
    """Что показывать критику. `--critic-new` — только новые карточки.

    Предмет критика — имя и нарезка НОВОЙ сущности. Дописывание в существующую
    карточку (`into`) проверяет арифметика: карточка есть, секции в источнике есть,
    а текст дописывается дословно. Обновление зрелой базы перестаёт платить вторым
    вызовом на каждый источник, где знание легло в уже известную карточку.
    Без флага возвращаются все карточки — прежнее поведение `--critic`.
    """
    if not critic_new:
        return cards
    return [c for c in cards if not str(c.get("into") or "").strip()]


def check_cards(cards: list, sections: list, allowed=None) -> str:
    """Проверить разбор арифметикой, а не мнением модели. → причина отказа или пусто.

    `allowed` — разделы, куда разбор вправе класть карточки (`build_sections`): новая карточка в другом разделе —
    отказ с перечнем допустимых, «похожий» раздел за модель не подбирается. Без `allowed` раздел не проверяется.

    Первый живой прогон собрал две карточки из одних и тех же секций 3,4: разные имена,
    дословно одинаковое тело. Критик этого не заметил — и не должен был: пересечение
    множеств проверяется счётом, спрашивать об этом модель незачем.
    """
    known = {n for n, _t, _s, _p in sections}
    service = {n: title for n, title, _s, _p in sections if is_service_section(title)}
    seen: dict = {}
    for c in cards:
        name = c.get("title") or c.get("into") or "—"
        if c.get("into") and c.get("title"):
            return (f"у карточки «{name}» указаны сразу `into` и `title`: либо знание "
                    "дописывается в существующую, либо заводится новая")
        if allowed is not None and not c.get("into"):
            to = str(c.get("to") or "").strip() or DEFAULT_BUILD_SECTION
            if to not in allowed:
                return (f"карточка «{name}»: раздела «{to}» нет среди допустимых ({', '.join(sorted(allowed))}) — "
                        "укажи в `to` один из них: придумывать раздел и подбирать «похожий» нельзя")
        nums = section_set(c.get("sections", ""))
        if not nums:
            return f"у карточки «{name}» не разобраны номера секций"
        unknown = nums - known
        if unknown:
            return (f"карточка «{name}» ссылается на секции, которых нет: "
                    + ", ".join(str(n) for n in sorted(unknown)))
        hit = sorted(nums & set(service))
        if hit:
            return (f"в карточку «{name}» попала служебная секция "
                    f"{hit[0]} «{service[hit[0]]}» — это не знание")
        for n in nums:
            if n in seen:
                return (f"секция {n} попала и в «{seen[n]}», и в «{name}» — "
                        "это две карточки с одним телом, а не две темы")
            seen[n] = name
    return ""


def id_named_card(cards: list, source: str, cwd: str) -> str:
    """Карточка названа номером страницы Confluence → причина отказа или пусто. Проверка арифметикой, не мнением.

    У источника с названием страницы в шапке номер именем быть не может: замечание называет страницу, и вторая
    попытка идёт с подсказкой. Дописываемая (`into`) карточка уже названа в базе — её имя не проверяется."""
    import build_plan as BP
    for c in cards:
        name = str(c.get("title") or "").strip()
        if c.get("into") or not BP.named_by_page_id(name, source, cwd):
            continue
        title = BP.page_title_of(BP.owner_page(source, cwd), cwd)
        return (f"карточка «{name}» названа номером страницы Confluence — это не имя сущности"
                + (f"; страница называется «{title}», назови карточку по предмету темы" if title
                   else "; назови карточку по предмету темы"))
    return ""


def merge_same_target(cards: list) -> list:
    """Склеить записи плана, ведущие в одну карточку, в одну — с общим списком секций.

    Блок источника в карточке один: повторная запись того же источника заменяет его
    (`build_plan.own_block`). Модель же вправе разложить одну карточку на две записи —
    «секции 1,2» и «секция 5». Двумя вызовами вторая запись заменила бы первую, и
    секции 1–2 пропали бы из карточки. Одним — обе на месте.
    """
    out: list = []
    seen: dict = {}
    for c in cards:
        name = str(c.get("into") or c.get("title") or "").strip()
        key = fold(name) if name else ""
        if key and key in seen:
            first = out[seen[key]]
            nums = sorted(section_set(first.get("sections", "")) | section_set(c.get("sections", "")))
            first["sections"] = ",".join(str(n) for n in nums)
            continue
        if key:
            seen[key] = len(out)
        out.append(dict(c))
    return out


def solve_source(cfg: dict, cwd: str, group: str, source: str, apply: bool,
                 use_critic: bool, call=None, deadline: float | None = None,
                 step_end: float = 0.0, critic_new: bool = False) -> dict:
    """Разобрать один источник на карточки. → шаг для отчёта."""
    call = call or AG.call_role
    from aurora_common import is_meeting
    if is_meeting(source):
        return solve_meeting(cfg, cwd, group, source, apply, call, step_end)
    step = {"alias": source.rsplit("/", 1)[-1], "source": source, "group": group,
            "status": "", "note": "", "backends": [], "degraded": False}
    sections = read_sections(cwd, source)
    if not sections:
        # Нарезать нечего, но и отдавать всё человеку неверно: в живом плане такими
        # оказались сотни страниц-оглавлений Confluence — ссылка и заголовок, знания нет.
        # Единственный вопрос, который тут стоит: есть ли здесь знание вообще. Написать
        # карточку чтением агент не может — тела карточек он не пишет.
        return judge_empty(cfg, cwd, source, step, apply, use_critic, call, deadline)
    from aurora_common import TEMPLATE_ONLY
    listing = "\n".join(
        f"  {n}. {title} ({size} симв.)"
        + ("  ← СЛУЖЕБНАЯ, не включай в карточки"
           if is_service_section(title) or prev.startswith(TEMPLATE_ONLY) else "")
        + f"\n     {prev}"
        for n, title, size, prev in sections)

    # Кандидаты из базы — впереди всего: модель должна увидеть, что карточка про эту
    # сущность уже есть, ДО того как начнёт придумывать ей имя.
    # Лента новостей разбирается по строгому правилу: заметка о событии сущностью не
    # является. Признак ставит зеркало (`feed: true` в шапке источника) — по разделу,
    # который назвал человек, а не по нашей догадке о содержании.
    feed_rule = FEED_RULE if source_is_feed(cwd, source) else ""
    cands = candidates_block(candidates_for(cwd, cfg, listing, appendable=True))
    # Название страницы-владельца под именем источника: у расшифровки вложения и у страницы глубокой ветки
    # в пути только номер, и без подсказки сущность называли по нему.
    import build_plan as BP
    shown = source + BP.page_note(source, cwd)
    prompt = with_terms(PROMPT_BUILD.format(source=shown, sections=listing,
                                            section_list=types_for_prompt(cwd),
                                            guide=guide_block(cwd)), listing, cwd)
    messages = prompt_messages(prompt, prefix=cands + feed_rule)
    attempt, note_back = 0, ""
    while True:
        attempt += 1
        msgs = [dict(m) for m in messages]
        msgs[-1]["content"] += note_back
        r = call(cfg, "worker", msgs,
                 deadline=deadline, output_model="BuildPlan")
        if not r["ok"]:
            fail_step(step, model_fail_note(r), r, key="note")
            return step
        step["backends"].append((r["backend"], r["model"]))
        step["tps"] = r.get("tps") or step.get("tps") or 0
        step["degraded"] = step["degraded"] or r["backend"] != 1
        plan, shape_why = checked_json(r["text"], "BuildPlan")
        if not plan or not (plan.get("cards") or plan.get("empty")):
            # Неразобранный ответ — не приговор источнику: модель чаще всего завернула JSON
            # в рассуждение. Переспрашиваем один раз, прямо назвав, что не так. И кладём в
            # отчёт начало ответа: без него сбой нельзя разобрать — ни человеку, ни нам.
            if attempt < 2:
                note_back = ("\n\nПРОШЛЫЙ ОТВЕТ НЕ ПРОШЁЛ ФОРМУ: "
                             + (shape_why or "нужен ровно один JSON-объект по схеме выше")
                             + ". Без рассуждений, пояснений и текста вокруг.")
                continue
            sample = re.sub(r"\s+", " ", r["text"] or "").strip()[:160]
            fail_step(step, r=r, key="note",
                      why=(shape_why or "ответ модели не разобран как JSON")
                        + (f" · начало ответа: «{sample}»" if sample else " · ответ пуст"))
            step["content_fail"] = True
            return step
        if plan.get("empty") and not plan.get("cards"):
            break
        # Карточка названа либо именем новой (`title`), либо именем существующей, в
        # которую знание дописывается (`into`). Фильтр, требовавший `title`, молча
        # выбрасывал вторые — и источник, про который модель сказала «это уже есть в
        # карточке N», объявлялся сбойным. На живой пересборке так упала целая партия:
        # индекс собрался, модель начала отвечать `into`, и приняли это за пустой ответ.
        # Ответ модели — данные, а не код: `cards` бывает строкой, словом или списком строк.
        named = [c for c in (plan["cards"] if isinstance(plan["cards"], list) else [])
                 if isinstance(c, dict)]
        cards = [c for c in named
                 if (c.get("title") or c.get("into")) and c.get("sections")]
        if not cards:
            fail_step(step, "карточки предложены без имени или секций", r, key="note")
            step["content_fail"] = True
            return step
        why, from_check = check_cards(cards, sections, {sec for sec, _tid in build_sections(cwd)}), True
        if not why:
            why = id_named_card(cards, source, cwd)
        if not why and use_critic:
            from_check = False
            # Дописывание в существующую карточку (`into`) критик не судит: его предмет —
            # имя и нарезка НОВОЙ сущности, а целью дописывания уже занимается
            # арифметика (карточка существует, секции в источнике есть). Так обновление
            # зрелой базы перестаёт платить вторым вызовом на каждый источник, где
            # знание легло в уже известную карточку. `--critic` (без `--critic-new`)
            # оставляет прежнее поведение для тех, кому нужен полный контроль.
            target = critic_cards(cards, critic_new)
            if target:
                template = (PROMPT_BUILD_CRITIC_SPLIT
                            if os.environ.get("AURORA_AGENT_PREFIX_SPLIT") == "1"
                            else PROMPT_BUILD_CRITIC)
                c = call(cfg, "critic", prompt_messages(template.format(
                    source=shown, sections=listing,
                    proposal=json.dumps(target, ensure_ascii=False))), deadline=deadline,
                    output_model="CriticVerdict")
                if c["ok"]:
                    step["backends"].append((c["backend"], c["model"]))
                    step["degraded"] = step["degraded"] or c["backend"] != 1
                    v = checked_json(c["text"], "CriticVerdict")[0] or {}
                    if v.get("ok") is False:
                        why = v.get("why") or "критик не согласен"
        if not why:
            break
        # Замечание — это не приговор, а обратная связь: разбор бывает верным по сути и
        # неудачным по нарезке. Вторая попытка идёт с текстом замечания, третья не идёт:
        # если модель не услышала конкретное указание дважды, слушать её дальше незачем.
        if attempt >= 2:
            # Две попытки не сошлись — источник возвращается в план и берётся снова.
            # Здесь стоял обход: третья попытка шла без критика. Он лечил следствие:
            # критик отклонял имя, совпавшее с названием страницы, и это была ошибка
            # КРИТЕРИЯ, а не повод его глушить. Критерий исправлен (см. PROMPT_BUILD_CRITIC:
            # совпадение с названием страницы — не повод отклонить), а глушить проверку
            # нельзя: тогда любая её правота тоже перестанет что-либо значить.
            #
            # Если разбор всё же встал — это видно: цикл маршрута упирается в предел за
            # 12 оборотов и прямо говорит, какой источник не удалось отметить.
            # Спор исполнителя с критиком, который уже был о ЭТОМ тексте, повторяться не должен:
            # US-3.6.21 PRJ-C отклонялась одной и той же фразой в каждом обороте и в каждом
            # прогоне, а маршрут кончался застоем. Разбор, прошедший арифметику, принимается
            # на второй встрече, возражение критика остаётся в заметке шага. Отказ проверки
            # арифметикой не принимается никогда.
            if not from_check and critic_disputed_before(cwd, source):
                step["note"] = (f"критик возражал второй раз («{why[:160]}») — принят разбор, "
                                "прошедший проверку арифметикой")
                why = ""
                break
            step.update(status="отклонено проверкой" if from_check else "отклонено критиком",
                        note=why)
            step["content_fail"] = True
            return step
        note_back = ("\n\nПРЕДЫДУЩАЯ ПОПЫТКА ОТКЛОНЕНА. Замечание: " + why +
                     "\nИсправь именно это и ответь заново тем же JSON.")

    if plan.get("empty") and not plan.get("cards"):
        # «Пусто» про источник с секциями — то же необратимое решение, что и про источник
        # без структуры, и принимается той же дверью: таблицы, второе мнение, порог размера.
        # Ответ с `cards` и `empty` сразу считается разбором: карточки не выбрасываем.
        from aurora_common import hide_template
        try:
            whole = hide_template(
                (Path(cwd) / source).read_text(encoding="utf-8", errors="ignore"), source, cwd)
        except OSError:
            fail_step(step, "источник не читается", key="note")
            return step
        return accept_empty(cfg, cwd, source, whole, str(plan["empty"])[:200], step, apply,
                            use_critic, call, deadline, sectioned=True)

    made = []
    for card in merge_same_target(cards):
        # `into` — знание дописывается в существующую карточку: про одну сущность
        # говорят несколько документов, и все они копятся в ней. `title` — новая карточка.
        into_name = str(card.get("into") or "").strip()
        if into_name:
            args = ["--append", into_name, "--source", source,
                    "--sections", str(card["sections"])]
        else:
            args = ["--card", str(card["title"]), "--source", source,
                    "--by", used_model(step),
                    "--sections", str(card["sections"]),
                    "--to", str(card.get("to") or "Concepts")]
            if card.get("summary"):
                args += ["--summary", str(card["summary"])[:300]]
        if apply:
            args.append("--apply")
        res = run_build_plan(cwd, args)
        if res.get("refused"):
            fail_step(step, "команда отклонена: " + res["refused"], key="note")
            return step
        # Имя занято карточкой из ДРУГОГО источника. По правилам базы имя карточки — это
        # имя сущности; совпало имя — совпала сущность, и знание о ней копится в одной
        # карточке. Дописываем сами: модель уже назвала сущность, спрашивать её второй
        # раз незачем, а объявлять источник сбойным — терять разобранное. Ровно это и
        # случилось на первом же живом прогоне: отказ научился называть операцию, а
        # исполнить её было некому.
        if not res["ok"] and not into_name and "--append" in (res.get("out") or ""):
            step["note"] = (step["note"] + f"; «{card['title']}» дописана в существующую: "
                            "имя занято, значит сущность та же").strip("; ")
            args = ["--append", str(card["title"]), "--source", source,
                    "--sections", str(card["sections"])]
            if apply:
                args.append("--apply")
            res = run_build_plan(cwd, args)
            into_name = str(card["title"])
        if not res["ok"]:
            fail_step(step, key="note", why="карточка не собрана: "
                        + (res.get("why") or res["out"][:200]))
            if "нарушает шаблон" in (res.get("why") or "") + (res.get("out") or ""):
                step["content_fail"] = True      # шаблон отверг эту карточку — повтор даст то же, источник отложит план
            return step
        made.append(f"«{into_name}» ← дописаны секции {card['sections']}" if into_name
                    else f"«{card['title']}» ← секции {card['sections']} → "
                         f"{card.get('to') or 'Concepts'}")

    if apply:
        res = run_build_plan(cwd, ["--done", source, "--cards", str(len(made))])
        if not res["ok"]:
            # Отметка проверяется по базе: не поставилась — карточек в базе нет,
            # и считать источник разобранным нельзя.
            fail_step(step, key="note", why="отметка не поставлена: "
                        + (res.get("why") or res["out"][:200]))
            return step
    step.update(status="разобран" if apply else "разобрал бы", note="; ".join(made))
    return step


def solve_source_safe(cfg: dict, cwd: str, group: str, source: str, *args, **kw) -> dict:
    """`solve_source` с границей исключений: источник, на котором разбор упал, — шаг «сбой»
    (трассировка в `failures.jsonl`), а не конец прогона: ответ модели не той формы или
    нечитаемый файл не должны уносить ночной `--until-done` без отчёта и коммита."""
    try:
        return solve_source(cfg, cwd, group, source, *args, **kw)
    except BrokenPipeError:
        raise                       # труба панели закрыта: прогон брошен — это конец, а не сбой единицы
    except Exception as e:                                  # noqa: BLE001 — граница единицы работы
        step = crash_step(source, e, alias=source.rsplit("/", 1)[-1], source=source,
                          group=group, degraded=False)
        # Исключение от содержимого источника или кэшированного ответа повторяется на каждом обороте:
        # учитываем как сбой по содержанию (план отложит после двух). Сбой ввода-вывода — не про него.
        step["content_fail"] = not isinstance(e, OSError)
        return step


# Доля текста источника (по знакам абзацев из описи), которую обязаны покрыть принятые части
# планировщика, чтобы источник считался разобранным. Ниже — это не разбор, а один кусок
# из десятков абзацев: отметка «разобрано» убрала бы остальное из плана навсегда.
PLAN_COVER_MIN = 0.6


def plan_source(cfg: dict, cwd: str, source: str, whole: str, step: dict, apply: bool,
                call, deadline: float) -> int:
    """Источник без заголовков → карточки по границам планировщика. → сколько собрано."""
    # Номера абзацев — по СЫРОМУ файлу: так режет их и `build_plan --paras`, а `whole` уже без
    # шаблона страницы. Нумеруй по `whole` — и при шаблонном абзаце сверху планировщик назвал
    # бы «2» тот, что в файле третий, а карточка получила бы чужой текст. Шаблонные абзацы в
    # опись не попадают (модель их не видит), но номера под ними не сдвигаются.
    paras = None
    try:
        from aurora_common import hide_template, template_blocks
        raw = (Path(cwd) / source).read_text(encoding="utf-8", errors="ignore")
        blocks = template_blocks(cwd)
        paras = [p for p in re.split(r"\n\s*\n", raw) if p.strip()]
        rows, weight = [], {}
        for i, para in enumerate(paras, 1):
            seen = hide_template(para, source, cwd, blocks=blocks)
            if seen.strip():
                rows.append(f"  {i}. ({len(seen)} симв.) {' '.join(seen.split())[:90]}")
                weight[i] = len(seen)
        listing = "\n".join(rows)
        shown = len(rows)
    except OSError:
        listing, paras = outline(whole)
        shown = len(paras)
        weight = {i: max(1, len(str(p_))) for i, p_ in enumerate(paras, 1)}
    if shown < 4:
        return 0
    r = call(cfg, "planner", [{"role": "user", "content": PROMPT_PLAN_SOURCE.format(
        source=source, size=len(whole), outline=listing, section_list=types_for_prompt(cwd),
        guide=guide_block(cwd))}], deadline=deadline)
    if not r["ok"]:
        return 0
    step["backends"].append((r["backend"], r["model"]))
    rows = (parse_json(r["text"]) or {}).get("parts")
    if not isinstance(rows, list) or not rows:
        return 0
    made, used, lost, refused_by_engine = 0, set(), [], True
    for row in rows:
        try:
            a, b, name = int(row["from"]), int(row["to"]), str(row["title"]).strip()
        except (KeyError, TypeError, ValueError):
            continue
        if not name or a < 1 or b > len(paras) or a > b or any(n in used for n in range(a, b + 1)):
            continue
        used.update(range(a, b + 1))
        if not apply:
            made += 1
            continue
        # Раздел берём у планировщика. Прежде здесь стояло жёсткое «Concepts», и любой
        # источник без заголовков — алгоритм, справочник, словарь — ложился в понятия.
        # Раздел это тип, записанный папкой: свалка в одну папку и есть та самая
        # техническая ошибка перекодирования, которую потом ловит линтер.
        into = str(row.get("to_section") or "").strip() or "Concepts"
        res = run_command(cwd, "build_plan.py",
                          ["--card", name, "--source", source, "--paras", f"{a}-{b}",
                           "--to", into, "--apply"])
        if res["ok"]:
            made += 1
        else:
            lost.append(f"{name} (абзацы {a}-{b}): {fail_why(res)}")
            refused_by_engine = refused_by_engine and res.get("rc") is not None
    if lost:
        # Неудавшаяся запись — не «молча пропущено»: отметка «разобрано» убрала бы источник из
        # плана навсегда вместе с абзацами, которых в картотеке нет. Источник остаётся в плане
        # (записанные части при повторе заменяются блоком источника), а шаг — сбой с причиной.
        fail_step(step, f"записано карточек {made}, не записано {len(lost)}: " + "; ".join(lost)[:300],
                  subject=source, stage="запись")
        # Отказ движка (раздел вне схемы, абзацы вне источника) детерминирован ответом планировщика,
        # а тот лежит в кэше: повтор даст тот же отказ. Источник считаем сбоем по содержанию —
        # после двух подряд `build_plan --failed` отложит его, а не оставит в плане навсегда.
        # Срок и запуск (rc None) — не про источник: их откладывать нельзя.
        if refused_by_engine:
            step["content_fail"] = True
        return made
    # Охват: планировщик мог вернуть один маленький диапазон из десятков абзацев, а некорректные
    # и пересекающиеся строки отбрасываются молча. Отметка «разобрано» убрала бы остальное из плана
    # навсегда — поэтому при малом охвате источник остаётся в плане, а шаг — сбой по содержанию.
    total_w = sum(weight.values())
    cover = (sum(w for i, w in weight.items() if i in used) / total_w) if total_w else 1.0
    if made and cover < PLAN_COVER_MIN:
        fail_step(step, f"охват {round(cover * 100)} % текста: планировщик назвал границы не для "
                        f"всего источника (нужно от {round(PLAN_COVER_MIN * 100)} %) — "
                        "отметка «разобрано» не ставится", subject=source, stage="охват")
        step["content_fail"] = True
        return made
    if made and apply:
        run_command(cwd, "build_plan.py", ["--done", source])
    return made


MEETING_WINDOW = 14000     # знаков живой речи в одном окне планировщика
MEETING_THREADS = 4        # окон одной встречи в работе одновременно

PROMPT_MEETING = """Ты планировщик. Перед тобой часть {part} из {parts} стенограммы встречи
«{source}» (встреча {when}). Реплики пронумерованы; вернуть нужно только номера — текст
перенесёт движок дословно.

{candidates}
{turns}

Найди в этой части знание по предмету проекта: решения, факты о процессах, системах и
данных, требования, ответы на вопросы. Верни JSON:
{{"parts": [{{"title": "Название карточки", "from": 12, "to": 18, "to_section": "<раздел>"}},
            {{"into": "Имя существующей карточки", "from": 30, "to": 34}}]}}

Правила:
• карточка — одно понятие, правило или сущность; название — то, как его будут искать,
  на языке встречи и его буквами;
• речь о сущности, карточка которой есть в списке выше, — `into` с её именем вместо
  `title`: знание о ней копится в одной карточке;
• границы — номера реплик этой части, не пересекаются; тема может занимать много реплик;
• раздел (`to_section`) — одно из значений: {section_list}; выбирай по инструкции ниже;
• приветствия, организационное («слышно?», «переключите экран»), шутки и рассуждения
  вслух — не знание, их не бери;
• знания нет — верни {{"parts": []}}.{guide}"""


def num_ranges(nums) -> str:
    """{1,2,3,7,8} → «1-3,7-8»: границы реплик для `build_plan --paras`."""
    out, run = [], []
    for n in sorted(set(nums)):
        if run and n == run[-1] + 1:
            run.append(n)
            continue
        if run:
            out.append(f"{run[0]}-{run[-1]}" if len(run) > 1 else str(run[0]))
        run = [n]
    if run:
        out.append(f"{run[0]}-{run[-1]}" if len(run) > 1 else str(run[0]))
    return ",".join(out)


def solve_meeting(cfg: dict, cwd: str, group: str, source: str, apply: bool,
                  call=None, step_end: float = 0.0) -> dict:
    """Разобрать стенограмму встречи на карточки. → шаг для отчёта.

    До 1.130.0 стенограммы в разбор не шли вовсе: знание, сказанное только на встречах,
    в базу не попадало (PRJ-B — 16 стенограмм). Общий путь для источника без заголовков
    не годится: запись экрана — строка на фразу без пустых строк, а опись по первым словам
    реплик темы разговора не показывает. Поэтому стенограмма делится на реплики
    (`meeting_turns`), планировщик читает её окнами живого текста и называет темы номерами
    реплик, а текст переносит движок дословно. Записи в одну карточку склеиваются по всей
    встрече: блок источника в карточке один. Пометку «из встречи» ставит движок.
    """
    from aurora_common import meeting_label, meeting_turns
    from concurrent.futures import ThreadPoolExecutor
    call = call or AG.call_role
    step = {"alias": source.rsplit("/", 1)[-1], "source": source, "group": group,
            "status": "", "note": "", "backends": [], "degraded": False}
    try:
        raw = (Path(cwd) / source).read_text(encoding="utf-8", errors="ignore")
    except OSError:
        fail_step(step, "стенограмма не читается", key="note")
        return step
    turns = meeting_turns(raw)
    when = meeting_label(source)
    windows, start, size = [], 0, 0
    for i, t in enumerate(turns):
        if size and size + len(t) > MEETING_WINDOW:
            windows.append((start, i))
            start, size = i, 0
        size += len(t)
    if turns:
        windows.append((start, len(turns)))

    def plan(k_win):
        k, (a, b) = k_win
        # Окно, начатое после конца бюджета шага, дорабатывало бы за его пределами: встреча
        # в 10 окон шла 21 минуту при бюджете 20, и оракул разбора видел расхождение
        # «движок засчитал 4, агент объявил 3» (PRJ-B 25.09.2026). Не успеваем — встреча
        # целиком уходит в следующий оборот, ничего не записав.
        if step_end and time.time() >= step_end:
            return {"ok": False, "late": True}, []
        text = "\n\n".join(f"[{n}] {turns[n - 1]}" for n in range(a + 1, b + 1))
        cands = candidates_block(candidates_for(cwd, cfg, text[:4000], appendable=True))
        r = call(cfg, "planner", [{"role": "user", "content": with_terms(PROMPT_MEETING.format(
            part=k + 1, parts=len(windows), source=source, when=when, candidates=cands,
            turns=text, section_list=types_for_prompt(cwd), guide=guide_block(cwd)), text, cwd)}], deadline=min(step_end or float("inf"),
                                                    time.time() + AG.call_budget(cfg, "planner")))
        rows = []
        if r["ok"]:
            for row in (parse_json(r["text"]) or {}).get("parts") or []:
                try:
                    lo, hi = int(row["from"]), int(row["to"])
                except (KeyError, TypeError, ValueError):
                    continue
                if a + 1 <= lo <= hi <= b:
                    rows.append({"title": str(row.get("title") or "").strip(),
                                 "into": str(row.get("into") or "").strip(),
                                 "to": str(row.get("to_section") or "Concepts").strip(),
                                 "sections": f"{lo}-{hi}"})
        return r, rows

    with ThreadPoolExecutor(max_workers=max(1, min(MEETING_THREADS, len(windows)))) as pool:
        done = list(pool.map(plan, list(enumerate(windows))))
    failed = [r for r, _rows in done if not r["ok"]]
    for r, _rows in done:
        if r["ok"]:
            step["backends"].append((r["backend"], r["model"]))
    if any(r.get("late") for r in failed):
        step.update(status="стоп", note=f"встреча {when}: бюджет шага кончился на окне — "
                    "вернётся следующим оборотом целиком")
        return step
    if failed:
        # Часть встречи не прочитана — отмечать её разобранной нельзя: недочитанное
        # выпало бы из плана навсегда. Источник вернётся в следующем обороте.
        fail_step(step, r=failed[0], key="note", why=f"окон встречи не прочитано: {len(failed)} из "
                    f"{len(windows)} — " + model_fail_note(failed[0]))
        return step
    cards = [dict(row, title=row["title"] if not row["into"] else "")
             for _r, rows in done for row in rows if row["title"] or row["into"]]
    made, lost = [], []
    for card in merge_same_target(cards):
        spec = num_ranges(section_set(card["sections"]))
        into = card.get("into") or ""
        args = (["--append", into, "--source", source, "--paras", spec] if into else
                ["--card", card["title"], "--source", source, "--paras", spec,
                 "--to", card.get("to") or "Concepts", "--by", used_model(step)])
        if apply:
            args.append("--apply")
        res = run_build_plan(cwd, args)
        if not res["ok"] and not into and "--append" in (res.get("out") or ""):
            args = ["--append", card["title"], "--source", source, "--paras", spec] \
                + (["--apply"] if apply else [])
            res = run_build_plan(cwd, args)
            into = card["title"]
        if res["ok"]:
            made.append(f"«{into or card['title']}» ← реплики {spec}")
        else:
            lost.append(f"«{into or card['title']}»: " + (res.get("why") or res["out"][:120]))
    if lost:
        # Карточка не записана — отмечать встречу разобранной нельзя: её куски выпали бы из
        # плана навсегда. Записанное остаётся (блок источника при повторе заменяется), а
        # встреча вернётся следующим оборотом целиком.
        fail_step(step, key="note", why=f"встреча {when}: не записано карточек {len(lost)} — "
                    + "; ".join(lost[:3]))
        return step
    if apply:
        res = (run_build_plan(cwd, ["--done", source, "--cards", str(len(made))]) if made else
               run_build_plan(cwd, ["--done", source, "--empty",
                                    "стенограмма встречи без знания по предмету проекта"]))
        if not res["ok"]:
            fail_step(step, key="note", why="отметка не поставлена: "
                        + (res.get("why") or res["out"][:200]))
            return step
    step.update(status="разобран" if made else "пусто — отмечено",
                note=f"встреча {when} · окон {len(windows)} · реплик {len(turns)}"
                     + (" · " + "; ".join(made[:6]) if made else ""))
    return step


def without_service_sections(text: str) -> str:
    """Текст без тел служебных секций (оглавление, история изменений, комментарии).

    Тело секции идёт до следующего заголовка того же или более высокого уровня. Тех секций
    модель и не видит (`is_service_section`), так что и данные в них — не повод отклонить её
    вердикт «пусто»: таблица версий в «Истории изменений» знанием не является. Строки внутри
    кодовых блоков заголовками не считаются."""
    out, skip, fence = [], 0, False
    for line in (text or "").splitlines():
        if line.lstrip().startswith(("```", "~~~")):
            fence = not fence
        m = None if fence else re.match(r"(#{1,6})\s+(.+?)\s*#*\s*$", line)
        if m:
            level = len(m.group(1))
            if skip and level <= skip:
                skip = 0
            if not skip and is_service_section(m.group(2)):
                skip = level
        if not skip:
            out.append(line)
    return "\n".join(out)


def bare_text(line: str) -> str:
    """Строка без ссылок: `[текст](url)`, `[[вики]]`, голый адрес. Пункт оглавления из одних
    ссылок после этого пуст — знанием он не является."""
    line = re.sub(r"\[\[[^\]]*\]\]|\[[^\]]*\]\([^)]*\)|https?://\S+", " ", line)
    return line


def has_facts(text: str) -> str:
    """Что в источнике опровергает вердикт «пусто». → причина или пусто.

    Модель судит о наличии знания и ошибается в понятную сторону: страницу, где всё
    знание лежит в таблице, она называет пустой, потому что прозы там нет. Живой случай:
    «Расписание запуска алгоритмов» — таблица с алгоритмом, периодичностью и временем
    запуска — отмечена как «только ссылка на .drawio, текстового знания нет». Источник
    ушёл из плана вместе с расписанием.

    Проверка механическая и грубая нарочно: она не решает, что знание есть, — она
    запрещает СКАЗАТЬ, что его нет, когда в тексте лежат данные. Но и ложных отказов она
    давать не должна: оглавление из пунктов-ссылок и таблица версий в служебной секции —
    это как раз «пусто», и такие страницы составляют основной класс пустых. Поэтому служебные
    секции в счёт не идут, а пункт и строка таблицы, у которых после удаления ссылок остаётся
    меньше `FACT_MIN_CHARS` знаков, данными не считаются.
    """
    body = re.sub(r"(?s)^---.*?\n---\n", "", text or "")
    body = without_service_sections(body)
    rows = [l for l in body.splitlines()
            if l.strip().startswith("|") and l.count("|") >= 3
            and not re.fullmatch(r"[|\s:.-]+", l.strip())]
    # Шапка и разделитель таблицы — ещё не данные: строк должно быть больше двух.
    data = [l for l in rows if re.search(r"[^\W\d_]{2,}", bare_text(l))]
    # Первая строка таблицы — шапка, она есть и у пустой формы. Считаем то, что под ней:
    # хотя бы одна заполненная строка — уже данные, и «пусто» про них сказать нельзя.
    if len(data) >= 2:
        return f"в источнике таблица с данными: заполненных строк {len(data) - 1}"
    items = [re.sub(r"^\s*[-*+]\s+", "", bare_text(l)).strip()
             for l in body.splitlines() if re.match(r"\s*[-*+]\s+\S", l)]
    items = [x for x in items if len(x) >= FACT_MIN_CHARS]
    if len(items) >= 5 and sum(len(x) for x in items) > 200:
        return f"в источнике перечень фактов: пунктов {len(items)}"
    return ""


FACT_MIN_CHARS = 15     # знаков в пункте после удаления ссылок, меньше — пункт не факт


def judge_empty(cfg: dict, cwd: str, source: str, step: dict, apply: bool,
                use_critic: bool, call, deadline) -> dict:
    """Источник без структуры: пусто (отметить) или человеку (написать чтением)."""
    path = Path(cwd) / source
    try:
        whole = path.read_text(encoding="utf-8", errors="ignore")
    except OSError:
        fail_step(step, "источник не читается", key="note")
        return step
    # О знании модель судит без шаблона страницы: незаполненная форма с одними
    # инструкциями авторам — «пусто», а не «знание есть».
    from aurora_common import hide_template
    whole = hide_template(whole, source, cwd)
    # Здесь тоже стояло тихое обрезание — `[:6000]`. На источнике в 300 КБ модель судила
    # о наличии знания по первым двум процентам и почти всегда отвечала «пусто». Режем по
    # объявленному окну, а факт обрезания называем: вердикт по части — это не вердикт.
    # Режет не вызывающий, а сам вызов — по окну того бэкенда, который возьмёт запрос.
    # Одним числом на всё кольцо тут не обойтись: широкий шлюз взял бы источник целиком,
    # и урезать его до размеров узкого значит потерять знание ради модели, которая и
    # не отвечала.
    r = call(cfg, "worker", [], deadline=deadline,
             trim=(whole, lambda part: [{"role": "user", "content": with_terms(
                 PROMPT_NO_SECTIONS.format(source=source, text=part), part, cwd)}]))
    if not r["ok"]:
        fail_step(step, model_fail_note(r), r, key="note")
        return step
    step["backends"].append((r["backend"], r["model"]))
    step["tps"] = r.get("tps") or step.get("tps") or 0
    step["degraded"] = r["backend"] != 1
    cut, seen = r.get("cut", 0), r.get("seen", len(whole))
    ans = parse_json(r["text"]) or {}
    if cut and ans.get("empty"):
        # «Пусто» по обрезку — не вывод, а незнание: остальное модель не видела. Числа
        # берём из ответа: сколько увидел именно тот бэкенд, который отвечал.
        step.update(status="человеку",
                    note=f"источник {len(whole)} символов, в окно бэкенда №{r['backend']} "
                         f"вошло {seen} — вердикт «знания нет» по части не принимается; "
                         f"разберите чтением или объявите окно шире")
        return step
    if not ans.get("empty"):
        # Знание есть, а разметки нет. Раньше такой источник уходил человеку целиком —
        # то есть работа, которую машина умеет, оставалась ему. Границы предлагает
        # планировщик по описи абзацев, карточки собирает движок дословно.
        made = plan_source(cfg, cwd, source, whole, step, apply, call, deadline)
        if step["status"] == "сбой":
            return step                  # часть карточек не записана: источник остаётся в плане
        if made:
            step.update(status="разобран по абзацам",
                        note=f"заголовков нет — границы предложил планировщик, "
                             f"карточек: {made}")
            return step
        step.update(status="без секций — человеку",
                    note=str(ans.get("keep") or "структуры нет, карточку писать чтением"))
        return defer(cwd, source, step, apply)

    return accept_empty(cfg, cwd, source, whole, str(ans["empty"])[:200], step, apply,
                        use_critic, call, deadline)


EMPTY_BIG = 8000        # знаков: «пусто» про источник крупнее — всегда на второе мнение


def accept_empty(cfg: dict, cwd: str, source: str, whole: str, note: str, step: dict,
                 apply: bool, use_critic: bool, call, deadline, sectioned: bool = False) -> dict:
    """Принять или отклонить вердикт worker «источник пуст». → шаг для отчёта.

    Единственная дверь к отметке `--done --empty`: через неё идут и источник без
    структуры, и источник с секциями. Раньше у второго двери не было — ответ
    `{"empty": ...}` обрывал цикл разбора, и источник с секциями уходил из плана без
    единой проверки: ни таблиц, ни критика (глобальное ревью 08.10.2026, AR2-02). А
    отметка необратима по смыслу: источник возвращается в план только при правке файла.

    Три барьера, по порядку:
    1. `has_facts` по ПОЛНОМУ тексту источника (без служебных секций, которых модель и не
       видела), а не по превью секций: данные в таблице опровергают «пусто», и тогда
       границы предлагает планировщик.
    2. Второе мнение критика — при `use_critic` и всегда для источника крупнее
       `EMPTY_BIG`: крупная страница, объявленная пустой, почти всегда ошибка суждения по
       началу. Недоступный критик — не согласие: отметка не ставится, источник остаётся
       в плане. Расхождение мнений — человеку, с причиной в заметке. Критик, увидевший
       лишь часть источника, не согласие: «пусто» по обрезку не вердикт.

    Отложенный отсюда источник движок снимает с плана отметкой `ОТЛОЖЕНО ЧЕЛОВЕКУ` — для
    оракула и отчёта это штатный исход, а не «пробел раскадровки» (шаг помечен `sectioned`).
    """
    step["sectioned"] = sectioned
    where = "с секциями" if sectioned else "без структуры"
    lead = "заголовков нет, карточку пишут чтением" if not sectioned else \
        "вердикт «пусто» не подтверждён, разбор нужен человеку"
    facts = has_facts(whole)
    if facts:
        # Отклонить вердикт мало: отдать источник человеку значило бы заменить одну
        # потерю другой. Данные есть — значит карточка делается, как у любого источника
        # без разметки: границы предлагает планировщик, текст переносит движок.
        made = plan_source(cfg, cwd, source, whole, step, apply, call, deadline)
        if step["status"] == "сбой":
            return step                  # часть карточек не записана: источник остаётся в плане
        if made:
            step.update(status="разобран по абзацам",
                        note=f"модель сочла пустым, но {facts} — вердикт отклонён "
                             f"движком, карточек: {made}")
            return step
        step.update(status="без секций — человеку",
                    note=f"модель сочла пустым, но {facts}; разобрать по абзацам "
                         "тоже не вышло")
        return defer(cwd, source, step, apply, lead)
    if use_critic or len(whole) >= EMPTY_BIG:
        # Критику — та же порезка по его собственному окну: роль может быть настроена
        # на другой бэкенд, и мерить его чужой меркой значит спросить мнение о тексте,
        # которого он не видел.
        c = call(cfg, "critic", [], deadline=deadline,
                 trim=(whole, lambda part: [{"role": "user", "content": with_terms(
                     PROMPT_NO_SECTIONS.format(source=source, text=part), part, cwd)}]))
        if not c["ok"]:
            fail_step(step, "второе мнение о пустом источнике не получено: "
                      + model_fail_note(c), c, key="note")
            return step
        step["backends"].append((c["backend"], c["model"]))
        step["degraded"] = step["degraded"] or c["backend"] != 1
        second = parse_json(c["text"]) or {}
        if not second.get("empty"):
            # Причина критика — первой и короткой: `defer` режет заметку по 120 знаков, а
            # строка консоли по 110, и записанной оказывалась причина того, кого опровергли.
            step.update(status="без секций — человеку",
                        note=f"мнения разошлись ({where}), критик: "
                             + str(second.get("keep") or "знание есть")[:60]
                             + f"; worker: {note[:30]}")
            return defer(cwd, source, step, apply, lead)
        if c.get("cut"):
            # Критик видел часть источника: его «пусто» — такое же незнание, как у worker
            # при обрезке (`judge_empty`). Для секционного пути это единственный взгляд на
            # полный текст, а крупные источники сюда идут всегда.
            step.update(status="без секций — человеку",
                        note=f"критик видел {c.get('seen', 0)} из {len(whole)} знаков — "
                             f"«пусто» по части не принимается; worker: {note[:40]}")
            return defer(cwd, source, step, apply, lead)
    try:
        import build_plan as BP
        held = BP.page_transcripts(source) if os.path.isfile(source) else []
    except Exception:  # noqa: BLE001 — подпись отметки, не условие её постановки
        held = []
    if held:
        # Знание страницы лежит во вложениях, и их транскрипты идут отдельными источниками: отметка не
        # должна читаться как «знания нет» (страница-указатель на схему, у которой есть транскрипт).
        note = f"страница — указатель на вложения, их транскрипты разбираются отдельно ({len(held)}); {note}"
    if apply:
        res = run_build_plan(cwd, ["--done", source, "--empty", note])
        if not res["ok"]:
            fail_step(step, key="note", why="отметка не поставлена: "
                        + (res.get("why") or res["out"][:200]))
            return step
    step.update(status="пусто — отмечено" if apply else "отметил бы пустым", note=note)
    return step


def run_build(cfg: dict, cwd: str, apply: bool, use_critic: bool, limit: int,
              partition: int = 1, call=None, critic_new: bool = False) -> dict:
    started = time.time()
    budget = started + cfg["budget_min"] * 60
    (before_left, before_done), before_errors = build_left(cwd), lint_errors(cwd, orphans=False)
    sources = read_partition(cwd, partition)
    if limit:
        sources = sources[:limit]

    # Новая партия — новый обзор базы: карточки прошлой партии уже записаны и должны
    # попадать в кандидаты. Внутри партии обзор живёт (см. `HYB_TTL`): источники одной
    # волны друг друга намеренно не видят.
    drop_hyb_cache(cwd)
    cap = lap_steps(cfg, len(sources))
    total = min(len(sources), cap)
    # Флаг передаётся только когда включён: подменённый в тестах `solve_source` со старой
    # сигнатурой не должен падать на лишнем именованном аргументе.
    source_flags = {"critic_new": True} if critic_new else {}
    slots, width = parallel_width(cfg, total)

    from concurrent.futures import ThreadPoolExecutor, as_completed

    steps, fails, stopped = [], {}, ""
    say(f"Источников в работе: {len(sources)} · лимит шагов {cap} · "
        + AG.budget_text(cfg))
    jobs = list(enumerate(sources[:total]))

    # Общий признак остановки. Задача, снятая с очереди уже после решения остановиться,
    # обязана НЕ начинать работу: с `--apply` каждый вход в solve_source — правка базы,
    # и «остановились» должно значить «перестали писать», а не «перестали отчитываться».
    stop = threading.Event()

    def process_source(index_source):
        index, (group, source, _kb) = index_source
        if stop.is_set() or time.time() > budget:
            return index, (group, source, _kb), {
                "alias": "—", "status": "стоп", "backends": [], "degraded": False,
                "note": "остановлено до начала работы"}
        # Начало источника — видно сразу, а не только его конец (1.170.0).
        AG.work_on(source)
        say(f"  ▸ взят в работу: {source.rsplit('/', 1)[-1][:60]}")
        step = solve_source_safe(cfg, cwd, group, source, apply, use_critic,
                                 **source_flags, call=call,
                                 deadline=min(budget, time.time() + AG.call_budget(cfg, "worker")),
                                 step_end=budget)
        return index, (group, source, _kb), step

    def note_failure(step) -> str:
        """Учесть сбой. → причина остановки или пустая строка."""
        key = step["note"][:60]
        fails[key] = fails.get(key, 0) + 1
        if fails[key] >= SAME_FAIL_LIMIT:
            return f"одна и та же ошибка {SAME_FAIL_LIMIT} раза подряд: {key}"
        if cfg["debug"]:
            return "отладка включена: стоп на первой ошибке"
        return ""

    if width == 1:
        say(threads_line(cfg, 1, "разбор источников идёт по очереди: карточки "
                                 "предыдущего источника нужны следующему"))
        for group, source, _kb in sources:
            if time.time() > budget:
                stopped = f"бюджет {cfg['budget_min']} мин исчерпан"
                break
            if len(steps) >= cap:
                stopped = f"дошли до лимита шагов ({cap})"
                break
            say(f"  {progress(len(steps), total, started)} · поток 1 · "
                f"{source.rsplit('/', 1)[-1][:60]} …")
            AG.work_on(source)
            step = solve_source_safe(cfg, cwd, group, source, apply, use_critic,
                                     **source_flags, call=call,
                                     deadline=min(budget, time.time() + AG.call_budget(cfg, "worker")),
                                     step_end=budget)
            steps.append(step)
            say(f"      → {step['status']}"
                + (f": {step['note'][:110]}" if step["note"] else "") + where(step))
            defer_if_content_fail(cwd, source, step, apply)
            if step["status"] == "сбой" and (why := note_failure(step)):
                # Причина остановки — строка в журнале, а не молчаливый break: иначе
                # человек видит оборванный прогон и не знает, кто его оборвал.
                steps.append({"alias": "—", "status": "стоп", "backends": [],
                              "degraded": False, "note": why})
                stopped = why
                break
    else:
        say(threads_line(cfg, width))
        collected = set()
        with ThreadPoolExecutor(max_workers=width) as executor:
            futures = [executor.submit(process_source, job) for job in jobs]
            try:
                for future in as_completed(futures):
                    collected.add(future)
                    _idx, source_info, step = future.result()
                    steps.append(step)
                    source = source_info[1]
                    say(f"  {progress(len(steps) - 1, total, started)} · потоков {width} · "
                        f"{source.rsplit('/', 1)[-1][:60]} …")
                    say(f"      → {step['status']}"
                        + (f": {step['note'][:110]}" if step["note"] else "") + where(step))
                    defer_if_content_fail(cwd, source, step, apply)
                    if time.time() > budget:
                        stopped = f"бюджет {cfg['budget_min']} мин исчерпан"
                    elif len(steps) >= cap:
                        stopped = f"дошли до лимита шагов ({cap})"
                    elif step["status"] == "сбой":
                        stopped = note_failure(step)
                    if stopped:
                        break
            finally:
                # Снимаем всё, что ещё не начиналось. Без `cancel_futures` выход из
                # `with` делает shutdown(wait=True) — очередь дорабатывает до конца, и
                # остановка превращается в пожелание.
                stop.set()
                executor.shutdown(wait=False, cancel_futures=True)
        # Выход из `with` дождался уже начатых источников: с `--apply` они дописали карточки и
        # поставили отметки. Их шаги — в отчёт и в счёт оракула: иначе «движок засчитал N, а агент
        # объявил M» при исправной работе (как у переосмысления: «они уже оплачены»).
        for future in futures:
            if future in collected or future.cancelled():
                continue
            _idx, source_info, step = future.result()
            if step["status"] == "стоп":
                continue                 # снят до начала работы: писать было нечего
            steps.append(step)
            source = source_info[1]
            say(f"  дописан после остановки: {source.rsplit('/', 1)[-1][:60]} → {step['status']}"
                + (f": {step['note'][:110]}" if step["note"] else ""))
            defer_if_content_fail(cwd, source_info[1], step, apply)

    after_left, after_done = build_left(cwd) if apply else (before_left, before_done)
    if apply and any(s.get("status") in ("разобран", "разобран по абзацам") for s in steps):
        # Текст страницы переносится дословно, и ссылки в нём ведут на страницы и вопросы по
        # их именам — ремонт находит им карточку. Чиним до счёта: оракул судит о том, что
        # ремонту не по силам, а не о том, до чего ремонт ещё не дошёл («14 → 22» на PRJ-C
        # 29.09.2026 — ложная тревога посреди оборота).
        run_command(cwd, "kb_fix.py", ["--links", "--apply", "--allow-dirty"])
    return {"steps": steps, "seconds": round(time.time() - started, 1), "task": "build",
            "before": {"left": before_left, "done": before_done, "errors": before_errors},
            "after": {"left": after_left, "done": after_done,
                      "errors": lint_errors(cwd, orphans=False) if apply else before_errors},
            "total": len(sources), "partition": partition, "limited": bool(limit),
            "stopped": stopped,
            "left": len(sources) - len([s for s in steps if s["status"] != "стоп"])}


# Итоги, после которых в плане стало на источник меньше: оракул, отчёт и ремонт ссылок считают
# разобранное по одному списку. «Разобран по абзацам» (источник без заголовков, границы
# предложил планировщик) в списки не входил, и оракул объявлял удавшийся прогон ложью.
BUILT = ("разобран", "разобрал бы", "разобран по абзацам")


def verdict_build(res: dict, apply: bool) -> tuple:
    """Оракул сборки: разобранное посчитал движок, а не модель.

    Успех — не «агент отчитался», а «источников в плане стало меньше ровно на столько,
    сколько он объявил разобранными, и ошибок в базе не прибавилось». Карточки без связей
    не считаются: их связывает следующий шаг (`lint_errors(orphans=False)`).
    """
    done = [s for s in res["steps"] if s["status"] in BUILT + ("пусто — отмечено", "отметил бы пустым")]
    human = [s for s in res["steps"] if s["status"] == "без секций — человеку"]
    bad = [s for s in res["steps"] if s["status"] in ("сбой", "отклонено критиком",
                                                      "отклонено проверкой", "стоп")]
    grew = apply and res["before"]["errors"] >= 0 and res["after"]["errors"] > res["before"]["errors"]
    moved = res["after"]["done"] - res["before"]["done"]
    # Счёт плана не получен (`build_plan --status` не отработал): разницу «до/после» из -1 судить
    # нельзя — она читалась как ложь агента («засчитал 13, объявил 2»), а это незнание.
    blind_plan = apply and (res["before"]["done"] < 0 or res["after"]["done"] < 0)
    # Отложенный человеку источник (`defer`) уходит из плана той же отметкой `--done --empty`,
    # что и пустой: движок считает его обработанным, и агент объявляет его так же.
    declared = len(done) + len(human)
    lied = apply and not blind_plan and moved != declared
    blind_after = oracle_blind(res, apply)
    ok = not bad and not grew and not lied and not blind_after and not blind_plan
    why = []
    if blind_plan:
        why.append("счёт плана не получен (build_plan --status не отработал) — "
                   "разобранное движком не сверено")
    if blind_after:
        why.append("линтер не ответил (срок или запуск) — ошибки базы не сверены")
    if lied:
        why.append(f"движок засчитал разобранными {moved}, а агент объявил {declared}")
    if grew:
        why.append(f"ошибок в базе стало больше: {res['before']['errors']} → "
                   f"{res['after']['errors']}")
    if bad:
        why.append(f"не разобрано: {len(bad)}")
    if res.get("left") and res.get("stopped"):
        why.append(f"разобрано {len(done) + len(human)} из {res['total']}, {res['stopped']}")
        # Сколько таких прогонов ещё впереди. Без этой строки человек видит «разобрано 14»
        # и не понимает, что за ней стоит: на базе в 1370 источников это девяносто нажатий
        # кнопки. Число решает, что делать дальше, — поднять лимит или запастись временем.
        made = len(done) + len(human)
        if made and res["left"] > made:
            why.append(f"при таком темпе прогонов ещё ~{-(-res['left'] // made)} "
                       f"(шаги и бюджет — раздел «Модели», общие настройки)")
    return ok, "; ".join(why) or (
        f"источников разобрано: {len(done)}"
        + (f", отложено человеку: {len(human)}" if human else "") + ", ошибок не прибавилось")


# ------------------------------------------------------------------ задача: вопрос к базе

DISTILL_JSON_RULE = """

Верни строго один JSON-объект и ничего вокруг:
{{"thesis": "готовый тезис", "changed": "что изменилось в источнике", "empty": ""}}
Если знания в тексте нет — {{"thesis": "", "changed": "", "empty": "почему знания нет"}}."""


PROMPT_REDISTILL = """Источник карточки «{title}» изменился, и тезис надо пересобрать.

Прежний тезис (его написали по старой версии источника):

{was}

Новый текст источника, перенесённый дословно:

{body}{type_rules}

Верни ДВА блока и ничего больше:

ТЕЗИС:
<новый тезис по тем же правилам: только то, что есть в тексте выше; первая строка —
определение одной фразой; числа, сроки и коды дословно; 3–15 строк по-русски>

ИЗМЕНИЛОСЬ:
<одна-две фразы: что в знании стало другим против прежнего тезиса. Если по сути ничего
не изменилось, а поменялась только вёрстка — так и напишите: «по сути без изменений»>"""


# Ответ «ИЗМЕНИЛОСЬ: по сути без изменений» — формулировка задана заданием выше.
SAME_MEANING = re.compile(r"по\s+сути\s+без\s+изменени|без\s+изменений\s+по\s+сути", re.I)


HUMAN_LEAD = """ИСПРАВЛЕНИЕ ЧЕЛОВЕКА — непреложная правда с высшим приоритетом. Человек сказал
это о карточке сам, поверх источников. Где текст источника ему противоречит, прав человек:
в тезисе стоит его версия. Каждое утверждение, взятое из исправления, заканчивай пометкой
«(исправление человека)». Ничего из исправления не выбрасывай.

{text}

ТЕКСТ ИСТОЧНИКОВ:

"""

MEETING_LEAD = """СТЕНОГРАММА ВСТРЕЧИ. Блоки с подписью `Raw/meetings/…` — речь участников
встречи: сказано в разговоре, а не записано в документе.
{dates}
Бери оттуда только утверждения по существу — решения, факты, требования, ответы — и каждое
такое утверждение заканчивай пометкой «(встреча ДД.ММ.ГГГГ)» с датой этой встречи.
Оговорки, шутки и рассуждения вслух — не знание.

"""

PROMPT_DISTILL = """Ты превращаешь перенесённый текст источника в карточку знания.

Карточка: {title}
Ниже — то, что скрипт перенёс из источника дословно:

{body}

Напиши **тезис**: что это за сущность и что о ней известно. Не пересказ страницы, а
определение, которым можно пользоваться, не открывая источник.

Правила, они же критерии проверки:

1. Только то, что есть в тексте выше. Ни одного факта из общих знаний: по этой карточке
   будут писать требования, и додуманное уедет в разработку.
2. Первая строка — определение одной фразой. Дальше — существенное: условия, границы,
   исключения. Вёрстку исходника, «см. рисунок ниже», номера разделов и повторы выбрось.
3. Числа, сроки, коды и названия систем переноси дословно. Округлять и пересказывать
   своими словами их нельзя.
3a. Текст мог прийти из НЕСКОЛЬКИХ источников — они разделены подзаголовками `### путь`.
   Это одна сущность, увиденная с разных сторон: собери из них один тезис, а не пересказ
   по документам. Источники **расходятся** в числе, сроке или условии — назови оба
   значения и скажи, откуда каждое: «по одному источнику 5 дней, по другому 3». Усреднять,
   выбирать «более правдоподобное» или молча брать последнее нельзя: расхождение в базе —
   это находка, а не шум, и разбирать его человеку.
4. Пиши по-русски, от 3 до 15 строк. Если в тексте знания нет вовсе (одна вёрстка,
   пустая таблица) — верни ровно `ПУСТО`.
5. Ссылок `[[…]]` не ставь: связи расставит отдельный проход, который не может
   изменить ни слова. Не отсылай к карточкам и документам, которых нет в тексте выше, —
   никаких «см.», «согласно», «не путать с»: тезис говорит только то, что сказал источник.{type_rules}

Верни только текст тезиса, без заголовков и пояснений."""

PROMPT_ASK = """Ты отвечаешь на вопрос аналитика по базе знаний проекта.

Ниже — карточки базы, отобранные по вопросу. Это всё, что тебе можно использовать:
знания, которого в них нет, у тебя нет тоже.

{pack}

─────────────────────────────────────────────────────────────────────
ВОПРОС: {question}
─────────────────────────────────────────────────────────────────────

Правила ответа, они же критерии проверки:

1. Отвечай **только по карточкам**. Нечего процитировать — так и скажи: «в базе этого
   нет», и назови, какого знания не хватает. Догадка, выданная за факт, дороже молчания:
   по такому ответу пишут постановку, и ошибка уходит в разработку.
2. После каждого утверждения — источник в квадратных скобках: [[Имя карточки]]. Без
   ссылки утверждение считается выдуманным.
3. Смотри на шапку доверия карточки. `knowledge` — факт. `draft` — материал для оценки,
   о нём пиши «по непроверенной карточке …». `deprecated` — история, годится только чтобы
   объяснить, как было раньше. У Decision Record в шапке не доверие, а состояние решения:
   `accepted` — действует; `rejected` и `superseded` — история, ею объясняй «почему не так».
4. Нашёл противоречие между двумя карточками `knowledge` — не выбирай сам, назови обе
   карточки и скажи, что это расхождение в базе.
5. Если в контексте есть раздел «Состояние разработки (зеркало Jira…)» — это снимок
   внешней системы, а не карточка. Статус задачи берётся оттуда и только оттуда, а ключ
   задачи пиши как есть — `PRJ-000`, без двойных скобок: это не карточка базы, и ссылка
   на неё никуда не ведёт. На сам раздел тоже не ссылайся как на карточку. Скажи и дату
   снимка: статус меняется.
   Раздела нет — значит задачи нет в зеркале, так и ответь: «в зеркале Jira её нет».
6. Пиши по-русски, коротко и по делу. Не пересказывай карточки целиком — отвечай на
   заданный вопрос.
7. Карточки с пометкой «дословный текст документа» цитируй дословно: фрагмент в «ёлочках»,
   сразу после него `[[Имя карточки]]` и значение `cite` из пометки. Внутри кавычек не
   пересказывай, не сокращай и не меняй порядок слов; пропуск между двумя фрагментами одной
   карточки обозначай «[…]». Нет подходящей цитаты — скажи «в документе этого нет», не
   домысливай."""


PROMPT_MOMUS = """Ты Момус: проверяешь ответ на вопрос по базе знаний. Твоя работа — не
улучшать текст и не быть вежливым, а найти в нём утверждения, которых контекст не
подтверждает.

КОНТЕКСТ (всё, на что опираться можно; больше ничего не существует):

{pack}

ВОПРОС: {question}

ОТВЕТ НА ПРОВЕРКУ:

{answer}

Разбери ответ по утверждениям. На каждое — один вердикт:

  ОПОРА <короткая цитата из контекста>   утверждение подтверждается дословно
  НЕТ ОПОРЫ <утверждение>                в контексте этого нет — ни дословно, ни следствием
  ПРОТИВОРЕЧИЕ <утверждение> ↔ <цитата>  контекст говорит иначе

Правила проверки:

1. «Похоже на правду» и «так обычно бывает» — это НЕТ ОПОРЫ. Ты проверяешь опору в
   контексте, а не правдоподобие: по этому ответу пишут постановку.
2. Пересказ своими словами — опора, если факт тот же. Новое число, новый срок, новое
   условие, новая роль — не опора, даже если рядом стоит похожая фраза.
3. Ссылка на карточку, которой в контексте нет, — НЕТ ОПОРЫ, даже если имя выглядит
   настоящим.
4. Оговорки «в базе этого нет», «требуется уточнение» проверять не нужно — это честность,
   а не утверждение.
5. **Расшифровка сокращения — такое же утверждение, как число.** «ДПП (документ о
   предстоящей поставке)» имеет опору, только если контекст расшифровывает ДПП именно
   так. Нет расшифровки в контексте — НЕТ ОПОРЫ, даже если раскрытие выглядит очевидным
   и складывается по буквам. Придуманная расшифровка неотличима от настоящей и уезжает
   в требования; сокращение, оставленное сокращением, безвредно.

Последняя строка — ровно одна из двух:

ВЕРДИКТ: ЧИСТО
ВЕРДИКТ: БЕЗ ОПОРЫ N

где N — сколько утверждений без опоры или с противоречием."""

PROMPT_ASK_HINT = """
─────────────────────────────────────────────────────────────────────
Этот вопрос — уточнение к разговору выше. «А если он ИП?» значит тот же вопрос, что и
раньше, но про ИП: не начинай с нуля и не переспрашивай, о чём речь.

Прошлые реплики нужны, чтобы понять, о чём спрашивают. Факты — по-прежнему только из
карточек, а не из того, что было сказано раньше.
"""


# ------------------------------------------------------------------ журнал диалогов

def artifact_stem(idea: str, kind: str) -> str:
    """Имя файла артефакта из первой строки задачи — по правилам Windows, macOS и Linux."""
    from aurora_common import portable_name
    title = ((idea or "").strip().splitlines() or ["документ"])[0][:80]
    return portable_name(re.sub(r"[^\w\- ]+", "", title).strip().replace(" ", "-"),
                         max_chars=80) or portable_name(kind) or "документ"


def slug(text: str, limit: int = 40) -> str:
    """Имя файла из вопроса: человек ищет разговор глазами, а не по идентификатору."""
    from aurora_common import portable_name
    s = re.sub(r"[^\w\s-]", "", text.strip().lower(), flags=re.U)
    return portable_name(re.sub(r"[\s_]+", "-", s), max_chars=limit) or "вопрос"


def thread_path(cwd: str, tid: str) -> Path:
    """Путь к диалогу по его идентификатору. Идентификатор приходит извне — имя берём
    только базовое: панель не должна уметь записать файл куда угодно."""
    name = os.path.basename(tid.strip()).removesuffix(".md")
    return Path(cwd) / ASK_DIR / (name + ".md")


def _ask_thread_body(lines: list[str]) -> str:
    # append_turn добавляет ровно по одной пустой строке до и после текста.
    # Все остальные переносы (в том числе последняя строка ответа) принадлежат автору.
    start = int(lines[:1] == [""])
    end = len(lines) - int(lines[-1:] == [""])
    return "\n".join(lines[start:end])


def _ask_thread_fence(fence: str, line: str) -> str:
    marker = re.match(r"^ {0,3}(`{3,}|~{3,})(.*)$", line)
    if not marker:
        return fence
    run, rest = marker.groups()
    if fence:
        return "" if run.startswith(fence) and not rest.strip() else fence
    return "" if run[0] == "`" and "`" in rest else run


_ASK_TURN_FRAME = re.compile(r"<!-- aurora-ask-turn:v1 ([0-9]{1,12}) ([0-9]{1,12}) ([0-9]{1,12}) -->")
_ASK_QUESTION_HEAD = re.compile(r"\n### Вопрос · ([^\n]+)\n\n")


def _read_framed_ask_turns(text: str) -> tuple[str, list]:
    # Читаем новые записи с конца: проверяем только настоящий хвост каждой записи,
    # не ищем служебные заголовки или комментарии в телах вопроса и ответа.
    end, turns = len(text), []
    while end:
        line_end = end
        while line_end and text[line_end - 1] == "\n":
            line_end -= 1
        line_start = text.rfind("\n", 0, line_end) + 1
        frame = _ASK_TURN_FRAME.fullmatch(text, line_start, line_end)
        if not frame or text[line_start - 2:line_start] != "\n\n":
            break
        size, q_size, a_size = map(int, frame.groups())
        body_end = line_start - 2
        start, a_start = body_end - size, body_end - a_size
        if not 0 <= start < a_start <= body_end:
            break
        head = _ASK_QUESTION_HEAD.match(text, start, a_start)
        if not head:
            break
        q_end = head.end() + q_size
        if q_end >= a_start or not re.fullmatch(r"\n\n### Ответ · [^\n]*\n\n", text[q_end:a_start]):
            break
        question = text[head.end():q_end]
        if question.strip():
            turns.append({"q": question, "a": text[a_start:body_end], "at": head[1]})
        end = start
    return text[:end], turns[::-1]


def _closed_ask_fences(lines: list[str]) -> set[int]:
    closed, fence, start = set(), "", 0
    for i, line in enumerate(lines):
        next_fence = _ask_thread_fence(fence, line)
        if not fence and next_fence:
            start = i + 1
        elif fence and not next_fence:
            closed.update(range(start, i))
        fence = next_fence
    return closed


def _read_legacy_ask_turns(text: str) -> list:
    turns = []
    parts, where, at, fence = {"q": [], "a": []}, "", "", ""

    def finish():
        q = _ask_thread_body(parts["q"])
        if q.strip():
            turns.append({"q": q, "a": _ask_thread_body(parts["a"]), "at": at})

    lines = text.split("\n")
    closed = _closed_ask_fences(lines)
    for i, line in enumerate(lines):
        m = re.fullmatch(r"### (Вопрос|Ответ)(?:[ \t]*·[ \t]*(.*))?[ \t]*", line)
        kind, note = (m[1], (m[2] or "").strip()) if m else ("", "")
        if kind == "Вопрос" and i not in closed:
            dated = re.fullmatch(r"\d{4}-\d\d-\d\d(?: \d\d:\d\d(?: UTC)?)?", note)
            # Старые оборванные ответы могли закончиться незакрытым fence.
            if not where or (not at and not fence) or (
                dated and lines[i - 1:i] == [""] and lines[i + 1:i + 2] == [""]
            ):
                finish()
                parts, where, at, fence = {"q": [], "a": []}, "q", note, ""
                continue
        if kind == "Ответ" and where == "q" and i not in closed and (not fence or note):
            where, fence = "a", ""
        elif where:
            parts[where].append(line)
            fence = _ask_thread_fence(fence, line)
    finish()
    return turns


def read_thread(path: Path) -> list:
    """Read a Markdown journal: legacy prefix, then length-framed question/answer pairs."""
    # История уходит в запрос модели, поэтому ссылки за пределы проекта не читаем.
    if not path.is_file() or link_escapes(str(path)):
        return []
    legacy, framed = _read_framed_ask_turns(path.read_text(encoding="utf-8", errors="ignore"))
    return _read_legacy_ask_turns(legacy) + framed


def turns_as_messages(turns) -> list:
    """Пары разговора → сообщения для модели.

    Пар берём последние `ASK_TAIL`, а ответы **не режем**: обрезание до 700 знаков было
    ценой текстового пересказа в промпте, а механизму истории оно не нужно. В журнал
    уже записан ответ без служебного хвоста отчёта. `---` здесь может быть частью ответа.
    """
    out = []
    for t in list(turns)[-ASK_TAIL:]:
        answer = t.get("a") or ""
        if not (t.get("q") and answer.strip()):
            continue
        out.append({"role": "user", "content": t["q"]})
        out.append({"role": "assistant", "content": answer})
    return out


def append_turn(path: Path, question: str, answer: str, note: str, mode: str) -> Path:
    """Дописать пару в разговор. Новый разговор получает шапку и заголовок.

    Журнал лежит в базе проекта и уходит в git вместе с ней: вопросы аналитиков — общее
    знание команды. Второй человек видит, что уже спрашивали и что база ответила, и не
    гоняет модель по второму кругу; а разговор, показавший пробел в базе, становится
    основанием завести карточку.
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    now = utc_label()
    # Длины в символах после нормализации переводов строк, как при чтении на любой ОС.
    question = question.replace("\r\n", "\n").replace("\r", "\n")
    answer = answer.replace("\r\n", "\n").replace("\r", "\n")
    note = " ".join(note.splitlines())
    if not path.is_file():
        # Заголовок — одна строка: перевод строки в вопросе рвал кавычки в шапке (заголовок
        # обрезался до первой строки), а обратная косая — YAML-экранирование.
        title = re.sub(r"\s+", " ", question).strip()[:80].replace('"', "").replace("\\", "/")
        head = ["---", "type: ask-thread", f'title: "{title}"',
                f"created: {now}", f"mode: {mode}", "---", "",
                f"# Разговор с базой — {title}", "",
                "_Журнал диалога: вопросы аналитика и ответы модели по карточкам базы. "
                "Файл ведёт панель (`agent:ask`), править его руками незачем — но читать "
                "можно и в Obsidian._", ""]
        path.write_text("\n".join(head), encoding="utf-8", newline="\n")
    body = f"\n### Вопрос · {now}\n\n{question}\n\n### Ответ · {note}\n\n{answer}"
    with path.open("a", encoding="utf-8", newline="\n") as f:
        f.write(f"{body}\n\n<!-- aurora-ask-turn:v1 {len(body)} {len(question)} {len(answer)} -->\n")
    return path


def threads(cwd: str) -> list:
    """Разговоры проекта, свежие сверху: чем спрашивали и сколько раз."""
    out = []
    for path in sorted((Path(cwd) / ASK_DIR).glob("*.md")):
        turns = read_thread(path)
        if not turns:
            continue
        out.append({"id": path.stem, "title": turns[0]["q"][:120],
                    "turns": len(turns), "last": turns[-1]["at"],
                    "path": str(path.relative_to(cwd))})
    return sorted(out, key=lambda t: t["last"], reverse=True)


# --------------------------------------------------------- производство артефакта
#
# Цепочка длинная и с человеком посередине, поэтому она разбита на вызовы, а состояние
# живёт в файле: панель может закрыться, браузер — упасть, ночь — кончиться. Каждый этап
# отмечается и в сессии, и в шапке готового документа: по ней видно, докуда дошли.

# `finalizing` идёт перед `checked`: финальный писатель собирает документ заново, и только
# после него повторный Момус ставит последнюю точку. `form_ok` — не стадия, а поле
# `pipeline:`: детерминированная проверка формы не имеет своего времени, у неё есть итог.
MAKE_STAGES = ("enriched", "planned", "drafted", "reviewed", "finalizing", "checked")

PROMPT_EXTRACT = """Ты читаешь карточку знания и ищешь в ней ЧУЖИЕ определения.

Карточка: {title}
Её тезис:

{thesis}

{known}

Чужое определение — это когда внутри рассказа об одном объекте попутно объясняется
ДРУГОЙ, самостоятельный объект. Пример:

  «Аналитический баланс получает информацию из подсистемы ФЦОД, которая является
   частью проекта МинФин по обработке платежей.»

Здесь объясняется ФЦОД — отдельная сущность, и её определение живёт не здесь. Оно
переедет в свою карточку, а на его месте останется ссылка:

  «Аналитический баланс получает информацию из подсистемы [[ФЦОД]].»

Найди такие места. На каждое верни:

  "term"       как называется сущность — так, как её будут искать;
  "definition" КУСОК ТЕКСТА ТЕЗИСА, который является её определением, ДОСЛОВНО,
               символ в символ, без кавычек вокруг и без правок;
  "keep"       чем заменить этот кусок в исходной карточке: обычно пусто (тогда движок
               подставит ссылку) либо короткая связка вроде «подсистемы».

Ответь строго одним JSON-объектом:

{{"extract": [{{"term": "ФЦОД", "definition": "которая является частью проекта МинФин по обработке платежей", "keep": ""}}]}}

Правила, они же критерии проверки:

1. `definition` обязан встречаться в тезисе ДОСЛОВНО. Движок ищет его подстрокой; не
   нашёл — выделение отменяется целиком. Не пересказывай, не исправляй опечатки, не
   меняй падеж и не дописывай точку.
2. Выделяй только **самостоятельные сущности**: систему, документ, роль, понятие. Не
   выделяй свойства объекта карточки, условия, сроки и шаги процесса — они про неё саму.
   Не сущности и потому не выделяются: значения статусов и полей («Отсутствует FORM-02»),
   коды задач и историй (US 6.1.13, PROJ-120), названия страниц и инструкций («How to
   demo») — это подписи и адреса, а не предметная область.
3. Не трогай то, что и так ссылка (`[[…]]`), и то, ради чего карточка написана: её
   собственное определение остаётся в ней.
4. Если сущность уже есть в базе (список выше), всё равно верни её: движок допишет
   определение в существующую карточку, а не заведёт вторую.
5. Ничего не нашёл — верни {{"extract": []}}. Пустой ответ здесь нормален: большинство
   карточек говорят ровно о своём объекте."""


PROMPT_PACK_COMPACT = """Аналитик готовит документ по такой задаче:

{idea}

Тебе дают ЧАСТЬ пака знаний — это {part} из {total}. Извлеки из неё только то, что
нужно именно для этого документа, и выпиши конспект по делу, не длиннее {cap} знаков.

Правила конспекта:

1. Тезис — короткое утверждение, а за ним источник в квадратных скобках: [[Имя карточки]].
2. Дословные места документов переноси дословно, без пересказа, и сразу отмечай карточку.
3. Статусы доверия не теряй: если карточка `draft`, пиши «по непроверенной карточке …».
4. Противоречия не выбирай сам: назови обе карточки, они пригодятся планировщику.
5. Ничего не выдумывай: чего в этой части нет, того в конспекте быть не должно.
6. Не пересказывай шаблон документа и не добавляй пояснений про свою работу — только
   тезисы с источниками.

ПАК:
{pack}"""


PROMPT_MAKE_PLAN = """{method}Ты планировщик. Аналитик хочет получить документ «{title}».

Его задача своими словами:
{idea}

Форма документа (шаблон проекта):
{template}

{extra}Что база знает по теме:
{pack}

{answers}Твоя работа — не написать документ, а понять, что в нём должно быть. Задай
аналитику вопросы, ответы на которые изменят содержание: чего нет в базе, что можно
понять двояко, где решение за ним. Вопросы нумеруй и к каждому давай свой рекомендованный
ответ — так на них отвечают одним словом, а не абзацем.

Верни JSON:
{{"questions": [{{"q": "вопрос", "why": "почему это меняет документ", "rec": "рекомендую"}}],
  "assumptions": ["решение, которое ты приняла молча, не спрашивая"],
  "plan": "план документа по разделам — заполняй, только когда вопросов больше нет",
  "steps": [{{"id": "step-1", "title": "короткое название раздела",
             "brief": "что именно должно быть в разделе", "section": "заголовок шаблона"}}]}}

`assumptions` — то, что ты решила сама и о чём не стала спрашивать: срок хранения,
обработка ошибки, способ интеграции. Это не недостаток, а нормальная работа с
умолчанием — но читатель документа должен видеть, где выясненное, а где принятое.

Пока остаются вопросы, `plan` оставь пустым. Когда всё ясно — верни пустой `questions` и
план: по разделу шаблона на строку, с указанием, из каких карточек берётся содержание.
`steps` — те же разделы коротким списком для панели: 2–8 пунктов, без выдуманных
разделов. Это разметка progress, а не отдельный текст документа."""

PROMPT_MAKE_WRITE = """Напиши документ «{title}» по плану и форме.

План, утверждённый аналитиком:
{plan}

Форма документа (шаблон проекта) — соблюдай её разделы и порядок:
{template}

{extra}Знание базы, на котором документ стоит:
{pack}

Правила, они же критерии проверки:

1. Только то, что есть в плане и в знании выше. Ни одного факта из общих знаний: по этому
   документу будут работать, и додуманное уедет в разработку.
2. Соблюдай разделы шаблона — их проверяет критик.
3. Числа, сроки, коды и названия систем переноси дословно.
4. Где знания не хватило, пиши прямо: «не определено — вопрос к заказчику», а не догадку.
{agnostic}5. У каждого критерия приёмки — **как проверить**, что он выполнен: тест, команда,
   наблюдаемое поведение или предъявленный документ. Прямо в тексте критерия. «Сделано»
   не должно быть предметом спора.
6. Ссылайся на карточки как `[[имя]]` — по ним читатель проверит.

Верни только текст документа, без пояснений."""

PROMPT_MAKE_CRITIC = """Проверь документ «{title}» на соответствие форме и плану.

Шаблон:
{template}

План:
{plan}

Документ:
{draft}

Отчёт Момуса о утверждениях без опоры:
{momus}

{pmi}

Верни JSON:
{{"ok": true|false,
  "issues": ["что не так, по одному пункту"],
  "steps": [{{"id": "step-1", "status": "done|partial|failed",
             "note": "что проверено или чего не хватает"}}],
  "coverage": {{"объём": "полно|частично|пробел", "крайние случаи": "…",
              "термины": "…", "признаки завершения": "…", "ограничения": "…"}}}}

Смотри на форму и полноту по плану: правдивость проверяет другой.

В `issues` обязательно называй:
• критерий приёмки, у которого не сказано, **как проверить**, что он выполнен;
{agnostic_check}
`coverage` — зрелость документа по пяти осям. «объём» — сказано ли, что входит и что нет;
«крайние случаи» — что при ошибке, пустоте, отказе; «термины» — названо ли одинаково;
«признаки завершения» — по чему поймём, что сделано; «ограничения» — чего делать нельзя
и почему. Это не оценка качества, а карта пробелов: пробел — нормальный ответ."""


PROMPT_MAKE_REVISE = """Исправь документ «{title}» по замечаниям критика и Момуса.

План, по которому документ собран:
{plan}

Форма документа:
{template}

Текущий документ:
{draft}

Замечания критика:
{issues}

Замечания Момуса о утверждениях без опоры:
{momus}

Правила:
1. Верни весь документ целиком, а не только изменённые места.
2. Устрани каждое замечание, если для него есть основание в знании базы.
3. Не добавляй фактов, которых нет в документе или в знании. Где знания не хватило,
   напиши «не определено — вопрос к заказчику».
4. Сохрани разделы и порядок шаблона, ссылки [[…]], числа, сроки и коды дословно.
5. Не удаляй уже проверенные разделы без причины.

Верни только текст документа, без пояснений."""


PROMPT_MAKE_FINAL = """Собери документ «{title}» заново по шаблону.

План:
{plan}

Шаблон:
{template}

Лучший черновик:
{draft}

Замечания критика:
{issues}

Разбор Момуса:
{momus}

Уточнения:
{clarifications}

Допущения:
{assumptions}

Нарушения формы:
{violations}

{agnostic}Правила:
1. Верни только тело документа. Без YAML-шапки, без комментариев, без `{{...}}`,
   без `[ПРИМЕР]`, без `TODO`, `TBD`, `???`.
2. Сохрани все обязательные разделы шаблона и их порядок. Необязательные разделы
   можно опустить.
3. Устрани каждое замечание критика и Момуса. Где опоры нет, удали утверждение
   или напиши «не определено: вопрос к заказчику». Не выдумывай факты, числа,
   сроки, коды и имена.
4. Внеси ответы человека и принятые допущения в соответствующие разделы, а не
   оставляй их отдельным служебным списком.
5. Сохрани ссылки [[...]], числа, сроки, коды и технические имена дословно.
6. Не добавляй разделы «Уточнения», «Допущения», «Замечания критика»,
   «Под вопросом», «План, по которому собран»: их пишет движок ниже границы
   чистовика.

Верни только готовый текст документа."""


def make_session_dir(cwd: str, kind: str) -> Path:
    """Папка сессии производства. Живёт в Workspaces: это работа, а не знание."""
    root = Path(cwd) / "Workspaces"
    stamp = utc_slug("%Y-%m-%d_%H%M%S")
    for n in range(1, 100):
        d = root / (f"{kind}-{stamp}" if n == 1 else f"{kind}-{stamp}-{n}")
        try:
            d.mkdir(parents=True)
        except FileExistsError:
            continue
        return d
    raise RuntimeError("не удалось создать папку сессии: %s-%s" % (kind, stamp))


SID_RE = re.compile(r"[\w][\w.-]*\Z")


def session_dir(cwd: str, sid: str) -> Path:
    """Папка сессии строго внутри `Workspaces/`. Имя вида `../../x` её не покидает.

    Идентификатор приходит из командной строки и из формы панели; без проверки он
    становился частью пути, и сессия читалась и писалась где угодно рядом с проектом.
    """
    if not SID_RE.match(sid or "") or ".." in sid:
        raise ValueError(f"недопустимый идентификатор сессии: {sid!r}")
    return Path(cwd) / "Workspaces" / sid


def load_session(cwd: str, sid: str) -> dict:
    try:
        f = session_dir(cwd, sid) / "session.json"
    except ValueError:
        return {}
    try:
        return json.loads(f.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def save_session(cwd: str, sid: str, data: dict) -> None:
    d = session_dir(cwd, sid)
    d.mkdir(parents=True, exist_ok=True)
    write_text_atomic(d / "session.json",
                      json.dumps(data, ensure_ascii=False, indent=1))


def grill_method(cwd: str = "") -> str:
    """Метод разбора замысла — из навыка `aurora-grill`, а не из копии в промпте.

    Навык лежит в ките и ставится вместе с остальными: одну инструкцию читают и модель
    в панели, и ассистент в чате. Копия в промпте разошлась бы с ней на первой же правке,
    и никто бы не заметил, какая из двух настоящая.
    """
    for base in (os.path.join(cwd, ".aurora", "skills"),
                 os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                              "skills")):
        path = os.path.join(base, "aurora-grill", "SKILL.md")
        if os.path.isfile(path):
            text = read_text_file(path, 12_000)
            # Шапку навыка модели читать незачем: она про то, как навык находят.
            body = body_of(text).strip()
            return body + "\n\n---\n\n"
    return ""


TASK_FIELD_NAMES = ("project", "type", "assignee", "labels", "components", "epic")    # = make_kinds.TASK_FIELDS


def parse_task_fields(items) -> tuple:
    """`--task-field ПОЛЕ=ЗНАЧЕНИЕ` → ({поле: значение}, причина отказа). Метки и компоненты — через запятую, списком;
    пустое значение — поле не задано."""
    out = {}
    for item in items or []:
        field, sep, value = str(item).partition("=")
        field = field.strip()
        if not sep or field not in TASK_FIELD_NAMES:
            return {}, f"--task-field «{str(item)[:60]}»: нужно ПОЛЕ=ЗНАЧЕНИЕ, поле — одно из {', '.join(TASK_FIELD_NAMES)}"
        value = " ".join(value.split())
        if value:
            out[field] = [x.strip() for x in value.split(",") if x.strip()] if field in ("labels", "components") else value
    return out, ""


def make_spec(cwd: str, kind: str, deliverable: bool = False) -> dict:
    """Настройки типа артефакта из конфига проекта — с проверкой обязательного.

    `deliverable` — режим поставляемого документа: его разрешает сам вид (`deliverable: true`), а результат
    всегда ложится в `Deliverables/work`, а не в папку вида. Шаблон и его файл проверяются как обычно.
    """
    rec = (MK.read_kinds(cwd) or {}).get(kind)
    if not rec:
        return {"error": f"типа артефакта «{kind}» нет в aurora.config.yaml"}
    if deliverable:
        if not MK.is_deliverable(rec):
            return {"error": f"вид «{kind}» не объявлен как поставляемый: deliverable: true"}
        rec = dict(rec)
        rec["out"] = "Deliverables/work"
        rec["deliverable"] = "true"
    why = MK.template_problem(cwd, rec)
    if why:
        return {"error": f"у типа «{kind}» {why}"}
    if not rec.get("out"):
        return {"error": f"у типа «{kind}» не указана папка результата — некуда класть"}
    why = MK.out_problem(rec["out"])
    if why:
        return {"error": f"у типа «{kind}» папка результата не годится: {why}"}
    return rec


DELIVERABLE_VERSION = re.compile(r"[0-9][\w.\-]*\Z")


def deliverable_problem(doc: str, version: str) -> str:
    r"""Почему имя или версия поставляемого документа не годятся. Пусто — годятся.

    Имя становится частью пути `Deliverables/work/<doc>_v<version>.md`, поэтому `..`, `/`, `\` и всё, что
    `safe_part` молча переписал бы, — отказ: имя не должно меняться при записи.
    """
    from aurora_common import safe_part
    if not doc:
        return "`--deliverable` требует `--doc`: имя поставляемого документа"
    if any(mark in doc for mark in ("..", "/", "\\")):
        return "имя документа не должно содержать `..`, `/` или `\\`"
    if version:
        if not DELIVERABLE_VERSION.match(version) or any(mark in version for mark in ("..", "/", "\\")):
            return "версия должна начинаться с цифры и не содержать путь: `^[0-9][\\w.\\-]*$`"
    for value, label in ((doc, "имя документа"), (version, "версия")):
        if value and safe_part(value) != value:
            return f"{label} «{value}» нельзя записать без изменений"
    return ""


def deliverable_args(a, cwd: str) -> tuple:
    """→ (doc, version, ошибка) для `agent:make`: правила `--deliverable` до `run_make`.

    Продолжение сессии берёт имя и версию из неё: CLI-значения могут быть пустыми, но если названы —
    должны совпасть с сессией, иначе документ сменил бы имя посреди работы.
    """
    doc = str(getattr(a, "doc", "") or "").strip()
    version = str(getattr(a, "version", "") or "").strip()
    deliverable = bool(getattr(a, "deliverable", False))
    sid = str(getattr(a, "session", "") or "").strip()
    if (doc or version) and not deliverable:
        return "", "", "--doc и --version работают только с --deliverable"
    if not deliverable:
        return "", "", ""
    session = load_session(cwd, sid) if sid else {}
    if session:
        sdoc = str(session.get("doc") or "")
        sver = str(session.get("version") or "")
        if not bool((session.get("spec") or {}).get("deliverable")):
            return "", "", (f"сессия {sid} собрана без --deliverable: "
                             "продолжать её поставляемым документом нельзя")
        if doc and doc != sdoc:
            return "", "", f"сессия уже собрана как {sdoc}_v{sver}"
        if version and version != sver:
            return "", "", f"сессия уже собрана как {sdoc}_v{sver}"
        return sdoc, sver, ""
    why = deliverable_problem(doc, version)
    if why:
        return "", "", why
    return doc, version or "1.0", ""


PMI_STATUSES = ("agreed", "implemented")


def pmi_requirements(cwd: str) -> list[dict]:
    """Принятые в работу требования: [{"id": "REQ-001", "title": "...", "names": [...]}].

    Читает карточки `AuroraKnowledgeDB/Requirements/**/*.md` и берёт те, у кого `req_status` из
    `PMI_STATUSES` (согласовано или уже реализуется). Нет каталога — пустой список, а не падение:
    у проекта может быть другое имя базы.
    `names` — id и имя файла: документ может сослаться на требование любым из них.
    """
    from aurora_common import frontmatter
    base = os.path.join(cwd, "AuroraKnowledgeDB", "Requirements")
    if not os.path.isdir(base):
        return []
    out = []
    for dirpath, _dirs, files in os.walk(base):
        for name in sorted(files):
            if not name.endswith(".md"):
                continue
            full = os.path.join(dirpath, name)
            if link_escapes(full):          # ссылка на файл вне проекта — не требование проекта
                continue
            try:
                text = open(full, encoding="utf-8", errors="ignore").read()
            except OSError:
                continue
            fm = frontmatter(text)
            if str(fm.get("req_status") or "").strip().lower() not in PMI_STATUSES:
                continue
            stem = Path(name).stem
            req_id = str(fm.get("req_id") or "").strip()
            if not req_id:
                m = re.search(r"REQ[-_ ]?(\d+)", stem, re.I)
                req_id = f"REQ-{m.group(1)}" if m else stem
            title = str(fm.get("title") or "").strip() or stem
            out.append({"id": req_id, "title": title,
                        "names": list(dict.fromkeys([req_id, stem]))})
    return sorted(out, key=lambda req: req["id"])


def requirement_mentioned(text: str, req: dict) -> bool:
    """Назван ли пункт проверки в тексте: id (`REQ-001`) или имя карточки, целым словом.

    Совпадение по подстроке считало бы `REQ-001` покрытым в `REQ-0010`: у ПМИ это разные пункты.
    """
    hay = str(text or "")
    for token in req.get("names") or [req.get("id") or ""]:
        token = str(token or "").strip()
        if len(token) < 3:
            continue
        if re.search(r"(?<![\w-])" + re.escape(token) + r"(?![\w-])", hay, re.I):
            return True
    return False


def pmi_coverage(cwd: str, text: str) -> dict:
    """Детерминированное покрытие ПМИ: сколько принятых в работу требований названо в тексте.

    → {"required": n, "covered": k, "missing": ["REQ-002"]}. Это не замена критику, а страховка:
    критик может пропустить пункт, а счёт по тексту один и тот же при любом ответе модели.
    """
    reqs = pmi_requirements(cwd)
    missing = [req["id"] for req in reqs if not requirement_mentioned(text, req)]
    return {"required": len(reqs), "covered": len(reqs) - len(missing), "missing": missing}


def pmi_block(cwd: str, kind: str, deliverable: bool) -> str:
    """Блок для критика; пусто для не-ПМИ, текст без требований для ПМИ.

    Покрытие проверяют двое: критик теми же ремонтами, что и остальные замечания, и счёт по тексту
    (`pmi_coverage`) на записи. Критик видит список требований, счёт не зависит от его ответа.
    """
    if not (deliverable and str(kind or "").strip() == "pmi"):
        return ""
    reqs = pmi_requirements(cwd)
    head = ("Согласованные требования (req_status: agreed). Требования в работе\n"
            "(req_status: implemented) проверяются так же. У каждого должен быть хотя бы\n"
            "один пункт проверки в ПМИ. Если пункта нет, верни issue с id требования.")
    if not reqs:
        return head + "\n\nкарточки требований не найдены — проверять покрытие не по чему, сборку не блокируй."
    return head + "\n\n" + "\n".join(f"- {req['id']}: {req['title']}" for req in reqs)


def request_asks(cwd: str, st: dict, spec: dict) -> dict:
    """Что аналитик приложил и назвал в задаче. → {extra: блок в задание, mcp: серверы}.

    Разбор упоминаний — одно правило на движок (`request_context`): `@путь` — файл или
    папка проекта, `/имя` — навык, `@имя` MCP-сервера — сервер подключается сразу; вложения
    панели приходят путями в `--context`. Навык, чей метод планировщик и так применяет
    (`aurora-grill`), второй раз в задание не кладём.
    """
    sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
    import request_context as RC
    servers = list((AG.mcp_config(cwd, with_aurora=True).get("mcpServers") or {}))
    text = "\n".join([st.get("idea", "")] + [rd.get("answers", "") for rd in st.get("rounds", [])])
    found = RC.mentions(text, cwd, servers)
    block, notes = RC.read_context(cwd, st.get("context", []) + found["files"])
    skills = [s for s in found["skills"] if os.path.basename(os.path.dirname(s[1])) != "aurora-grill"]
    for note in notes:
        say(f"  контекст: {note}")
    if found["files"] or st.get("context"):
        say(f"  контекст: файлов и папок {len(set(st.get('context', []) + found['files']))}")
    if found["skills"]:
        say("  навыки: " + ", ".join("/" + s[0] for s in found["skills"]))
    kind_mcp = [s.strip() for s in re.split(r"[,\s]+", str(spec.get("mcp") or "")) if s.strip()]
    mcp = list(dict.fromkeys(found["mcp"] + [s for s in kind_mcp if s in servers]))
    if mcp:
        say("  MCP сразу: " + ", ".join(mcp))
    return {"extra": block + RC.skills_block(skills), "mcp": mcp}


def template_block(template: str, budget: int, skeleton_ok: bool) -> tuple:
    """→ (текст шаблона для промпта, заголовки шаблона).

    Раньше в промпт шёл `template[:8000]`: общие шаблоны US и AC (25 КБ) обрезались на
    четверти, и ни воркер, ни критик не видели разделов «Acceptance criteria» и «How to
    demo» — форма не проверялась никем. Теперь шаблон идёт целиком. Если он занимает
    больше трети самого узкого окна кольца (`budget`, 0 — окна не объявлены), тем, кому
    нужны разделы, а не их инструкции (планировщик, критик), отдаём скелет: все
    заголовки по порядку. Воркеру нужны инструкции разделов, поэтому он получает
    шаблон целиком, а если тот не влезает — `fits` откажет вслух, а не обрежет молча.
    Что ушло в модель на самом деле, проверяет `form_lost` — по готовому сообщению.
    """
    scan = MK.template_scan(template)
    heads = [h for h, _ in scan]
    text = template
    if skeleton_ok and budget and len(template) > budget // 3 and heads:
        lines = [h + (" — ОПЦИОНАЛЬНО" if opt else "") for h, opt in scan]
        note = ("(шаблон велик для окна модели — ниже его скелет: все разделы по порядку"
                + ("; в заголовках «{{…}}» подставляется название по смыслу"
                   if any("{{" in h for h in heads) else "") + ")\n")
        text = note + "\n".join(lines)
    return text, heads


def form_lost(content: str, text: str, heads: list) -> list:
    """Что из формы шаблона НЕ дошло до модели: сверка с ГОТОВЫМ сообщением роли.

    Блок шаблона обязан войти в сообщение целиком (иначе подмена шаблона в промпте,
    лишний срез, забытый `{template}` прошли бы незамеченными), а все заголовки —
    лежать внутри блока, а не быть случайно найденными в плане или паке."""
    lost = [h for h in heads if h not in text]
    if text and text not in content:
        return heads or ["(шаблон целиком)"]
    return lost


def heading_matcher(heading: str) -> re.Pattern:
    """Заголовок шаблона как образец: «{{…}}» — место под название по смыслу.

    Шаблоны пишут разделы с подстановкой («### Основной сценарий{{. Название исхода}}»),
    и модель заполняет её своим названием. Требовать дословный `{{…}}` в готовом
    документе значило бы требовать остаток шаблона — его же запрещает `form_residue`."""
    parts = []
    for i, part in enumerate(re.split(r"\{\{[^{}\n]*\}\}", heading)):
        if i:
            parts.append(".+")
        parts.append("".join(r"\s+" if ch.isspace() else re.escape(ch) for ch in part))
    return re.compile("".join(parts).strip() + r"\s*\Z", re.IGNORECASE)


def final_form_problems(cwd: str, spec: dict, text: str, draft: str = "") -> list[dict]:
    """Нарушения формы финального текста. Пусто: форма принята.

    Это последний предохранитель перед записью: финальный писатель мог вернуть текст без
    обязательного раздела, с остатками шаблона или со служебными разделами, которые пишет
    движок. Проверка детерминированная и смотрит ровно то, что уйдёт в файл."""
    from aurora_common import (MADE_MARK, clean_copy, form_residue, link_refs,
                               production_headings)
    problems: list[dict] = []

    def add(code: str, detail: str) -> None:
        problems.append({"code": code, "detail": " ".join(str(detail).split())[:300]})

    # Шаблон проверяем до текста: удалённый или опустевший файл иначе молча даст
    # `template_scan("") == []`, и форма «примет» документ без единого раздела.
    why = MK.template_problem(cwd, spec)
    if why:
        add("template-problem", why)
        return problems
    raw = str(text or "").lstrip("\ufeff")
    if MADE_MARK in raw:
        add("made-mark", MADE_MARK)
    if re.match(r"\A---[ \t]*\r?\n(?s:.*?\n)---[ \t]*(?:\r?\n|\Z)", raw):
        add("frontmatter", "ответ модели начинается с YAML-шапки")
    clean = clean_copy(raw)
    if not clean.strip():
        add("empty-body", "выше границы чистовика нет текста")
        return problems
    template = read_text_file(os.path.join(cwd, spec["template"]), MK.TEMPLATE_LIMIT + 1)
    scan = MK.template_scan(template)
    # Служебные заголовки запрещены, кроме тех, что объявил сам шаблон: у карточки
    # требования есть настоящий раздел «Уточнения», и форма важнее общего правила.
    allowed = {re.sub(r"\s+", " ", re.sub(r"^#{1,6}[ \t\u00a0]+", "", head)).strip().casefold()
               for head, _opt in scan}
    for line in production_headings(raw, loose=False):
        title = re.sub(r"\s+", " ", re.sub(r"^#{1,6}[ \t\u00a0]+", "", line)).strip().casefold()
        if title in allowed:
            continue
        add("service-head", line)
    left = form_residue(clean)
    if left:
        add("template-residue", ", ".join(left[:5]))
    doc_heads = [line.strip() for line in clean.splitlines()
                 if re.match(r"^#{1,6}[ \t]+\S", line.strip())]
    pos = 0
    for head, optional in scan:
        if optional:
            continue
        matcher = heading_matcher(head)
        found = next((i for i in range(pos, len(doc_heads)) if matcher.match(doc_heads[i])), None)
        if found is not None:
            pos = found + 1
            continue
        earlier = next((i for i in range(0, pos) if matcher.match(doc_heads[i])), None)
        add("heading-order" if earlier is not None else "missing-heading", head)
    body_lines = [line.strip() for line in clean.splitlines()
                  if line.strip() and not re.match(r"^#{1,6}[ \t]", line.strip())]
    if not any(len(line) >= 40 for line in body_lines):
        add("empty-body", "нет содержательной строки длиннее 40 знаков")
    if draft:
        lost = [ref for ref in dict.fromkeys(link_refs(draft))
                if not re.search(r"\[\[" + re.escape(ref) + r"(?:#[^\]|]*)?(?:\|[^\]]*)?\]\]",
                                 clean)]
        if lost:
            add("lost-link", ", ".join(f"[[{ref}]]" for ref in lost[:5]))
    todo = re.search(r"\b(TODO|TBD)\b", clean)
    if todo:
        add("todo", todo.group(0))
    return problems


def legacy_ready_state(cwd: str, st: dict, *, synthetic_final: bool = False) -> bool:
    """Действительно ли старый артефакт готов без финальной сборки.

    До B2 `checked` значил «Момус прошёл», но старый движок ставил его и при замечаниях
    критика: `ready` там зависел ещё и от `issues`. Поэтому одного `checked` без
    `finalizing` мало: старый `critic_rejected` или файл со `status: draft` готовыми не
    были и не должны становиться ими задним числом."""
    stages = st.get("stages") or {}
    if not stages.get("checked"):
        return False
    # Старый путь `run_make` дописывает `finalizing` из `checked` для совместимости шапки.
    # Это не финальная сборка, поэтому явное решение `legacy_ready` его не отменяет.
    if stages.get("finalizing") and not synthetic_final:
        return False
    if st.get("issues") or st.get("final_check") == "critic_rejected":
        return False
    path = str(st.get("path") or "")
    if path:
        head = read_text_file(os.path.join(cwd, path), 3000)
        status = re.search(r"^status:\s*[\"']?([A-Za-z_-]+)", head, re.M)
        if status and status.group(1).strip().lower() != "ready":
            return False
        review = re.search(r"^review_issues:\s*(\d+)", head, re.M)
        if review and int(review.group(1)) > 0:
            return False
    return True


def pack_budget_args(cfg: dict, template: str, extra: str, idea: str, name: str) -> tuple:
    """→ (аргументы ctx_pack, отказ). Бюджет пака с учётом того, что уйдёт воркеру вместе с ним.

    Окна не объявлены (ни у кого) — аргументов нет: движок чужих пределов не выдумывает.
    Объявлены: из самого узкого окна вычитаем шаблон целиком, промпт воркера, дополнения и
    запас (8000 знаков) на шапку пака и план. Если шаблон не умещается даже в САМОЕ
    широкое окно кольца (а все окна объявлены) — отказ, называющий шаблон: иначе воркер упрёрся бы в `fits`
    с общей фразой про запрос."""
    wins = [b.get("context") or 0 for b in cfg.get("backends") or []]
    if not any(w > 0 for w in wins):
        return [], ""
    base = len(template) + len(PROMPT_MAKE_WRITE) + len(extra) + len(idea)
    if all(w > 0 for w in wins):
        widest = max(wins)
        have = int((widest - AG.ANSWER_ROOM) * AG.CHARS_PER_TOKEN)
        if have < base + MIN_PACK:
            need = int(-(-(base + MIN_PACK) // AG.CHARS_PER_TOKEN)) + AG.ANSWER_ROOM
            return [], (f"шаблон «{name}» ({len(template)} знаков) не помещается в окно моделей: "
                        f"самое широкое {widest} токенов, а воркеру с шаблоном целиком и "
                        f"минимальным паком нужно ≈{need} — нужна модель с окном ≥ {need} "
                        f"токенов или более короткий шаблон")
    room = AG.prompt_budget_safe(cfg, reserve_chars=base + 8000)    # 8000 — шапка пака и план; 2,2 знака на токен у кириллицы
    return ["--budget", str(max(room, MIN_PACK))], ""


def split_pack_for_budget(pack: str, budget: int) -> list:
    """Разбить пак на части по карточкам (`## имя`) так, чтобы каждая часть не длиннее budget.

    Одна карточка длиннее бюджета режется по строкам — иначе целая часть не влезла бы в окно,
    и запрос упал бы на `fits`, как до этой правки. Порядок частей сохраняется: планировщик
    читает их в том же порядке, в каком пак был собран."""
    if budget <= 0:
        return [pack]
    cards = re.split(r"(?m)(?=^## )", pack or "")
    parts, cur = [], ""
    for card in cards:
        if not card.strip():
            continue
        if len(card) > budget:
            # одна большая: дорезать текущую часть, затем резать карточку по строкам
            if cur:
                parts.append(cur)
                cur = ""
            start = 0
            while start < len(card):
                piece = card[start:start + budget]
                if start + budget < len(card):
                    nl = piece.rfind("\n")
                    if nl > 0:
                        piece = piece[:nl + 1]
                parts.append(piece)
                start += len(piece)
        elif cur and len(cur) + len(card) > budget:
            parts.append(cur)
            cur = card
        else:
            cur += card
    if cur.strip():
        parts.append(cur)
    return [p for p in parts if p.strip()] or [pack[:budget]]


def compact_make_pack(cfg: dict, pack: str, idea: str, budget: int, call, deadline: float = 0) -> tuple:
    """Большой пак — порциями к модели: каждая часть получает свой конспект, вместо них идёт
    один короткий пак. → (новый пак, «сколько частей», текст отказа).

    Возвращает то же пак без изменений, если он уже влезает. Это не срез по длине: выброшенных
    карточек нет — содержимое каждой части модель выбирает по задаче и пересказывает с опорой,
    а планировщик дальше работает с конспектами, а не с целой пачкой."""
    if budget <= 0 or len(pack or "") <= budget:
        return pack, 0, ""
    # Части берём вдвое мельче окна: одна часть на полокна отвечает заметно быстрее, а сумма
    # конспектов всё равно остаётся меньше пака. Мельче 40 тыс. знаков не дробим — накладные расходы.
    chunk_budget = budget // 2 if budget >= 40000 else budget
    chunks = split_pack_for_budget(pack, chunk_budget)
    if len(chunks) < 2:
        return pack, 0, ""
    # Сумма конспектов заранее меньше исходного пака: 0.8 бюджета, и не более одного куска на часть.
    cap = max(600, int(budget * 0.8 / len(chunks)))
    import time as _time

    def note_of(chunk: str, i: int, total: int, depth: int = 0) -> tuple:
        """Конспект куска; не вышло — делим кусок и пробуем мельче. → (текст, причина отказа)."""
        prompt = PROMPT_PACK_COMPACT.format(idea=idea, part=i, total=total, cap=cap, pack=chunk)
        # Свой срок на каждую часть: общий срок прогона к этому месту может быть уже наполовину
        # израсходован, и вторая часть получала «дедлайн исчерпан», хотя шлюз жив (живой прогон 01.11).
        part_secs = AG.call_budget(cfg, "planner") if (cfg or {}).get("request_timeout") else 300.0
        r = call(cfg, "planner", [{"role": "user", "content": prompt}],
                 deadline=max(deadline, _time.time() + part_secs))
        note = (r.get("text") or "").strip() if r.get("ok") else ""
        if note:
            return note[:cap], ""
        # Кусок не осилен (шлюз оборвал связь, модель не успела): режем его мельче и пробуем ещё.
        # Так частичная неудача не отменяет всю работу — иначе живой прогон 01.11 падал на второй части
        # из трёх из-за таймаута шлюза, хотя первая уже была готова.
        if depth < 2 and len(chunk) > 4000:
            halves = split_pack_for_budget(chunk, max(2000, len(chunk) // 2))
            if len(halves) > 1:
                got = []
                for j, half in enumerate(halves, 1):
                    text, why = note_of(half, j, len(halves), depth + 1)
                    if why:
                        return "", why
                    got.append(text)
                return "\n\n".join(got), ""
        why = model_fail_note(r) if 'model_fail_note' in globals() else str(r)
        return "", (f"конспект части {i} из {total} не получен: {why}" if not r.get("ok")
                    else f"конспект части {i} из {total} пустой")

    notes = []
    for i, chunk in enumerate(chunks, 1):
        note, why = note_of(chunk, i, len(chunks))
        if why:
            return "", 0, why
        notes.append(f"## Конспект части {i} из {len(chunks)}\n\n" + note)
    return "\n\n".join(notes), len(chunks), ""


MIN_PACK = 3000                # меньше этого пак бесполезен: пусть лучше уступит шаблону


def pack_refusal(out: str) -> str:
    """Текст отказа сборки пака для человека: ответ `ctx_pack` — с начала, прочее — хвост.

    Отказ движка («в базе этого нет: …») говорит главное в первых словах, а длинный хвост с
    «Скрыто по доверию» срезал именно их. У сбоя запуска (трассировка) важен, наоборот, конец."""
    out = (out or "").strip()
    if not out:
        return "пак не собран"
    return out[:600] if out.startswith("ctx_pack:") else out[-300:]


def make_plan_steps(template: str, plan_text: str = "", limit: int = 12) -> list[dict]:
    """Разделы шаблона как пункты плана. Нужны до первого вызова писателя."""
    heads = MK.template_headings(template)
    sections = [h for h in heads if h.startswith("##")]
    if not sections:
        sections = heads
    steps = []
    for i, heading in enumerate(sections[:max(1, limit)], 1):
        title = re.sub(r"^#{1,6}\s+", "", heading).strip()
        title = re.sub(r"\s+—\s+ОПЦИОНАЛЬНО$", "", title).strip()
        if not title:
            continue
        steps.append({"id": f"section-{i}", "title": title[:160],
                      "brief": "Проверить раздел шаблона", "section": title[:160]})
    if not steps:
        for i, line in enumerate([x.strip() for x in str(plan_text or "").splitlines()
                                  if re.match(r"^\d+[.)]\s+\S", x.strip())][:limit], 1):
            title = re.sub(r"^\d+[.)]\s+", "", line).strip()
            steps.append({"id": f"step-{i}", "title": title[:160],
                          "brief": "Пункт плана", "section": ""})
    if not steps:
        steps = [{"id": "step-1", "title": "Что входит", "brief": "Границы документа",
                  "section": ""},
                 {"id": "step-2", "title": "Основное содержание", "brief": "Разделы документа",
                  "section": ""},
                 {"id": "step-3", "title": "Проверка", "brief": "Как проверить результат",
                  "section": ""}]
    return steps[:max(1, limit)]


def normalize_make_steps(raw, fallback: list[dict], limit: int = 12) -> list[dict]:
    """Ответ планировщика или критика → безопасный список пунктов плана."""
    items = raw if isinstance(raw, list) else []
    out, seen = [], set()
    for i, item in enumerate(items[:max(1, limit)], 1):
        if isinstance(item, str):
            item = {"title": item}
        if not isinstance(item, dict):
            continue
        title = " ".join(str(item.get("title") or item.get("section") or "").split())[:160]
        if not title:
            continue
        ident = str(item.get("id") or f"step-{i}").strip()
        ident = re.sub(r"[^\w.-]+", "-", ident, flags=re.UNICODE).strip("-._") or f"step-{i}"
        if ident in seen:
            ident = f"{ident}-{i}"
        seen.add(ident)
        status = str(item.get("status") or "pending")
        if status not in ("pending", "done", "partial", "failed", "not_checked", "blocked",
                          "running", "skipped"):
            status = "pending"
        out.append({
            "id": ident,
            "title": title,
            "brief": " ".join(str(item.get("brief") or item.get("note") or "").split())[:800],
            "section": " ".join(str(item.get("section") or "").split())[:160],
            "status": status,
        })
    if out:
        return out
    return [dict(step) for step in fallback[:max(1, limit)]]


def critic_step_statuses(verdict: dict, plan: dict) -> tuple[dict, dict]:
    """Вердикт критика по пунктам плана: без разметки честно «не проверено»."""
    raw = verdict.get("steps") if isinstance(verdict, dict) else []
    by_id, by_title = {}, {}
    for i, item in enumerate(raw if isinstance(raw, list) else [], 1):
        if not isinstance(item, dict):
            continue
        status = str(item.get("status") or "not_checked")
        if status not in ("done", "partial", "failed", "not_checked", "blocked"):
            status = "not_checked"
        entry = (status, " ".join(str(item.get("note") or "").split())[:400])
        if item.get("id"):
            by_id[str(item["id"])] = entry
        title = " ".join(str(item.get("title") or item.get("section") or "").split())
        if title:
            by_title[title.casefold()] = entry
        by_id.setdefault(f"#{i}", entry)
    statuses, notes = {}, {}
    for step in plan.get("steps") or []:
        key = str(step.get("id"))
        entry = by_id.get(key)
        if not entry and step.get("section"):
            entry = by_title.get(str(step["section"]).casefold())
        status, note = entry or ("not_checked", "критик не разметил пункт")
        statuses[key] = status
        notes[key] = note
    return statuses, notes


def make_draft_score(verdict: dict, momus: dict, text: str) -> dict:
    """Детерминированная оценка версии: не даёт затереть хороший черновик худшим."""
    verdict = verdict if isinstance(verdict, dict) else {}
    momus = momus if isinstance(momus, dict) else {}
    issues = len([x for x in verdict.get("issues") or [] if str(x).strip()])
    coverage = verdict.get("coverage") if isinstance(verdict.get("coverage"), dict) else {}
    filled = sum(1 for value in coverage.values()
                 if str(value).strip() and str(value).strip() != "пробел")
    unsupported = int(momus.get("unsupported") or 0) if momus.get("ok") else 0
    sections = len(re.findall(r"^#{1,6}\s+\S", str(text or ""), re.M))
    score = ((100 if verdict.get("ok") and not issues else 0)
             - 12 * issues + 8 * filled - 20 * unsupported + min(20, sections))
    return {"score": score, "issues": issues, "filled": filled,
            "unsupported": unsupported, "sections": sections}


def momus_report_text(momus: dict, limit: int = 8000) -> str:
    """Текст Момуса для критика и отчёта: утверждения без опоры, не весь служебный лог."""
    data = momus if isinstance(momus, dict) else {}
    if not data.get("ok"):
        return data.get("why") or "Момус не дал вердикта"
    return str(data.get("text") or data.get("report") or "")[:limit]


def make_report_data(run, st: dict, settings: dict, *, status: str, reason: str = "",
                     usage=None, elapsed: float = 0) -> dict:
    """Данные отчёта без промптов, пака и ключей."""
    manifest = run.manifest()
    plan = run.plan()
    mo = st.get("momus") or {}
    timing = None
    try:
        import timing as T
        paused_ms = (run.paused_total_ms() if hasattr(run, "paused_total_ms")
                     else int((run.state() or {}).get("paused_ms") or 0))
        timing = T.legacy_timing(elapsed, None, other_ms=paused_ms)
    except Exception:  # noqa: BLE001 — отчёт важнее разбивки времени
        pass
    return {
        "schema": 1,
        "sid": run.sid,
        "kind": st.get("kind") or run.kind,
        "title": (st.get("spec") or {}).get("title") or run.title,
        "status": status,
        "reason": str(reason or "")[:1000],
        "artifact": st.get("path") or (manifest.get("artifact") or {}).get("path", ""),
        "report_md": (manifest.get("report") or {}).get("md", ""),
        "plan": plan,
        "questions": MS.current_questions(st),
        "stages": st.get("stages") or {},
        "issues": list(st.get("issues") or []),
        "momus": {"ok": bool(mo.get("ok")), "clean": bool(mo.get("clean")),
                  "unsupported": int(mo.get("unsupported") or 0),
                  "why": str(mo.get("why") or "")},
        "deliverable": ({"doc": st.get("doc") or "", "version": st.get("version") or ""}
                        if (st.get("spec") or {}).get("deliverable") else {}),
        "pmi_coverage": st.get("pmi_coverage") or {},
        "gaps": list(st.get("gaps") or []),
        "assumptions": list(st.get("assumptions") or []),
        "attempts": manifest.get("attempts") or [],
        "drafts": [{k: v for k, v in d.items() if k != "text"}
                   for d in manifest.get("drafts") or []],
        "best": manifest.get("best") or {},
        "metrics": (usage.summary() if usage is not None else {}),
        "elapsed_seconds": round(float(elapsed or 0), 2),
        "timing": timing,
        "settings": {k: v for k, v in settings.items() if k != "report_dir"},
        "created": MS.utc_now(),
    }


def manager_report_markdown(data: dict) -> str:
    """Отчёт руководителю: что сделали, чем закончилось, сколько это заняло."""
    status = str(data.get("status") or "")
    title = str(data.get("title") or data.get("sid") or "Артефакт")
    lines = [f"# Отчёт о производстве: {title}", "",
             f"- Сессия: `{data.get('sid')}`",
             f"- Вид: `{data.get('kind')}`",
             f"- Статус: **{status}**",
             f"- Артефакт: `{data.get('artifact') or 'не создан'}`",
             f"- Отчёт создан: {data.get('created')}", ""]
    if data.get("reason"):
        lines += ["## Почему работа остановлена", "", str(data["reason"]), ""]
    deliv = data.get("deliverable") or {}
    if deliv:
        lines += ["## Поставляемый документ", "",
                  f"- Имя: `{deliv.get('doc')}_v{deliv.get('version')}.md`",
                  "- Статус: `draft` до человеческой приёмки и `ship:release`; "
                  "автоматическая сборка `ready` не ставит.", ""]
    cov = data.get("pmi_coverage") or {}
    if cov.get("required"):
        lines += ["## Покрытие ПМИ", "",
                  f"- Требований: {cov.get('required')}",
                  f"- Названо в документе: {cov.get('covered')}", ""]
        if cov.get("missing"):
            lines += ["Без пункта проверки: "
                      + ", ".join(f"`{req}`" for req in cov["missing"])
                      + ".", ""]
    lines += ["## Итог", ""]
    if status == "done":
        lines.append("Документ собран и прошёл проверки. Можно открывать и передавать.")
    elif status == "planning":
        questions = data.get("questions") or []
        lines.append("Планировщик ждёт ответы аналитика. Работа сохранена.")
        if questions:
            lines += ["", "## Вопросы планировщика", ""]
            for i, q in enumerate(questions, 1):
                if isinstance(q, dict):
                    lines.append(f"{i}. **{q.get('q') or ''}**")
                    if q.get("why"):
                        lines.append(f"   _{q['why']}_")
                    if q.get("rec"):
                        lines.append(f"   → рекомендую: {q['rec']}")
                else:
                    lines.append(f"{i}. {q}")
                lines.append("")
        else:
            lines += ["", "Вопросы не попали в отчёт; они сохранены в журнале сессии."]
    elif data.get("artifact"):
        lines.append("Сохранён лучший полученный черновик. Документ имеет статус draft "
                     "и требует проверки перед передачей.")
    else:
        lines.append("Содержательный документ не создан. Сохранены план и причина.")
    lines.append("")
    steps = data.get("plan", {}).get("steps") or []
    if steps:
        lines += ["## План и проверки", "", "| Пункт | Статус | Замечание |", "|---|---|---|"]
        for step in steps:
            lines.append(f"| {step.get('title') or step.get('id')} | "
                         f"{step.get('status') or 'pending'} | "
                         f"{step.get('check_note') or ''} |")
        lines.append("")
    issues = data.get("issues") or []
    if issues:
        lines += ["## Замечания критика", ""] + [f"- {x}" for x in issues] + [""]
    mo = data.get("momus") or {}
    if mo.get("ok"):
        lines += ["## Момус", ""]
        lines.append("Чисто." if mo.get("clean")
                     else f"Без опоры: {mo.get('unsupported', 0)} утверждений. "
                          "Они перечислены в документе и требуют проверки.")
        lines.append("")
    elif mo.get("why"):
        lines += ["## Момус", "", f"Проверка не завершена: {mo.get('why')}", ""]
    gaps = data.get("gaps") or []
    if gaps:
        lines += ["## Чего не хватает", ""] + [f"- {x}" for x in gaps] + [""]
    metrics = data.get("metrics") or {}
    if metrics:
        lines += ["## Ресурсы", "",
                  f"- Время: {data.get('elapsed_seconds', 0)} с",
                  f"- Вызовов модели: {metrics.get('calls', 0)}",
                  f"- Токены: вход {metrics.get('tokens_in', 0)}, "
                  f"выход {metrics.get('tokens_out', 0)}"
                  + (" (оценка/нет данных)" if metrics.get("tokens_estimated") else ""),
                  f"- Модели: {', '.join(metrics.get('models') or []) or 'нет данных'}",
                  f"- Запасные модели: {metrics.get('fallbacks', 0)}",
                  f"- Ошибки: {metrics.get('errors', 0)}", ""]
    lines += ["## Для руководителя", "",
              "Документ собран по базе знаний проекта. Если статус draft, перед передачей "
              "нужно разобрать замечания и утверждения без опоры, перечисленные выше.", ""]
    return "\n".join(lines)


def write_run_report(run, st: dict, settings: dict, *, status: str, reason: str = "",
                     usage=None, elapsed: float = 0) -> dict:
    data = make_report_data(run, st, settings, status=status, reason=reason,
                            usage=usage, elapsed=elapsed)
    md = manager_report_markdown(data)
    report = run.write_report(data, manager_md=md, artifact_path=st.get("path") or "")
    data["report_md"] = report.get("md", "")
    st["report"] = report
    st["metrics"] = data.get("metrics") or {}
    st["timing"] = data.get("timing")
    if data.get("timing"):
        try:
            run.update_state(timing=data["timing"])
        except Exception:  # noqa: BLE001 — отчёт уже записан
            pass
    return report


def adapter_tool_note(result: dict) -> str:
    """Почему вызов с инструментами остался без Pydantic AI — коротко для журнала.

    Причина уже есть в `bypass` или в строке лога, но раньше она жила только внутри
    результата вызова. Человеку в панели нужно видеть, что инструменты отключены и
    почему, а не только «модель ответила без инструментов».
    """
    bypass = str(result.get("bypass") or "").strip()
    logs = [str(x) for x in (result.get("log") or [])]
    marker = next((x for x in logs if "Pydantic" in x or "инструмент" in x.lower()), "")
    why = bypass or marker
    if not why:
        return ""
    if len(why) > 300:
        why = why[:300].rstrip() + "…"
    model = str(result.get("model") or "").strip()
    head = f"{model}: " if model else ""
    where = ""
    try:
        home = str(AG.RT.HOME)
        where = f" [AURORA_HOME={AG._shown_path(home)}; python={AG._shown_path(AG._venv_python())}"
        gap = AG.adapter_gap()
        if gap:
            where += f"; {gap}"
        where += "]"
    except Exception:  # noqa: BLE001 — диагностика не должна подменять причину отказа
        where = ""
    return (f"{head}Pydantic AI недоступен ({why}); "
            f"инструменты отключены, повторяю без инструментов.{where}")


def run_make(cfg: dict, cwd: str, kind: str, idea: str, sid: str, answers: str,
             force_plan: bool, call=None, momus: bool = True, context=None, links=None,
             task=None, emit=None, doc: str = "", version: str = "",
             deliverable: bool = False) -> dict:
    """Производство артефакта: обогащение → план с вопросами → воркер → критик → Момус.

    Разбито на вызовы, потому что посередине стоит человек: планировщик задаёт вопросы и
    ждёт ответов. Состояние живёт в `Workspaces/<сессия>/session.json` — панель может
    закрыться, браузер упасть, ночь кончиться, а работа продолжится с того же места.
    """
    call = call or AG.call_role
    started = time.time()
    def emit_event(event_kind: str, **fields) -> None:
        if emit is None:
            return
        try:
            emit({"kind": str(event_kind), **fields})
        except Exception:
            pass

    # --- сессия: новая или продолжение
    if sid:
        st = load_session(cwd, sid)
        if not st:
            why = f"сессии {sid} нет — начните заново"
            return {"ok": False, "stage": "error", "status": "error", "why": why,
                    "error": reliability.human_error("session_missing", why,
                                                     "создайте документ заново")}
    else:
        if deliverable:
            why = deliverable_problem(doc, version)
            if why:
                return {"ok": False, "stage": "error", "status": "error", "why": why,
                        "error": reliability.human_error(
                            "make_spec", why,
                            "назовите документ через --doc и повторите запуск")}
        spec = make_spec(cwd, kind, deliverable=deliverable)
        if spec.get("error"):
            why = spec["error"]
            return {"ok": False, "stage": "error", "status": "error", "why": why,
                    "error": reliability.human_error("make_spec", why,
                                                     "исправьте настройки вида артефакта")}
        # Свойства задачи вида без эпика: эпик выбирают у документа (прежнее значение вида в конфиге не действует).
        spec["task"] = {k: v for k, v in (spec.get("task") or {}).items() if k != "epic"}
        # Отпечаток формы: сессия, у которой шаблон изменился посреди работы, не должна
        # продолжать по другой форме. Новая сессия запоминает его до первого вызова модели.
        sha = MK.template_sha(cwd, spec["template"])
        if not sha:
            why = (f"шаблон «{spec['template']}» не читается: "
                   "не удалось снять отпечаток формы")
            return {"ok": False, "stage": "error", "status": "error", "why": why,
                    "error": reliability.human_error(
                        "template_problem", why,
                        "исправьте шаблон вида и повторите запуск")}
        d = make_session_dir(cwd, kind)
        sid = d.name
        st = {"sid": sid, "kind": kind, "idea": idea, "spec": spec,
              "stages": {}, "rounds": [], "plan": "", "started": utc_stamp()}
        st["doc"] = doc
        st["version"] = version or "1.0"
        st["spec"]["deliverable"] = bool(spec.get("deliverable"))
        st["template_sha256"] = sha
        spec["template_sha256"] = sha
    # Версия конвейера: старые сессии писали документ без финальной сборки. `checked` без
    # `finalizing` — это готовая работа прежнего движка, а не новая, брошенная на середине.
    legacy = not st.get("pipeline_version")
    st["pipeline_version"] = 2
    if legacy:
        st["legacy_ready"] = legacy_ready_state(
            cwd, st, synthetic_final=bool(st.get("legacy_ready")))
    # Свойства задачи из окна создания (`--task-field`): сильнее свойств вида, ложатся в блок `task:` шапки документа.
    for field, value in (task or {}).items():
        st["spec"].setdefault("task", {})[field] = value
    # Файлы, папки и вложения аналитика живут в сессии: следующий раунд вопросов и писатель
    # видят то же, что видел планировщик. Новые ссылки при продолжении — добавляются.
    st["context"] = list(dict.fromkeys((st.get("context") or []) + list(context or [])))
    # Паспорт артефакта: с чем он связан (`--from REQ-042`, `--from SPEC-012`). При продолжении
    # сессии новые связи добавляются к прежним, а не заменяют их.
    for field, ids in (links or {}).items():
        have = st.setdefault("links", {}).setdefault(field, [])
        have += [x for x in ids if x not in have]
    # Обращения к роли считаем здесь, в одном месте: в шапку идёт число за всю работу, в том числе за
    # прошлые заходы той же сессии (человек отвечает на вопросы, цепочка продолжается).
    inner_call = call

    def call(*a, **kw):                       # noqa: F811 — тот же вызов, со счётчиком
        st["model_calls"] = int(st.get("model_calls") or 0) + 1
        return inner_call(*a, **kw)

    spec = st["spec"]
    stages = st["stages"]
    settings = MS.pipeline_config(cfg, cwd)
    deadline = started + settings["hard_timeout_seconds"]
    run = MS.make_run(cwd, sid, kind=str(st.get("kind") or kind),
                      title=str(spec.get("title") or st.get("kind") or kind),
                      settings=settings)
    run.create(meta={"kind": str(st.get("kind") or kind),
                     "title": str(spec.get("title") or st.get("kind") or kind),
                     "idea": str(st.get("idea") or idea)})
    usage = MS.UsageCollector()
    pipeline = st.setdefault("pipeline", {})
    had_pipeline = bool(pipeline)
    pipeline.update({"started": MS.utc_now(), "settings": settings,
                     "deadline_seconds": settings["hard_timeout_seconds"]})
    if had_pipeline:
        for key in [k for k in pipeline if str(k).startswith(("attempts_", "last_"))]:
            pipeline.pop(key, None)
    if run.manifest().get("drafts"):
        checked = run.validate_resume()
        pipeline["resume"] = checked
        for version, reason in (checked.get("drafts") or {}).items():
            if reason:
                say(f"  восстановление: черновик v{version} сброшен ({reason})")
    run.update_state(status="running", current="enrichment",
                     kind=str(st.get("kind") or kind),
                     title=str(spec.get("title") or st.get("kind") or kind),
                     started=MS.utc_now())
    if run.control().get("continue"):
        run.set_control(continue_run=False, pause=False, cancel=False)
        pipeline["repairs_done"] = 0
        pipeline.pop("completed_once", None)
        for key in [k for k in pipeline if str(k).startswith(("attempts_", "last_"))]:
            pipeline.pop(key, None)
        st.pop("critic_verdict", None)
        run.event("continue", "работа продолжена после остановки")
    elif pipeline.get("completed_once") and not (
            (st.get("stages") or {}).get("finalizing")
            and (st.get("stages") or {}).get("checked")):
        # Повтор после ошибки или частичного результата: старые счётчики не должны
        # запрещать новую попытку. Готовым считается только документ, прошедший финального
        # писателя и повторного Момуса: `checked` без `finalizing` — работа прежнего движка,
        # и её отдельно закрывает `legacy_ready`.
        pipeline["repairs_done"] = 0
        for key in [k for k in pipeline if str(k).startswith(("attempts_", "last_"))]:
            pipeline.pop(key, None)
        st.pop("critic_verdict", None)
    emit_event("run", sid=sid, status="running", kind=str(st.get("kind") or kind))

    def call(*a, **kw):                       # noqa: F811 — тот же вызов, со счётчиком
        stage = str(kw.pop("_stage", "") or pipeline.get("current") or "")
        attempt = int(kw.pop("_attempt", 1) or 1)
        st["model_calls"] = int(st.get("model_calls") or 0) + 1
        result = inner_call(*a, **kw)
        usage.add(stage, str(a[1] if len(a) > 1 else kw.get("role") or ""), result,
                  attempt=attempt)
        return result

    def stop_now(stage: str) -> dict | None:
        """Пауза, отмена и общий 60-минутный предел проверяются между вызовами."""
        nonlocal deadline
        paused_at = 0.0
        while True:
            ctl = run.control()
            if ctl.get("cancel"):
                run.update_state(status="cancelled", current=stage)
                run.event("cancelled", "работа отменена пользователем", stage=stage)
                return abort("cancelled", "работа отменена пользователем",
                             reliability.human_error("cancelled", "работа отменена",
                                                     "запустите артефакт снова"))
            if not ctl.get("pause"):
                break
            if not paused_at:
                paused_at = time.time()
                run.update_state(status="paused", current=stage,
                                 paused_at=MS.utc_now())
            else:
                run.update_state(status="paused", current=stage)
            time.sleep(0.2)
        if paused_at:
            pause_sec = max(0.0, time.time() - paused_at)
            deadline += pause_sec
            state = run.state()
            run.update_state(paused_ms=int(state.get("paused_ms") or 0)
                             + int(round(pause_sec * 1000)), paused_at="")
        if time.time() >= deadline:
            return abort("timeout", "общий предел 60 минут истёк",
                         reliability.human_error("timeout", "истёк общий предел",
                                                 "продолжите с сохранённого места"))
        return None

    def remaining() -> float:
        """Сколько осталось от общего предела; этапы своего лимита не имеют."""
        return max(1.0, deadline - time.time())

    def abort(stage: str, why: str, error: dict | None = None) -> dict:
        """Отказ процедуры в одном контракте: путь к частичному файлу, если он уже есть."""
        path = str(st.get("path") or "")
        final_status = ("cancelled" if stage == "cancelled"
                        else "partial" if path else "error")
        pipeline["completed_once"] = True
        run.update_state(status=final_status,
                         current=stage, error=str(why or "")[:700],
                         completed_once=True)
        run.update_manifest(completed_once=True)
        try:
            write_run_report(run, st, settings, status=final_status,
                             reason=str(why or ""), usage=usage,
                             elapsed=time.time() - started)
        except Exception as exc:  # noqa: BLE001 — отчёт не должен скрывать причину отказа
            run.event("report_error", f"отчёт не записан: {type(exc).__name__}: {exc}")
        save_session(cwd, sid, st)
        emit_event("error", sid=sid, stage=stage, status=final_status,
                   message=str(why or "")[:700], artifact=path,
                   report=(st.get("report") or {}).get("md", ""))
        return {"ok": False, "sid": sid, "stage": stage,
                "status": "partial" if path else "error", "path": path,
                "report": st.get("report") or {},
                "why": str(why or "процедура не дала результата")[:700],
                "timing": st.get("timing"),
                "error": error or reliability.human_error(
                    "make_failed", why or "производство не завершилось",
                    "повторите шаг с той же сессией или проверьте настройки вида"),
                "state": st}

    def persist(stage: str, *, final: bool = False) -> dict | None:
        """Записать артефакт; ошибку записи вернуть, а не выпустить исключением."""
        try:
            written = write_artifact(cwd, st)
            if isinstance(written, dict):
                why = str(written.get("why") or "документ не записан")
                return abort(stage, why, reliability.human_error(
                    "artifact_write", why,
                    "выберите другое имя документа или версию и повторите запуск"))
            st["path"] = written
            if final and st.get("form_problems"):
                why = "форма финального текста не принята: " + "; ".join(
                    f"{p.get('code', '?')}: {p.get('detail', '')}"
                    for p in st["form_problems"][:5])
                return abort(stage, why)
            run.set_stage(stage)
            run.set_artifact(st["path"], status=(
                "ready" if "status: ready" in read_text_file(
                    os.path.join(cwd, st["path"]), 2000) else "draft"))
            return None
        except Exception as exc:  # noqa: BLE001 - файл мог не записаться
            why = f"не удалось записать артефакт: {type(exc).__name__}: {exc}"
            return abort(stage, why, reliability.human_error(
                "artifact_write", why, "проверьте папку результата и права на запись"))

    def limited(stage: str, fn, budget: float, role: str = "") -> dict:
        """Повтор только при сбое, с ограничением одинаковых ошибок и отсутствия прогресса.

        Это не бюджет длительности этапа: успешный долгий вызов принимается. Повторяем
        только неудачу, а одинаковый текст ошибки дважды останавливает цикл.
        """
        last, same_sig, same_count, no_progress = {}, "", 0, 0
        used_key = f"attempts_{stage}"
        used = int(pipeline.get(used_key) or 0)
        if used >= int(settings["max_attempts_per_stage"]):
            return pipeline.get(f"last_{stage}") or {
                "ok": False, "why": f"этап {stage}: исчерпаны попытки",
                "error": {"code": "attempts", "message": f"этап {stage}: исчерпаны попытки"}}
        for attempt in range(1, int(settings["max_attempts_per_stage"]) + 1):
            if used >= int(settings["max_attempts_per_stage"]):
                break
            used += 1
            pipeline[used_key] = used
            stopped = stop_now(stage)
            if stopped:
                return stopped
            pipeline["current"] = stage
            run.update_state(current=stage, status="running")
            result = reliability.run_stage(
                stage, fn, deadline=min(deadline, time.time() + max(0.05, budget)),
                timeout=max(0.05, budget))
            value = result.value if result.ok else {
                "ok": False, "log": [(result.error or {}).get("message")
                                     or f"этап {stage} не ответил"],
                "timed_out": result.timed_out,
                "why": (result.error or {}).get("message") or "",
                "error": result.error or {},
            }
            if not isinstance(value, dict):
                value = {"ok": False, "log": ["роль вернула не объект"], "why": "не объект"}
            run.add_attempt({"stage": stage, "role": role or stage,
                             "model": value.get("model"), "provider": value.get("provider"),
                             "seconds": value.get("seconds"),
                             "tokens_in": value.get("tokens_in"),
                             "tokens_out": value.get("tokens_out"),
                             "ok": value.get("ok"),
                             "error": value.get("why") or " ".join(value.get("log") or [])})
            if value.get("ok"):
                pipeline["last_progress"] = MS.utc_now()
                return value
            pipeline[f"last_{stage}"] = value
            sig = " ".join(str(x) for x in (value.get("log") or [value.get("why") or ""]))
            sig = sig[:800]
            same_count = same_count + 1 if sig and sig == same_sig else (1 if sig else 0)
            same_sig = sig or same_sig
            text = str(value.get("text") or "")
            if text and text == str(last.get("text") or ""):
                no_progress += 1
            elif not text:
                no_progress += 1
            else:
                no_progress = 0
            last = value
            if same_count >= int(settings["max_same_error"]):
                pipeline["stop_reason"] = "одинаковая ошибка"
                break
            if no_progress >= int(settings["max_no_progress"]):
                pipeline["stop_reason"] = "нет нового результата"
                break
        return last or {"ok": False, "log": [f"этап {stage} не ответил"],
                        "why": f"этап {stage} не ответил"}

    ctx_cfg: dict = {}
    CR = CB = CS = None
    try:
        import context_budget as CB
        import context_runtime as CR
        import context_store as CS
        ctx_cfg = CR.config(cwd)
    except Exception:
        ctx_cfg = {}
    # Продолжение сессии: форма должна быть на месте и той же, что в начале работы.
    # Проверка идёт до первого вызова модели — иначе документ начнёт собираться по
    # другому шаблону, а человек узнает об этом из готового файла.
    why = MK.template_problem(
        cwd, dict(spec, template_sha256=st.get("template_sha256") or ""))
    if why:
        return abort("enrichment", why, reliability.human_error(
            "template_problem", why, "исправьте шаблон вида и повторите запуск"))
    if not st.get("template_sha256"):
        sha = MK.template_sha(cwd, spec["template"])
        if not sha:
            why = (f"шаблон «{spec['template']}» не читается: "
                   "не удалось снять отпечаток формы")
            return abort("enrichment", why, reliability.human_error(
                "template_problem", why, "исправьте шаблон вида и повторите запуск"))
        st["template_sha256"] = sha
    spec["template_sha256"] = st["template_sha256"]
    say(f"Артефакт: {spec.get('title') or st['kind']} · сессия {sid}")
    req = request_asks(cwd, st, spec)
    template = read_text_file(os.path.join(cwd, spec["template"]), MK.TEMPLATE_LIMIT + 1)
    if len(template) > MK.TEMPLATE_LIMIT:
        # Молчаливый срез — то самое, от чего ушли: форма без хвоста проверяется никем.
        return abort("enrichment", (
            f"шаблон «{spec['template']}» длиннее {MK.TEMPLATE_LIMIT:,} знаков".replace(",", " ")
            + " — сократите его или разбейте на версии, документ по огрызку формы не пишу"))
    # План появляется до первого вызова писателя и переживает падение планировщика.
    # Это разметка progress: разделы шаблона, которые критик потом проверит.
    st.setdefault("draft", "")
    st.setdefault("clarifications", [])
    st.setdefault("assumptions", [])
    if not (run.plan().get("steps") or []):
        fallback_steps = make_plan_steps(template, st.get("plan") or "")
        run.set_plan({"title": str(spec.get("title") or st.get("kind") or kind),
                      "steps": fallback_steps,
                      "question": str(st.get("idea") or idea)},
                     source="template", question=str(st.get("idea") or idea))
        run.event("plan", "предварительный план сохранён до писателя",
                  steps=len(fallback_steps), source="template")
    else:
        run.event("resume", "план восстановлен", steps=len(run.plan().get("steps") or []))
    prompt_extra = ""
    if spec.get("prompt") and os.path.isfile(os.path.join(cwd, spec["prompt"])):
        prompt_extra = ("Промпт проекта для этого вида документа:\n"
                        + read_text_file(os.path.join(cwd, spec["prompt"])) + "\n\n")
    prompt_extra += req["extra"]
    if str(spec.get("ref_mask") or "").strip():
        # Ключ документа заводит реестр Requirement Yogi: придуманный моделью номер выглядит как настоящий и
        # уезжает в страницу. Ключа нет — на его месте слова, а не выдумка.
        prompt_extra += (f"Ключ документа в реестре Requirement Yogi (маска «{spec['ref_mask'].strip()}») заводит реестр, "
                         "а не ты: не придумывай номер. Если ключ неизвестен, напиши в строке «Код» слова «ключ присвоит реестр».\n\n")
    budget = AG.prompt_budget(cfg)
    # Пак собирается ДО воркера и сам окна шаблона не знает: он делит окно только с
    # шапкой. Шаблон (25 КБ у общих US и AC) идёт воркеру целиком, поэтому его длину
    # вычитаем из бюджета пака здесь, а не обнаруживаем на отказе `fits`.
    pack_args, why_narrow = pack_budget_args(cfg, template, prompt_extra, st["idea"],
                                             spec["template"])
    if why_narrow:
        return abort("enrichment", why_narrow)

    # --- 1. обогащение: тот же механизм, что отвечает в «Спросить»
    if not stages.get("enriched"):
        # Идея — постановка нового, а не вопрос к базе: она опирается на известную сущность
        # и просит то, чего в базе ещё нет, поэтому доля найденных слов тут не повод для
        # отказа (`abstain=0`). Пометка «Слабая опора» в паке остаётся.
        search = PC.search(
            cwd, st["idea"], mode="generate", runner=run_command,
            refusal=pack_refusal, deadline=deadline,
            extra_args=["--retrieval", "abstain=0"] + pack_args)
        if not search["ok"] and "неизвестные ключи --retrieval" in search.get("why", ""):
            # Движок проекта старше этой правки и ключа `abstain` не знает: отказа «в базе
            # этого нет» в нём тоже нет, так что повтор без флага — то же поведение.
            search = PC.search(cwd, st["idea"], mode="generate", runner=run_command,
                               refusal=pack_refusal, deadline=deadline,
                               extra_args=pack_args)
        if not search["ok"] or not str(search.get("pack") or "").strip():
            why = search.get("why") or "в базе не найдено ни одной карточки"
            st["pack"] = ""
            st["gaps"] = [str(why)[:600]]
            run.set_pack("")
            # C: содержательный документ без знания не пишем, но сохраняем заготовку
            # с задачей и списком пробелов, чтобы работа не исчезла.
            if (err := persist("enrichment")):
                return err
            save_session(cwd, sid, st)
            return abort("enrichment", why)
        st["pack"] = search["pack"]
        run.set_pack(st["pack"])
        stages["enriched"] = utc_stamp()
        st.setdefault("draft", "")
        st.setdefault("clarifications", [])
        st.setdefault("assumptions", [])
        # Файл появляется здесь, а не после воркера: дальше в него пишутся ответы
        # человека, и они не должны жить в служебной папке, куда никто не ходит.
        if (err := persist("enrichment")):
            return err
        say(f"  обогащение: карточек {search.get('total') or '?'} → {st['path']}")
        save_session(cwd, sid, st)

    # Оглавление, хранилище и рабочий набор. Включается только проектом с
    # context_architecture.enabled: старые проекты живут прежним путём.
    if ctx_cfg.get("enabled") and st.get("pack") and CR and CB and CS:
        try:
            store = CS.ContextStore(st.get("context_store") or CS.make_store_path(cwd, sid))
            st["context_store"] = str(store.path)
            if not st.get("planner_pack"):
                prepared = CR.prepare_pack(store, st["pack"], ctx_cfg)
                st["context_ids"] = prepared["ids"]
                st["planner_pack"] = prepared["planner"]
                st["worker_pack"] = prepared["worker"]
                if (ctx_cfg.get("compression") or {}).get("enabled"):
                    compact = store.maybe_compress(
                        prepared["ids"], CB.window(cfg), ctx_cfg,
                        compressor=CR.compressor_callable(call, cfg), level="pack")
                    if compact:
                        st["context_summary"] = compact.get("summary") or ""
                        st["context_compressed"] = True
                st["context_metrics"] = {
                    "pack_tokens": CB.estimate_tokens(st["pack"]),
                    "planner_tokens": CB.estimate_tokens(st.get("planner_pack") or ""),
                    "worker_tokens": CB.estimate_tokens(st.get("worker_pack") or ""),
                    "compressed": bool(st.get("context_compressed")),
                }
                save_session(cwd, sid, st)
            store.close()
        except Exception as exc:  # noqa: BLE001 — контекстный слой не должен ронять старый путь
            st["context_error"] = f"{type(exc).__name__}: {str(exc)[:180]}"
            save_session(cwd, sid, st)

    # Пак больше окна модели — не режем его вслепую и не роняем работу на `fits`: каждая часть
    # получает свой конспект (моделью, с опорой), и дальше идёт уже короткий пак. Делается и для
    # возобновлённой сессии: обогащённый пак старой версии мог быть записан без ограничения.
    if (st.get("stages") or {}).get("enriched") and not st.get("compacted"):
        windows = [w for w in (b.get("context") or 0 for b in cfg.get("backends") or []) if w > 0]
        limit = min(windows) if windows else 0
        # Меряем САМЫЙ большой запрос цепочки — планировщика: его промпт, метод разбора и шапка тоже занимают окно.
        # На живом проекте пак 686 839 знаков без этих частей выглядел как 261 471 токен и не будил нарезку, а
        # шлюз с окном 262 144 получал 284 781 и отказывал.
        plan_base = PROMPT_MAKE_PLAN + grill_method(cwd)
        need = AG.rough_tokens([{"content": plan_base + template + prompt_extra + st["idea"] + (st.get("pack") or "")}])
        budget = AG.prompt_budget_safe(cfg, reserve_chars=len(plan_base) + len(template) + len(prompt_extra)
                                       + len(st["idea"]) + 8000)
        if limit and need + AG.ANSWER_ROOM > limit and budget:
            t_compact = time.time()
            packed, parts, why_pack = compact_make_pack(cfg, st["pack"], st["idea"], budget, call, deadline=deadline)
            if why_pack:
                return abort("enrichment", why_pack)
            say(f"  пак велик: {len(st['pack'])} знаков → конспект по частям ({parts}): {len(packed)} знаков")
            st["pack"] = packed
            st["compacted"] = True
            save_session(cwd, sid, st)
            # Нарезка — работа, а не простой: её время сдвигает общий срок шагов, иначе после
            # двенадцати минут конспектов планировщик получал «дедлайн исчерпан» (живой прогон 01.11).
            deadline += time.time() - t_compact

    def form(role: str, skeleton_ok: bool):
        """→ (блок шаблона для роли, проверка готового сообщения)."""
        text, heads = template_block(template, budget, skeleton_ok)

        def check(content: str):
            """→ отказ производства, если форма не дошла до модели; иначе None."""
            lost = form_lost(content, text, heads)
            if not lost:
                return None
            return {"ok": False, "sid": sid, "why": (
                f"в сообщение роли «{role}» не попали разделы шаблона: " + "; ".join(lost[:5])
                + (f" и ещё {len(lost) - 5}" if len(lost) > 5 else "")
                + " — документ по неполной форме не пишу")}
        return text, check

    def size_note(r: dict, content: str) -> str:
        """К отказу модели по размеру — шаблон как причина: чья это длина и что нужно."""
        if "не отправляю" not in " ".join(str(l) for l in r.get("log") or []):
            return ""
        need = AG.rough_tokens([{"content": content}]) + AG.ANSWER_ROOM
        return (f" [шаблон «{spec['template']}» — {len(template)} знаков, идёт воркеру целиком; "
                f"нужна модель с окном ≥ {need} токенов]")

    def momus_check(draft: str, version: int, stage: str = "momus_initial") -> dict:
        """Момус не отменяет работу: при сбое это предупреждение, а не потеря черновика."""
        if not momus:
            return {"ok": False, "skipped": True, "why": "Момус отключён"}
        stopped = stop_now(stage)
        if stopped:
            return stopped
        pack_for_check = st.get("pack") or ""
        if ctx_cfg.get("enabled") and st.get("context_store") and CR and CS:
            try:
                with CS.ContextStore(st["context_store"]) as store:
                    pack_for_check = CR.cited(store, pack_for_check, draft, ctx_cfg)
            except Exception:
                pack_for_check = st.get("pack") or ""
        mo = limited(stage, lambda: run_momus(
            cfg, pack_for_check, f"Документ «{spec.get('title') or st.get('kind')}»",
            draft, call, input_limit=momus_limit,
            answered_in=draft_answer_seconds(run, version)), remaining(), role="qa")
        if not isinstance(mo, dict):
            mo = {"ok": False, "why": "Момус вернул не объект"}
        run.write_check(version, "momus" if stage == "momus_final" else stage,
                        str(mo.get("text") or mo.get("why") or ""), data=mo,
                        model=str(mo.get("model") or ""), provider=str(mo.get("backend") or ""),
                        seconds=float(mo.get("seconds") or 0),
                        status="done" if mo.get("ok") else "failed",
                        error="" if mo.get("ok") else str(mo.get("why") or ""))
        return mo

    def writer_version(version: int, *, mode: str = "draft", parent: int = 0,
                       issues: list | None = None, momus_text: str = "",
                       violations: tuple = ()) -> dict:
        """Одна версия документа. Writer всегда один, поэтому шаблон и голос не расходятся.

        `draft` — первый черновик; `revise` — ремонт внутри цикла критика; `final` —
        финальная сборка: после предфинального Момуса и до повторного. Финальный писатель
        получает полный шаблон, а не скелет: он собирает документ заново, а не латает
        черновик, и без формы разделов ему нечего соблюдать."""
        agnostic = (AGNOSTIC_WRITE if bool(str(spec.get("tech_agnostic") or "").strip().lower()
                                           in ("1", "true", "да", "yes")) else "")
        if mode == "final":
            form_work, check = form("final_writer", False)
            clarifications = "\n".join(
                f"- {item.get('q', '')}: {item.get('a', '')}"
                for item in (st.get("clarifications") or [])) or "нет"
            assumptions = "\n".join(
                f"- {item.get('text', '')} ({item.get('by', '')})"
                for item in (st.get("assumptions") or [])) or "нет"
            violations_text = "\n".join(
                f"- {item.get('code', '')}: {item.get('detail', '')}"
                for item in violations) or "нет"
            issues_text = "\n".join(f"- {x}" for x in (issues or [])) or "нет"
            content = PROMPT_MAKE_FINAL.format(
                title=spec.get("title") or st["kind"], plan=st["plan"],
                template=form_work, draft=st.get("draft") or "",
                issues=issues_text, momus=momus_text or "нет",
                clarifications=clarifications, assumptions=assumptions,
                violations=violations_text, agnostic=agnostic)
            stage = "finalizing"
        elif mode == "revise":
            form_work, check = form("worker", False)
            content = PROMPT_MAKE_REVISE.format(
                title=spec.get("title") or st["kind"], plan=st["plan"],
                template=form_work, draft=st.get("draft") or "",
                issues="\n".join(f"- {x}" for x in (issues or [])) or "- нет",
                momus=momus_text or "нет")
            stage = f"revision_{version}"
        else:
            form_work, check = form("worker", False)
            content = PROMPT_MAKE_WRITE.format(
                title=spec.get("title") or st["kind"], plan=st["plan"], template=form_work,
                extra=prompt_extra, pack=worker_context, agnostic=agnostic)
            stage = "drafting"
        fail = check(content)
        if fail:
            return {"ok": False, "why": fail.get("why") or "форма не дошла до писателя",
                    "error": fail}
        last, same, count = {}, "", 0
        for attempt in range(1, int(settings["max_attempts_per_stage"]) + 1):
            stopped = stop_now(stage)
            if stopped:
                return stopped
            pipeline["current"] = stage
            run.update_state(current=stage, status="running", version=version)
            remaining = max(1.0, deadline - time.time())
            result = reliability.run_stage(
                stage, lambda: PC.answer_artifact(
                    st["idea"], pack=worker_context, prompt=content, cfg=cfg, cwd=cwd,
                    call=call, role="worker", input_limit=worker_limit, deadline=deadline),
                deadline=deadline, timeout=remaining)
            if result.ok and isinstance(result.value, dict):
                value = result.value
            else:
                err = result.error or {}
                value = {"ok": False, "why": err.get("message") or "писатель не ответил",
                         "error": err, "log": [err.get("message") or "нет ответа"]}
            phases = value.get("phases") if isinstance(value.get("phases"), dict) else {}
            run.add_attempt({"stage": stage, "role": "worker",
                             "model": value.get("model"),
                             "provider": value.get("backend") or value.get("provider"),
                             "seconds": value.get("seconds") or phases.get("answer"),
                             "tokens_in": phases.get("prompt_tokens") or value.get("tokens_in"),
                             "tokens_out": phases.get("answer_tokens") or value.get("tokens_out"),
                             "ok": value.get("ok"),
                             "error": value.get("why") or " ".join(value.get("log") or [])})
            if value.get("ok") and str(value.get("answer") or "").strip():
                return value
            if not value.get("ok") and "не отправляю" in str(value.get("why") or ""):
                value["why"] = str(value.get("why") or "") + size_note(
                    {"log": [str(value.get("why") or "")]}, content)
                if mode == "final":
                    value["why"] += (f" [финальная сборка: шаблон {len(form_work)} знаков, "
                                     f"черновик {len(st.get('draft') or '')} знаков]")
            sig = " ".join(str(x) for x in (value.get("log") or [value.get("why") or ""]))[:800]
            count = count + 1 if sig and sig == same else (1 if sig else 0)
            same = sig or same
            last = value
            if count >= int(settings["max_same_error"]):
                pipeline["stop_reason"] = "одинаковая ошибка писателя"
                break
        return last or {"ok": False, "why": "писатель не дал документа"}

    def critic_check(version: int, momus_text: str = "") -> dict:
        """Критик получает и замечания Момуса: нерешённое не должно потеряться."""
        agnostic = bool(str(spec.get("tech_agnostic") or "").strip().lower()
                        in ("1", "true", "да", "yes"))
        form_crit, check = form("critic", True)
        pmi_text = pmi_block(cwd, str(st.get("kind") or kind), bool(spec.get("deliverable")))
        content = PROMPT_MAKE_CRITIC.format(
            title=spec.get("title") or st["kind"], template=form_crit,
            plan=st["plan"], draft=st.get("draft") or "",
            momus=momus_text or "нет", pmi=pmi_text,
            agnostic_check=AGNOSTIC_CHECK if agnostic else "")
        fail = check(content)
        if fail:
            return {"ok": False, "why": fail.get("why") or "форма не дошла до критика",
                    "error": fail}
        r = limited("critic", lambda: call(
            cfg, "critic", [{"role": "user", "content": content}],
            deadline=deadline, input_limit=critic_limit),
            remaining(), role="critic")
        if not r.get("ok"):
            return {"ok": False, "why": "критик не ответил",
                    "error": r.get("error") or {"message": r.get("why") or "нет ответа"},
                    "raw": r}
        verdict = parse_json(r.get("text"))
        if not isinstance(verdict, dict):
            return {"ok": False, "why": "критик не вернул вердикта",
                    "error": reliability.human_error("critic_invalid",
                                                     "критик не вернул вердикта",
                                                     "повторите шаг")}
        run.write_check(version, "critic", str(r.get("text") or ""), data=verdict,
                        model=str(r.get("model") or ""),
                        provider=str(r.get("backend") or ""),
                        seconds=float(r.get("seconds") or 0))
        return {"ok": True, "verdict": verdict, "text": str(r.get("text") or ""),
                "model": r.get("model"), "provider": r.get("backend")}

    # --- 2. план: раунды вопросов, пока человек не скажет «хватит»
    planner_context = st.get("planner_pack") or st["pack"]
    worker_context = st.get("worker_pack") or st["pack"]
    planner_tools = True
    planner_mcp = req["mcp"]
    planner_store = ""
    planner_limit = 0
    worker_limit = 0
    critic_limit = 0
    momus_limit = 0
    if ctx_cfg.get("enabled") and CR:
        planner_tools = CR.needs_tools(st, spec, ctx_cfg)
        planner_mcp = req["mcp"] if CR.needs_mcp(st, spec, req, ctx_cfg) else []
        planner_store = st.get("context_store") or ""
        planner_limit = CR.input_limit(cfg, "planner", ctx_cfg, tools=planner_tools)
        worker_limit = CR.input_limit(cfg, "worker", ctx_cfg)
        critic_limit = CR.input_limit(cfg, "critic", ctx_cfg)
        momus_limit = CR.input_limit(cfg, "qa", ctx_cfg)
    if not stages.get("planned"):
        asked_rounds = len([rd for rd in st.get("rounds") or [] if rd.get("questions")])
        if asked_rounds >= int(settings["max_question_rounds"]) and not force_plan:
            force_plan = True
            st.setdefault("assumptions", []).append(
                {"text": f"планировщик остановлен после {asked_rounds} раундов вопросов",
                 "by": "защита от зацикливания"})
        if answers:
            st["rounds"].append({"answers": answers})
            # Пара «вопрос → ответ» уходит в документ немедленно, до всякого воркера:
            # прервалась цепочка — работа человека всё равно записана там, где он её
            # найдёт. Раньше пять ответов на пять предметных вопросов терялись вместе
            # с сессией.
            asked = next((rd.get("questions") for rd in reversed(st["rounds"])
                          if rd.get("questions")), []) or []
            st.setdefault("clarifications", []).append(
                {"q": "; ".join(q.get("q", "") for q in asked)[:400] or "вопросы раунда",
                 "a": answers})
            if (err := persist("planning")):
                return err
            save_session(cwd, sid, st)
        seen = "\n\n".join(
            f"Раунд {i + 1}. Вопросы: {json.dumps(rd.get('questions') or [], ensure_ascii=False)}\n"
            f"Ответы аналитика: {rd.get('answers') or '—'}"
            for i, rd in enumerate(st["rounds"]) if rd.get("questions") or rd.get("answers"))
        form_plan, check = form("planner", True)
        prompt = PROMPT_MAKE_PLAN.format(
            method=grill_method(), title=spec.get("title") or st["kind"], idea=st["idea"],
            template=form_plan, extra=prompt_extra, pack=planner_context,
            answers=(f"Уже выяснено:\n{seen}\n\n" if seen else ""))
        fail = check(prompt)
        if fail:
            return abort("planning", fail.get("why") or "форма не дошла до планировщика", fail)
        if force_plan:
            prompt += ("\n\nАналитик просит закончить расспрос: верни план по тому, что "
                       "уже известно, и назови в нём прямо, что осталось невыясненным.")
        # Инструменты даём планировщику: он один в цепочке может обнаружить, что чего-то
        # не хватает, и доискать сам. Воркеру они не нужны — у него есть план и пак, а
        # лишний поиск на этом шаге размывает основания документа.
        # Сторожу отдаём то, из чего модель могла бы составить запрос: задачу аналитика,
        # пак знаний и названия карточек. Шаблон не берём — он из общих слов, и по нему
        # заблокировалось бы всё.
        r = limited("planner", lambda: call(
            cfg, "planner", [{"role": "user", "content": prompt}],
            deadline=deadline,
            tools=planner_tools, mcp_active=planner_mcp,
            context_store=planner_store, input_limit=planner_limit,
            guard_text=[st["idea"], planner_context] + re.findall(r"^## (.+)$", planner_context, re.M)),
            remaining(), role="planner")
        adapter_fail = bool(str(r.get("bypass") or "").strip()) or any(
            "Pydantic" in str(x) or "инструмент" in str(x)
            for x in (r.get("log") or []) + [str((r.get("error") or {}).get("message") or "")])
        if ((not r.get("ok") or not (r.get("text") or "").strip()) and planner_tools
                and (not pipeline.get("stop_reason") or adapter_fail)):
            # tool_limit не должен повторять тот же цикл: второй заход идёт без
            # инструментов, по уже собранному плану и паку.
            note = adapter_tool_note(r) or (
                "первый вызов с инструментами не удался; "
                "инструменты отключены, повторяю без инструментов.")
            say("  " + note)
            run.event("adapter_fallback", note)
            emit_event("adapter_fallback", message=note)
            if adapter_fail:
                # Прямой HTTP без Pydantic AI не принимает инструменты. Это не
                # зацикливание: тот же запрос без инструментов допустим.
                pipeline.pop("attempts_planner", None)
                pipeline.pop("last_planner", None)
                pipeline.pop("stop_reason", None)
            r = limited("planner", lambda: call(
                cfg, "planner", [{"role": "user", "content": prompt}],
                deadline=deadline,
                # input_limit — ограничение Pydantic AI; прямой HTTP его не исполняет,
                # и с ним повтор снова потребовал бы адаптер.
                tools=False, mcp_active=[], context_store="", input_limit=0,
                guard_text=[st["idea"], planner_context]),
                remaining(), role="planner")
        if not r["ok"]:
            if (err := persist("planning")):
                return err
            why = (model_fail_note(r)
                   or str((r.get("error") or {}).get("reason") or "")
                   or "планировщик не дал результата")
            return abort("planning", why + size_note(r, prompt), r.get("error"))
        ans = parse_json(r["text"]) or {}
        grill = PC.grill_round(ans, force=force_plan)
        st["grill"] = grill
        questions = ans.get("questions") or []
        plan = (ans.get("plan") or "").strip()
        if questions and not force_plan:
            st["rounds"].append({"questions": questions})
            save_session(cwd, sid, st)
            say(f"  планировщик спрашивает: {len(questions)}")
            # В состоянии — сами вопросы, а не только их число: панель рисует
            # карточку вопросов и поле ответа, а не гадает по счётчику.
            run.update_state(status="planning", current="planning",
                             questions=questions, question_count=len(questions))
            try:
                write_run_report(run, st, settings, status="planning",
                                 reason="планировщик ждёт ответы аналитика",
                                 usage=usage, elapsed=time.time() - started)
            except Exception as exc:  # noqa: BLE001
                run.event("report_error", f"отчёт не записан: {type(exc).__name__}: {exc}")
            return {"ok": True, "sid": sid, "stage": "planning", "questions": questions,
                    "state": st, "report": st.get("report") or {},
                    "seconds": round(time.time() - started, 1)}
        if not plan and force_plan:
            # «Хватит, работай» не должна упираться в то, что модель по инерции вернула
            # ещё вопросов. Просим ровно план и ничего больше — одной попыткой, а не
            # бесконечно: если и она не сработала, честнее сказать, чем сочинить план.
            # Найдено на живом прогоне: модель вернула пятый раунд вопросов вместо плана.
            r2 = limited("planner", lambda: call(
                cfg, "planner", [{"role": "user", "content": prompt + (
                    "\n\nВЕРНИ ТОЛЬКО ПЛАН. Поле `questions` должно быть пустым списком. "
                    "Всё, что осталось невыясненным, назови прямо в тексте плана строкой "
                    "«не определено: …» — это честнее пустых разделов.")}],
                deadline=deadline,
                tools=planner_tools, mcp_active=planner_mcp,
                context_store=planner_store, input_limit=planner_limit,
                guard_text=[st["idea"], planner_context]),
                remaining(), role="planner")
            if r2["ok"]:
                ans2 = parse_json(r2["text"]) or {}
                plan = (ans2.get("plan") or "").strip()
                if ans2.get("steps"):
                    ans = ans2
        if not plan:
            fallback = make_plan_steps(template, st.get("plan") or "")
            plan = "\n".join(f"{i}. {step['title']}" for i, step in enumerate(fallback, 1))
            st.setdefault("assumptions", []).append(
                {"text": "планировщик не вернул план, взят план по разделам шаблона",
                 "by": "защита от пустого плана"})
        if force_plan:
            # Вопросы, оставшиеся без ответа, — это принятые решения, и они обязаны быть
            # видны. «Не спросили» и «решила модель» — разные источники: первое
            # недоработка опроса, второе обычная работа с умолчанием.
            unanswered = next((rd.get("questions") for rd in reversed(st["rounds"])
                               if rd.get("questions")), []) or []
            for q in unanswered:
                st.setdefault("assumptions", []).append(
                    {"text": f"{q.get('q', '')} — принято: {q.get('rec') or 'на усмотрение модели'}",
                     "by": "не спросили: аналитик закончил опрос"})
        for a in (ans.get("assumptions") or []):
            st.setdefault("assumptions", []).append(
                {"text": str(a)[:300], "by": "решила модель"})
        st["plan"] = plan
        base_steps = make_plan_steps(template, plan)
        plan_steps = normalize_make_steps(ans.get("steps"), base_steps)
        run.set_plan({"title": str(spec.get("title") or st.get("kind") or kind),
                      "steps": plan_steps,
                      "question": str(st.get("idea") or idea)},
                     source="planner" if ans.get("steps") else "template",
                     question=str(st.get("idea") or idea))
        run.event("plan", "план утверждён", steps=len(plan_steps),
                  source="planner" if ans.get("steps") else "template")
        emit_event("plan", sid=sid, steps=plan_steps,
                   source="planner" if ans.get("steps") else "template")
        stages["planned"] = utc_stamp()
        run.set_stage("planned")
        save_session(cwd, sid, st)
        say("  план готов")

    # --- 3. writer: одна версия документа, затем Момус и критик
    if stages.get("drafted") and not str(st.get("draft") or "").strip():
        stages.pop("drafted", None)
    if not stages.get("drafted"):
        w = writer_version(1, mode="draft")
        if not w.get("ok"):
            if (err := persist("drafted")):
                return err
            why = w.get("why") or "писатель не дал документа"
            return abort("drafted", why, w.get("error"))
        st["draft"] = str(w.get("answer") or "").strip()
        st["core"] = {"used": True, "status": w.get("status"),
                      "cards": len(w.get("cards") or []),
                      "citations": w.get("citations") or {},
                      "degraded": w.get("degraded") or []}
        run.write_draft(1, st["draft"], model=str(w.get("model") or ""),
                        provider=str(w.get("backend") or w.get("provider") or ""),
                        seconds=float(w.get("seconds") or 0),
                        answer_seconds=float((w.get("phases") or {}).get("answer") or 0),
                        status="candidate",
                        reason="первый черновик")
        run.set_best(1, reason="первый черновик")
        st["best_version"] = 1
        stages["drafted"] = utc_stamp()
        run.set_stage("drafted")
        if (err := persist("drafted")):
            return err
        save_session(cwd, sid, st)
        say(f"  черновик: {len(st['draft'])} знаков → {st['path']}")
        emit_event("stage", stage="drafted", status="done",
                   chars=len(st["draft"]), version=1)
    elif st.get("draft") and not run.manifest().get("drafts"):
        run.write_draft(1, st["draft"], status="candidate", reason="восстановлен")
        run.set_best(1, reason="восстановлен")
    elif st.get("draft") and not run.best_draft():
        run.set_best(1, reason="восстановлен")

    # --- 4. Момус до критика: его замечания критик обязан учесть
    if momus and not st.get("momus_initial"):
        mo1 = momus_check(st.get("draft") or "", 1, "momus_initial")
        if mo1.get("sid"):
            if (err := persist("momus_initial")):
                return err
            return mo1
        st["momus_initial"] = mo1
        save_session(cwd, sid, st)
        emit_event("check", stage="momus_initial",
                   status="clean" if mo1.get("clean") else "issues",
                   unsupported=int(mo1.get("unsupported") or 0))
        say(f"  Момус до критика: {'чисто' if mo1.get('clean') else mo1.get('why') or 'есть замечания'}")
    mo1 = st.get("momus_initial") or {}
    momus_text = momus_report_text(mo1)

    def apply_critic(version: int, verdict: dict) -> tuple[list, dict]:
        issues = [str(x)[:500] for x in (verdict.get("issues") or []) if str(x).strip()]
        st["issues"] = issues
        st["coverage"] = clean_coverage(verdict.get("coverage"))
        st["critic_verdict"] = verdict
        score = make_draft_score(verdict, mo1, st.get("draft") or "")
        statuses, notes = critic_step_statuses(verdict, run.plan())
        if all(value == "not_checked" for value in statuses.values()):
            statuses = {key: "not_checked" for key in statuses}
        run.mark_plan(statuses, notes)
        history = st.setdefault("draft_history", {})
        history[str(version)] = {"issues": issues, "coverage": st["coverage"],
                                 "verdict": verdict, "score": score,
                                 "status": "done" if verdict.get("ok") and not issues
                                 else "partial"}
        return issues, score

    def critic_satisfied(verdict: dict, issues: list) -> bool:
        # Первый Момус остаётся советом критику: окончательное решение по опоре
        # принимает финальный Момус после того, как критик закончил замечания.
        return bool(verdict.get("ok")) and not issues

    best_version = int(st.get("best_version") or 1)
    best_score = st.get("best_score")
    repairs_done = int((st.get("pipeline") or {}).get("repairs_done") or 0)
    completed_before = bool(
        (st.get("pipeline") or {}).get("completed_once")
        or st.get("legacy_ready")
        or (stages.get("finalizing") and stages.get("checked")))
    verdict = st.get("critic_verdict") if isinstance(st.get("critic_verdict"), dict) else {}
    issues = list(st.get("issues") or [])
    if not stages.get("reviewed") or not verdict:
        c = critic_check(best_version, momus_text)
        if not c.get("ok"):
            if (err := persist("reviewed")):
                return err
            return abort("reviewed", "критик не ответил, документ не проверен: "
                         + str(c.get("why") or "нет вердикта"), c.get("error"))
        verdict = c["verdict"]
        issues, score = apply_critic(best_version, verdict)
        best_score = score["score"]
        stages["reviewed"] = utc_stamp()
        run.set_stage("review")
        emit_event("check", stage="reviewed", status="done", issues=len(issues),
                   version=best_version)
        say(f"  критик: замечаний {len(issues)}")

    satisfied = critic_satisfied(verdict, issues)
    # При повторном запуске уже проверенного черновика не запускаем ремонт заново.
    force_final = bool(completed_before and st.get("draft") and not satisfied)
    while not satisfied and not force_final and repairs_done < int(settings["max_repairs"]):
        version = best_version + 1
        w = writer_version(version, mode="revise", parent=best_version, issues=issues,
                           momus_text=momus_text)
        if not w.get("ok"):
            if (err := persist("reviewed")):
                return err
            return abort("reviewed", "писатель не исправил документ: "
                         + str(w.get("why") or "нет ответа"), w.get("error"))
        st["draft"] = str(w.get("answer") or "").strip()
        run.write_draft(version, st["draft"], model=str(w.get("model") or ""),
                        provider=str(w.get("backend") or w.get("provider") or ""),
                        seconds=float(w.get("seconds") or 0),
                        answer_seconds=float((w.get("phases") or {}).get("answer") or 0),
                        parent=best_version,
                        reason=f"исправление после критика, версия {version}")
        run.set_stage(f"revision_{version}")
        save_session(cwd, sid, st)
        emit_event("stage", stage=f"revision_{version}", status="done",
                   chars=len(st["draft"]), version=version)
        c = critic_check(version, momus_text)
        if not c.get("ok"):
            if (err := persist("reviewed")):
                return err
            return abort("reviewed", "критик не проверил исправленный документ: "
                         + str(c.get("why") or "нет вердикта"), c.get("error"))
        verdict = c["verdict"]
        new_issues, new_score = apply_critic(version, verdict)
        save_session(cwd, sid, st)
        repairs_done += 1
        st.setdefault("pipeline", {})["repairs_done"] = repairs_done
        if best_score is None or new_score["score"] >= int(best_score):
            best_version, best_score, issues = version, new_score["score"], new_issues
            run.set_best(version, reason=f"лучшая версия после проверки {version}")
            st["best_version"], st["best_score"] = best_version, best_score
        else:
            # Новая версия хуже: возвращаем лучшую и прекращаем ремонт.
            old = (st.get("draft_history") or {}).get(str(best_version)) or {}
            st["draft"] = run.read_draft(best_version) or st.get("draft") or ""
            st["issues"] = list(old.get("issues") or issues)
            st["coverage"] = old.get("coverage") or st.get("coverage") or {}
            st["critic_verdict"] = old.get("verdict") or verdict
            old_statuses, old_notes = critic_step_statuses(
                st["critic_verdict"], run.plan())
            run.mark_plan(old_statuses, old_notes)
            issues = list(st["issues"])
            st.setdefault("pipeline", {})["repair_stopped"] = "новая версия хуже"
            break
        satisfied = critic_satisfied(verdict, issues)
        stages["reviewed"] = utc_stamp()
        run.set_stage("review")
        emit_event("check", stage="reviewed", status="done", issues=len(issues),
                   version=version)
        say(f"  исправление {version}: замечаний {len(issues)}")

    st["best_version"] = best_version
    st["best_score"] = best_score
    st.setdefault("pipeline", {})["repairs_done"] = repairs_done
    if not satisfied and not force_final:
        if (err := persist("reviewed")):
            return err
        # Критик не принял документ после двух исправлений: не запускаем финальный
        # Момус, но возвращаем лучший черновик и отчёт, а не теряем работу.
        if not st.get("momus") and st.get("momus_initial"):
            st["momus"] = st["momus_initial"]
        stages["checked"] = utc_stamp()
        st["final_check"] = "critic_rejected"
        run.set_stage("checked")
        st.setdefault("pipeline", {})["completed_once"] = True
        if (err := persist("checked")):
            return err
        save_session(cwd, sid, st)
        run.update_manifest(completed_once=True)
        run.update_state(status="partial", current="", completed_once=True,
                         best_version=best_version)
        try:
            write_run_report(run, st, settings, status="partial",
                             reason="критик не принял документ после исправлений",
                             usage=usage, elapsed=time.time() - started)
        except Exception as exc:  # noqa: BLE001
            run.event("report_error", f"отчёт не записан: {type(exc).__name__}: {exc}")
        emit_event("done", sid=sid, status="partial", artifact=st.get("path") or "",
                   report=(st.get("report") or {}).get("md", ""),
                   seconds=round(time.time() - started, 1))
        return {"ok": True, "sid": sid, "stage": "done", "state": st,
                "seconds": round(time.time() - started, 1)}

    # --- 5. предфинальный Момус → финальный писатель → повторный Момус → форма
    #
    # Финальная сборка — отдельный вызов роли `worker` с полным шаблоном: она идёт после
    # предфинального Момуса и до повторного. Повторный Момус смотрит уже финальный текст,
    # а детерминированная проверка формы решает, можно ли писать файл. Порядок стадий:
    # `finalizing` — ответ финального писателя, `checked` — повторный Момус, `form_ok` —
    # итог формы (поле `pipeline:`, не стадия).
    if momus:
        mo_pre = momus_check(st.get("draft") or "", best_version, "momus_pre_final")
        if mo_pre.get("sid"):
            if (err := persist("finalizing")):
                return err
            return mo_pre
        st["momus_pre_final"] = mo_pre
        if not mo_pre.get("ok"):
            if (err := persist("finalizing")):
                return err
            return abort("finalizing", "предфинальный Момус не проверил документ: "
                         + str(mo_pre.get("why") or "нет вердикта"))
        emit_event("check", stage="momus_pre_final",
                   status="clean" if mo_pre.get("clean") else "issues",
                   unsupported=int(mo_pre.get("unsupported") or 0))
        say(f"  Момус до финальной сборки: {momus_summary(mo_pre)}")
    else:
        st.setdefault("momus", {"ok": False, "skipped": True, "why": "Момус отключён"})
        save_session(cwd, sid, st)
    momus_text = "\n\n".join(
        text for text in ((momus_report_text(mo1) if momus else ""),
                          (momus_report_text(st.get("momus_pre_final") or {})
                           if momus else ""))
        if str(text or "").strip()) or "нет"

    if st.get("legacy_ready"):
        # Старая сессия уже прошла `checked` до появления финальной сборки. Требовать от неё
        # финального писателя задним числом нельзя: документ читается как готовый.
        stages["finalizing"] = stages.get("checked")
        st.setdefault("pipeline", {})["form_ok"] = True
        if (err := persist("checked")):
            return err
        save_session(cwd, sid, st)
    else:
        best_draft = st.get("draft") or ""
        best_version = int(st.get("best_version") or 1)
        violations: tuple = ()
        final_version = best_version
        # Две попытки — не на каждое нарушение: даже пять находок в первом тексте дают
        # вторую попытку, и только второй провал закрывает работу частичным результатом.
        for attempt in (1, 2):
            # Вторая попытка собирает документ поверх лучшего черновика, а не поверх
            # первого финального кандидата, который уже забраковала форма.
            st["draft"] = best_draft
            final_version = best_version + attempt
            fw = writer_version(final_version, mode="final", parent=best_version,
                                issues=issues, momus_text=momus_text,
                                violations=violations)
            if not fw.get("ok"):
                st["draft"] = best_draft
                st["best_version"] = best_version
                return abort("finalizing", "финальный писатель не дал документа: "
                             + str(fw.get("why") or "нет ответа"))
            candidate = str(fw.get("answer") or "").strip()
            st["draft"] = candidate
            run.write_draft(final_version, candidate,
                            model=str(fw.get("model") or ""),
                            provider=str(fw.get("backend") or fw.get("provider") or ""),
                            seconds=float(fw.get("seconds") or 0),
                            answer_seconds=float((fw.get("phases") or {}).get("answer") or 0),
                            parent=best_version, reason="финальная сборка")
            stages["finalizing"] = utc_stamp()
            save_session(cwd, sid, st)

            if momus:
                mo = momus_check(candidate, final_version, "momus_repeat")
                if mo.get("sid"):
                    if (err := persist("finalizing")):
                        return err
                    return mo
                st["momus"] = mo
                if not mo.get("ok"):
                    return abort("finalizing", "повторный Момус не ответил: "
                                 + str(mo.get("why") or "нет ответа"))
                stages["checked"] = utc_stamp()
                run.set_stage("checked")
                save_session(cwd, sid, st)

            problems = final_form_problems(cwd, spec, candidate, draft=best_draft)
            if not problems:
                pipeline["form_ok"] = True
                break
            violations = tuple(problems)
            stages.pop("finalizing", None)
            stages.pop("checked", None)
            pipeline.pop("form_ok", None)
            save_session(cwd, sid, st)
            if attempt == 2:
                st["draft"] = best_draft
                st["best_version"] = best_version
                st["form_problems"] = list(problems)
                return abort("finalizing", "финальный текст не прошёл проверку формы: "
                             + "; ".join(f"{p['code']}: {p['detail']}" for p in problems))

        run.set_best(final_version)
        st["best_version"] = final_version
        # Замечания критика закрыл финальный писатель: они остаются в служебном блоке и
        # отчёте, но на `ready` больше не влияют. Число до сборки — для отчёта.
        st["issues_before_final"] = list(issues)
        if (err := persist("checked" if momus else "finalizing", final=True)):
            return err
        save_session(cwd, sid, st)
        emit_event("check", stage="form",
                   status="ok" if pipeline.get("form_ok") else "issues")
        say("  форма финального текста: принята")

    st.setdefault("pipeline", {})["completed_once"] = True
    run.update_manifest(completed_once=True)
    final_status = ("done" if (run.manifest().get("artifact") or {}).get("status") == "ready"
                    else "partial")
    run.update_state(status=final_status, current="", completed_once=True,
                     best_version=best_version)
    try:
        write_run_report(run, st, settings, status=final_status,
                         usage=usage, elapsed=time.time() - started)
    except Exception as exc:  # noqa: BLE001
        run.event("report_error", f"отчёт не записан: {type(exc).__name__}: {exc}")
    emit_event("done", sid=sid, status=final_status,
               artifact=st.get("path") or "", report=(st.get("report") or {}).get("md", ""),
               seconds=round(time.time() - started, 1))
    return {"ok": True, "sid": sid, "stage": "done", "state": st,
            "seconds": round(time.time() - started, 1),
            "timing": st.get("timing")}


def report_make(res: dict) -> str:
    """Отчёт производства. Панель разбирает его же, поэтому формат стабилен."""
    L = [f"# Артефакт · {utc_label()}", "", f"Сессия: `{res['sid']}`", ""]
    if res.get("stage") == "planning" and res.get("questions"):
        L += ["Планировщик спрашивает — ответьте, и он продолжит. На каждый вопрос есть "
              "рекомендация: с ней можно согласиться одним словом.", ""]
        for i, q in enumerate(res["questions"], 1):
            L += [f"**{i}. {q.get('q', '')}**", ""]
            if q.get("why"):
                L.append(f"   _{q['why']}_")
            if q.get("rec"):
                L.append(f"   → рекомендую: {q['rec']}")
            L.append("")
        L += ["Кнопка «Хватит, работай» строит план по тому, что уже известно, и называет "
              "в нём невыясненное."]
        report = (res.get("state") or {}).get("report") or res.get("report") or {}
        if report.get("md"):
            L += ["", f"Отчёт: `{report['md']}`"]
        metrics = (res.get("state") or {}).get("metrics") or {}
        if metrics:
            L += ["", f"Планирование: {metrics.get('calls', 0)} вызовов, "
                      f"{metrics.get('tokens_in', 0) + metrics.get('tokens_out', 0)} токенов."]
        return "\n".join(L)

    st = res.get("state") or {}
    stages = st.get("stages") or {}
    L += ["| Этап | Когда |", "|---|---|"]
    names = {"enriched": "обогащение базой", "planned": "план", "drafted": "черновик",
             "reviewed": "критик", "finalizing": "финальный писатель", "checked": "Момус"}
    for stage in MAKE_STAGES:
        L.append(f"| {names[stage]} | {stages.get(stage) or '— не пройден'} |")
    L += ["", f"Документ: `{st.get('path', '—')}`"]
    if st.get("artifact_id"):
        L.append(f"Номер: `{st['artifact_id']}`")
    if (st.get("spec") or {}).get("deliverable"):
        L.append(f"Поставляемый документ: `{st.get('doc', '')}_v{st.get('version', '')}.md` · "
                 "статус `draft` до приёмки")
    cov = st.get("pmi_coverage") or {}
    if cov.get("required"):
        L.append(f"Покрытие ПМИ: {cov.get('covered')}/{cov.get('required')}")
        if cov.get("missing"):
            L.append("Без пункта проверки: " + ", ".join(cov["missing"]))
    if st.get("issues"):
        L += ["", f"Критик нашёл замечаний: {len(st['issues'])} — они в самом документе."]
    if "issues_before_final" in st:
        L += ["", f"Финальная сборка: замечаний до неё — "
                  f"{len(st.get('issues_before_final') or [])}."]
    problems = st.get("form_problems") or []
    if problems:
        L += ["", "Форма не принята: " + "; ".join(
            f"{p.get('code', '?')}: {str(p.get('detail') or '')[:160]}"
            for p in problems[:5])]
    mo = st.get("momus") or {}
    if mo.get("ok"):
        L += ["", (f"Момус: {momus_summary(mo)}" if not mo.get("unsupported")
                   else f"⛔ Момус: {momus_summary(mo)} — раздел «Под "
                        f"вопросом» в документе. В чистовик это не переносится.")]
    if (not stages.get("finalizing") or not stages.get("checked")
            or not (st.get("pipeline") or {}).get("form_ok")):
        L += ["", "Цепочка не пройдена до конца: документ лежит со `status: draft`. "
                  "Продолжить — тем же `--session`."]
    if st.get("final_check") == "critic_rejected":
        L += ["", "Критик не принял документ после двух исправлений: сохранён лучший "
                  "черновик, финальный Момус не запускался."]
    report = st.get("report") or {}
    if report.get("md"):
        L += ["", f"Отчёт: `{report['md']}`"]
    metrics = st.get("metrics") or {}
    if metrics:
        L += ["", "## Отчёт о работе", "",
              f"Время: {res.get('seconds', 0)} с · вызовов: {metrics.get('calls', 0)} · "
              f"токены: вход {metrics.get('tokens_in', 0)}, "
              f"выход {metrics.get('tokens_out', 0)}"
              + (" (оценка/нет данных)" if metrics.get("tokens_estimated") else ""),
              f"Модели: {', '.join(metrics.get('models') or []) or 'нет данных'} · "
              f"запасных: {metrics.get('fallbacks', 0)}"]
    timing = st.get("timing") or {}
    if timing and ((timing.get("other_wait_ms") or 0) or (timing.get("service_wait_ms") or 0)):
        try:
            import timing as T
            work = timing.get("work_ms")
            other = timing.get("other_wait_ms") or 0
            service = timing.get("service_wait_ms") or 0
            L += ["", "## Работа и ожидание", ""]
            if isinstance(work, (int, float)):
                L.append(f"- Работа: {T.format_duration(work)}")
            L.append(f"- Пауза человека: {T.format_duration(other)}")
            if service:
                L.append(f"- Ожидание внешних сервисов: {T.format_duration(service)}")
        except Exception:  # noqa: BLE001 — старая копия кита не ломает отчёт
            pass
    return "\n".join(L)


def clean_coverage(raw) -> dict:
    """Покрытие от критика — в вид, пригодный для заголовка артефакта.

    Модель возвращает JSON, а не гарантию: критик отдавал то строку вместо словаря —
    и `agent:make` падал на самом последнем шаге, теряя всю работу прогона, — то значение
    с переводом строки, и оно дописывало во frontmatter собственное поле. Найдено критиком.
    """
    if not isinstance(raw, dict):
        return {}
    out = {}
    for k, v in raw.items():
        key = " ".join(str(k).split())
        val = " ".join(str(v).replace(":", " ").split())[:60]
        if key and val:
            out[key] = val
    return out


PASSPORT_TOKEN = re.compile(r"^[\w][\w.:\-/]{0,80}$")
# Что значит идентификатор в `--from`: префикс (последний сегмент ключа до номера) → поле паспорта.
FROM_FIELDS = {"REQ": "implements", "AC": "covers", "SPEC": "parent", "US": "parent", "ART": "parent"}


def passport_token(value) -> str:
    """Значение поля паспорта: слова, точки, дефисы, двоеточия, косые — без пробелов и переводов строки."""
    value = str(value or "").strip()
    return value if PASSPORT_TOKEN.match(value) else ""


def parse_from(values) -> tuple:
    """`--from REQ-042 --from SPEC-012` → ({поле: [идентификаторы]}, ошибка).

    Префикс определяет поле паспорта: REQ — реализует (`implements`), AC — покрывает (`covers`),
    SPEC, US, ART — родитель (`parent`, он один). Ключ Requirement Yogi (`RU.PRJ.REQ-010`) читается по
    последнему сегменту. Что не узнано — ошибка вызова: связь, молча не попавшая в шапку, хуже отказа.
    """
    links: dict = {}
    bad: list = []
    for raw in values or []:
        for token in re.split(r"[,\s]+", str(raw).strip()):
            if not token:
                continue
            m = re.search(r"(?:^|\.)([A-Za-z]+)-[\w.\-]*\d$", token) if len(token) <= 81 else None
            field = FROM_FIELDS.get(m.group(1).upper()) if m and passport_token(token) else None
            if not field:
                bad.append(token)
                continue
            if re.match(r"^[A-Za-z]+-", token):
                token = token.split("-", 1)[0].upper() + "-" + token.split("-", 1)[1]      # req-042 → REQ-042
            have = links.setdefault(field, [])
            if token not in have:
                have.append(token)
    if bad:
        return links, ("не знаю, чем считать " + ", ".join(bad) + " — принимаются REQ-…, AC-…, US-…, "
                       "SPEC-…, ART-… (ключ Requirement Yogi — по последнему сегменту)")
    if len(links.get("parent", [])) > 1:
        return links, "родитель у артефакта один, а указано: " + ", ".join(links["parent"])
    return links, ""


def passport_lines(st: dict, draft_cards: list) -> list:
    """Строки шапки со связями артефакта: `implements`, `parent`, `covers`.

    `implements` — объявленные через `--from` и карточки REQ-NNN, на которые документ сослался (он стоит
    на этом требовании; правится рукой в шапке, если сослался только для контекста)."""
    links = st.get("links") or {}
    implements = [x for x in links.get("implements") or [] if passport_token(x)]
    for name in draft_cards:
        m = re.match(r"(REQ-\d+)(?!\d|\.\d)", name)
        if m and m.group(1) not in implements:
            implements.append(m.group(1))
    out = []
    if implements:
        out.append("implements: [" + ", ".join(implements) + "]")
    parent = next((x for x in links.get("parent") or [] if passport_token(x)), "")
    if parent:
        out.append(f"parent: {parent}")
    covers = [x for x in links.get("covers") or [] if passport_token(x)]
    if covers:
        out.append("covers: [" + ", ".join(covers) + "]")
    return out


def ref_key_line(spec: dict, st: dict) -> list:
    """`ref_key` и `ref_scheme` паспорта: ключ Requirement Yogi документа по маске вида (`ref_mask`), непрозрачным
    значением. Маски нет или ключа в тексте нет — пусто: ключ заводит реестр, а не движок."""
    mask = str(spec.get("ref_mask") or "").strip()
    if not mask:
        return []
    try:
        import id_registry as IDR
    except ImportError:
        return []
    key = passport_token(IDR.own_key(st.get("draft") or "", mask))
    return [f"ref_key: {key}", "ref_scheme: ry"] if key else []


def artifact_number(cwd: str, st: dict) -> str:
    """Номер артефакта (`ART-0007`): выдаётся один раз на сессию и дальше хранится в ней.

    Выдаёт его реестр идентификаторов под замком, поэтому два параллельных прогона номер не делят.
    Нет модуля (движок проекта обновлён не целиком) или замок занят — документ пишется без номера:
    потерять работу из-за номера хуже, чем выдать его позже (следующая запись шапки попробует снова)."""
    if st.get("artifact_id"):
        return str(st["artifact_id"])
    try:
        import id_registry as IDR
        st["artifact_id"] = IDR.allocate("ART", cwd)
    except (ImportError, OSError, RuntimeError, ValueError):
        return ""
    return st["artifact_id"]


def write_artifact(cwd: str, st: dict):
    """Положить документ в объявленную папку с шапкой этапов. → путь или {ok: false, why}.

    Файл пишет движок, а не модель: так путь всегда внутри объявленной папки, шапка
    всегда собрана кодом, а не текстом из ответа, и точка записи одна — значит откат
    возможен. Ровно это правило спасло базу от переписанных словарей.

    Документ появляется **сразу после обогащения**, ещё пустым, и растёт по мере
    работы. Причина: сессия в `Workspaces/` служебная, туда никто не ходит, и ответы на
    вопросы планировщика, живущие только там, потеряны для всех, кроме движка. Файл в
    папке артефактов человек видит и может открыть с первой минуты.

    Пока цепочка не пройдена, он лежит со `status: draft` и незакрытыми точками в шапке.
    Прятать сделанную работу нельзя — человек хочет её видеть; выдавать непроверенное за
    готовое тоже нельзя — оно уедет заказчику.

    Поставляемый документ (`spec["deliverable"]`) пишется под именем `<doc>_v<version>.md`: имя выбрано
    человеком, и суффикс `-2` у него был бы другим документом. Чужое имя — отказ, а не переименование.
    """
    spec, stages = st["spec"], st["stages"]
    import make_kinds as MK
    from aurora_common import safe_part
    why = MK.out_problem(spec["out"])
    if why:
        # Сессия могла начаться до проверки в make_spec — каталог с именем файла не создаём.
        raise ValueError(f"папка результата не годится: {why}")
    out_dir = os.path.join(cwd, spec["out"])
    os.makedirs(out_dir, exist_ok=True)
    title = (st["idea"].strip().splitlines() or ["документ"])[0][:80]
    deliverable = bool(spec.get("deliverable"))
    if deliverable:
        if st.get("renamed_from"):
            return {"ok": False, "why": "документ с таким именем уже есть"}
        name = f"{safe_part(st.get('doc'))}_v{safe_part(st.get('version'))}"
    else:
        name = artifact_stem(st["idea"], st["kind"])
    # Своя сессия пишет в свой же файл — критик и Момус дописывают шапку того, что уже
    # положил воркер. Чужой файл не трогаем: молча затереть документ, который человек
    # писал руками, значит потерять его без следа — в git он мог и не попасть.
    # Найдено на живом прогоне, после того как код был написан.
    if st.get("path"):
        path = os.path.join(cwd, st["path"])          # продолжение: файл уже выбран
    else:
        path = os.path.join(out_dir, f"{name}.md")
        if os.path.exists(path) and f"session: {st['sid']}" not in read_text_file(path, 2000):
            if deliverable:
                return {"ok": False, "why": "документ с таким именем уже есть"}
            n = 2
            while os.path.exists(os.path.join(out_dir, f"{name}-{n}.md")):
                n += 1
            path = os.path.join(out_dir, f"{name}-{n}.md")
            st["renamed_from"] = f"{name}.md"
    # Готов — значит прошёл ВСЕ проверки. Момус, нашедший шесть утверждений без опоры,
    # весит не меньше критика: документ с домыслами уходит заказчику так же легко, как
    # документ не по форме. Найдено на живом прогоне: `status: ready` при `unsupported: 6`.
    unsupported = int(((st.get("momus") or {}).get("unsupported") or 0))
    pipeline = st.get("pipeline") or {}
    # Старая сессия (в ней нет `pipeline_version`) читается по прежним правилам: `checked`
    # без `finalizing` — готовая работа прежнего движка, а не новая, брошенная на середине.
    # Но только если она действительно была готова: старый `critic_rejected` или файл со
    # `status: draft` готовыми не были и задним числом ими не становятся.
    explicit_legacy = bool(st.get("legacy_ready"))
    if explicit_legacy:
        legacy_ready = legacy_ready_state(cwd, st, synthetic_final=True)
    elif not st.get("pipeline_version"):
        legacy_ready = legacy_ready_state(cwd, st)
    else:
        legacy_ready = False
    form_ok = bool(pipeline.get("form_ok")) or legacy_ready
    if explicit_legacy and not legacy_ready:
        # Заявка «это готовая старая работа» не подтвердилась. Синтетические
        # `finalizing`/`checked` не должны превратить `critic_rejected` или draft в ready.
        form_ok = False
        st["legacy_ready"] = False
        st.setdefault("pipeline", {})["form_ok"] = False
    if legacy_ready and not stages.get("finalizing"):
        # У старой готовой работы финальной сборки не было; в шапке она обозначает
        # ту же точку, что `checked`, иначе панель сочтёт готовый файл брошенным.
        stages["finalizing"] = stages.get("checked")
    # `form_ok` — заявление сессии, а не доказательство. Для нового артефакта шаблон и форма
    # перепроверяются здесь, у единственной точки записи: шаблон могли удалить или заменить
    # после стартовой проверки, а `pipeline.form_ok` мог остаться от прошлой попытки.
    new_artifact = bool(st.get("pipeline_version")) or bool(stages.get("finalizing"))
    if new_artifact and not legacy_ready:
        check_spec = dict(spec)
        if st.get("template_sha256"):
            check_spec.setdefault("template_sha256", st["template_sha256"])
        why_tpl = MK.template_problem(cwd, check_spec)
        problems = ([{"code": "template-problem", "detail": why_tpl}] if why_tpl
                    else final_form_problems(cwd, check_spec, st.get("draft") or ""))
        if problems:
            form_ok = False
            st.setdefault("pipeline", {})["form_ok"] = False
            st["form_problems"] = problems
        else:
            st.pop("form_problems", None)
    else:
        st.pop("form_problems", None)
    mom = st.get("momus") or {}
    mom_ok = bool(mom.get("clean")) or legacy_ready
    # Документ, который сослался на непроверенную карточку (режим bootstrap пускает draft в
    # пак), по статусу неотличим от построенного на знании — поэтому `ready` ему закрыт, а
    # опора названа в шапке и в «Допущениях». Выход — довести карточки до доверия или
    # снять bootstrap (`verified_threshold_pct`): тогда непроверенного в паке нет.
    import ctx_pack as CP
    from aurora_common import card_stem, link_refs
    unver = set(CP.unverified_names(st.get("pack") or ""))
    lean = [c for c in dict.fromkeys(
        card_stem(x) for x in link_refs(st.get("draft") or "") if x.strip()) if c in unver]
    # `ready` — документ прошёл финального писателя, повторного Момуса и проверку формы,
    # причём форму проверила сама запись, а не только флаг в сессии. Старый артефакт
    # проходит по `legacy_ready`, который тоже проверяет замечания и статус файла.
    done = (
        (legacy_ready or (bool(stages.get("finalizing")) and bool(stages.get("checked"))
                          and form_ok))
        and mom_ok
        and not unsupported
        and not lean
    )
    # Поставляемый документ уходит заказчику только после human review и `ship:release`.
    # Автоматическая цепочка может быть безупречной, но `ready` здесь означал бы «можно
    # сдавать» без человека — поэтому режим всегда оставляет `draft`.
    pmi_cov = {}
    if deliverable and str(st.get("kind") or "").strip() == "pmi":
        pmi_cov = pmi_coverage(cwd, st.get("draft") or "")
        if pmi_cov.get("required"):
            st["pmi_coverage"] = pmi_cov
        else:
            st.pop("pmi_coverage", None)
    if deliverable:
        done = False
    # `based_on` — карточки, на которые документ СОСЛАЛСЯ, а не весь пак: сорок карточек
    # в контексте и три ссылки в тексте значат, что документ стоит на трёх. Пак — это
    # «что мы дали», основания — «на чём стоит».
    # Разбор ссылок — общий на движок: своя регулярка не знала про якоря, и
    # «[[Заявка-1#Статусы]]» не сходилась с карточкой «Заявка-1» — настоящее основание
    # объявлялось выдумкой. Найдено критиком после реализации.
    cited = list(dict.fromkeys(
        card_stem(x) for x in link_refs(st.get("draft") or "") if x.strip()))
    in_pack = {h.split(" — ")[0].strip()
               for h in re.findall(r"^## (.+)$", st.get("pack") or "", re.M)}
    grounded = [c for c in cited if c in in_pack]
    head = ["---", f'title: "{title.replace(chr(34), "")}"',
            f"type: {st['kind']}"]
    if deliverable:
        # Контракт поставляемого документа: имя выбрано человеком, версия дублируется в `version` для
        # старых читателей, шаблон назван явно — по нему видно, по какой форме собрано.
        doc_token = str(st.get("doc") or "").replace(chr(34), "")
        version_token = str(st.get("version") or "").replace(chr(34), "")
        template_token = str(spec.get("template") or "").replace(chr(34), "")
        head += ["deliverable: true",
                 f'doc: "{doc_token}"',
                 f'doc_version: "{version_token}"',
                 f'version: "{version_token}"',
                 f'template: "{template_token}"']
        if pmi_cov.get("required"):
            head += [f'pmi_coverage: "{pmi_cov["covered"]}/{pmi_cov["required"]}"',
                     "pmi_missing: " + json.dumps(pmi_cov["missing"], ensure_ascii=False)]
    head += [f"status: {'ready' if done else 'draft'}",
             f"created: {TODAY_STR}", f"updated: {TODAY_STR}", "built: machine"]
    # Паспорт артефакта v1 (BL-TEAM-07): номер выдаёт код под замком, связи берутся из `--from` и из
    # карточек REQ, на которые документ сослался; время этапов и число обращений к модели — для
    # метрик цикла. Поля паспорта не уходят наружу: публикация режет шапку, а не только производство.
    # Шапка собирается движком, значения проходят `passport_token`: перевод строки в них не попадёт.
    artifact_id = artifact_number(cwd, st)
    if artifact_id:
        head.append(f"artifact_id: {artifact_id}")
    head += passport_lines(st, grounded)
    ref = ref_key_line(spec, st)
    if ref:
        head += ref
    head.append(f"session: {st['sid']}")
    if st.get("pipeline_version"):
        head.append(f"pipeline_version: {int(st['pipeline_version'])}")
    started = passport_token(st.get("started"))
    finished_stage = (passport_token(stages.get("checked"))
                      if (stages.get("finalizing") or legacy_ready) else "")
    if started:
        head.append(f"started: {started}")
    if started and finished_stage:
        head.append(f"finished: {finished_stage}")
    if st.get("model_calls"):
        head.append(f"model_calls: {int(st['model_calls'])}")
    head.append("pipeline:")
    for stage in MAKE_STAGES:
        head.append(f"  {stage}: {stages.get(stage) or '—'}")
    head.append(f"  form_ok: {'true' if form_ok else 'false'}")
    if st.get("issues"):
        head.append(f"review_issues: {len(st['issues'])}")
    mo = st.get("momus") or {}
    if mo.get("ok"):
        head.append(f"unsupported: {unsupported}")
    # Сослалась на то, чего в паке не было, — назвала то, чего ей не давали. Тот же
    # класс, что утверждение без опоры, и место ему там же: Момус имён не проверяет.
    invented = [c for c in cited if c not in in_pack]
    if grounded:
        head.append("based_on: [" + ", ".join(f'"[[{c}]]"' for c in grounded) + "]")
    if lean:
        head.append("basis_unverified: [" + ", ".join(f'"[[{c}]]"' for c in lean) + "]")
    cov = st.get("coverage") or {}
    if cov:
        head.append("coverage: " + ", ".join(f"{k}={v}" for k, v in cov.items()))
    task = spec.get("task") or {}
    if any(str(v).strip() for v in task.values()):
        head.append("task:")
        for k, v in task.items():
            if not v:
                continue
            head.append(f"  {k}: {', '.join(v) if isinstance(v, list) else v}")
    # Родителя страницы в шапку не пишем: место публикации берёт `ship:publish` из настроек вида (`publish_url`,
    # `publish_path`) в момент публикации. Записанный здесь адрес навсегда затенял бы смену настройки.
    head.append("---")
    # Модель нередко возвращает документ вместе с YAML-шапкой: она видит её в шаблоне и
    # честно повторяет. Приклеить свою поверх значит получить в файле две шапки — вторую
    # любой разборщик прочитает как текст, а Obsidian покажет мусором. Своя шапка одна,
    # и собирает её движок. Найдено на живом прогоне.
    draft = st["draft"].strip()
    if draft.startswith("---"):
        end = draft.find("\n---", 3)
        if end != -1:
            theirs = draft[3:end]
            draft = draft[end + 4:].lstrip("\n")
            # Заголовок из их шапки не выбрасываем: модель писала его про этот документ,
            # и он точнее, чем первая строка задачи.
            m = re.search(r'^title:\s*"?(.+?)"?\s*$', theirs, re.M)
            if m and len(m.group(1)) > 5:
                head[1] = f'title: "{m.group(1).replace(chr(34), "")}"'
    body = [draft.rstrip() if draft else
            "_Документ ещё не написан: цепочка производства не дошла до воркера._", ""]
    made = [MADE_MARK, ""]
    if st.get("clarifications"):
        made += ["## Уточнения", "",
                 "Что спросил планировщик и что ответил аналитик. Пишется сразу после "
                 "ответа: работа человека не должна зависеть от того, дошла ли цепочка "
                 "до конца.", ""]
        for c in st["clarifications"]:
            made.append(f"- **{c.get('q', '')}** → {c.get('a', '')}")
        made.append("")
    if st.get("assumptions") or lean:
        made += ["## Допущения", "",
                 "Решения, принятые без ответа человека. Источник у каждого свой: "
                 "«не спросили» — недоработка опроса, «решила модель» — обычная работа "
                 "с умолчанием.", ""]
        for a in st.get("assumptions") or []:
            made.append(f"- {a.get('text', '')} · _{a.get('by', 'решила модель')}_")
        if lean:
            made.append("- опора на непроверенное: " + ", ".join(f"`[[{c}]]`" for c in lean)
                        + " · _карточки не прошли доверие, документ не может быть `ready`_")
        made.append("")
    if pmi_cov.get("required"):
        made += ["## Покрытие ПМИ", "",
                 f"Согласованных требований: {pmi_cov['required']}; названо в документе: "
                 f"{pmi_cov['covered']}.", ""]
        if pmi_cov["missing"]:
            made += ["Без пункта проверки: "
                     + ", ".join(f"`{req}`" for req in pmi_cov["missing"])
                     + ". Документ остаётся `draft`, пока пункты не появятся.", ""]
    if st.get("issues"):
        made += ["## Замечания критика", ""] + [f"- {x}" for x in st["issues"]] + [""]
    if (mo.get("ok") and not mo.get("clean")) or invented:
        made += ["## Под вопросом", "",
                 "Модель назвала то, чего в контексте не было. В чистовик это не "
                 "переносится, даже если выглядит разумно.", ""]
        if mo.get("ok") and not mo.get("clean"):
            made += momus_section(mo)
        if invented:
            made += ["Ссылки на карточки, которых не было в контексте: "
                     + ", ".join(f"`[[{c}]]`" for c in invented[:10]), ""]
    if st.get("gaps"):
        made += ["## Чего не хватает", "",
                 "Документ не написан: в базе не нашлось знания для содержательной части. "
                 "Ниже причина, по которой производство остановилось.", ""]
        made += [f"- {str(x)[:1000]}" for x in st.get("gaps") or []]
        made.append("")
    if st.get("plan"):
        made += ["## План, по которому собран", "", st["plan"].rstrip(), ""]
    body += made
    write_text_atomic(path, "\n".join(head) + "\n\n" + "\n".join(body))
    return os.path.relpath(path, cwd)


# --------------------------------------------------------- журнал решений: черновик из источника
#
# `agent:decide` читает источник (протокол встречи, ответ на вопрос Q-NNN, файл проекта) и предлагает
# запись о решении со статусом `proposed`. Модель не принимает решений и не пересказывает по памяти: каждый
# вариант и само решение несут дословную цитату источника, а проверяет цитаты код. Что цитаты не нашло,
# остаётся в карточке под маркером в разделе «Под вопросом», и пока он не разобран, решение не принять
# (`kb:decide-accept`). Принимает человек.

PROMPT_DECIDE = """Ты — системный аналитик. Из ИСТОЧНИКА ниже оформи запись о решении (Decision Record): что решили, \
из чего выбирали и почему не выбрали остальное.

{rule}

Правила:
- Только то, что сказано в источнике. Ни одного факта из общих знаний, ни одного придуманного варианта. \
Решения в источнике нет — верни {{"none": "почему"}}.
- Варианты — только те, что назвал источник. К каждому — поле quote: дословная цитата из источника \
(10–300 знаков, слово в слово, без пересказа). Нет цитаты — вариант не включай.
- У отклонённого варианта why_not — причина, названная в источнике; не названа — пустая строка, не выдумывай.
- decision — что решили (и кто участвовал, если источник называет людей); decision_quote — дословная цитата.
- affects — понятия и документы, которых решение касается, как они названы в источнике.
- replaces — номера прежних решений DR-NNNN, только если источник прямо говорит, что решение заменяет прежнее.
- Деловой русский, настоящее время, без оценок и вопросов.
{topic}
ИСТОЧНИК ({label}):
{source}

Ответ — один JSON-объект, без текста вокруг:
{{"title": "краткая формулировка решения", "context": "какая задача потребовала решения", \
"options": [{{"name": "...", "chosen": true, "pros": "...", "cons": "...", "why_not": "", "quote": "..."}}], \
"decision": "...", "decision_quote": "...", "consequences": ["..."], "affects": ["..."], "replaces": []}}
"""
DECIDE_SOURCE_LIMIT = 60_000


def quote_key(text: str) -> str:
    """Цитата для сверки с источником: без различий в пробелах, регистре, кавычках, тире и «ё»."""
    text = str(text or "")
    for a, b in (("«", '"'), ("»", '"'), ("“", '"'), ("”", '"'), ("—", "-"), ("–", "-"), ("ё", "е"), ("Ё", "Е")):
        text = text.replace(a, b)
    return " ".join(text.lower().split())


def decide_list(value) -> list:
    """Поле ответа модели как список: строка — один элемент, не список символов; остальное — пусто."""
    return [value] if isinstance(value, str) else [x for x in value if isinstance(x, str)] if isinstance(value, list) else []


def decide_flag(value) -> bool:
    """«chosen» из ответа модели: только истина или слова «true/да/yes» — строка «false» истиной не считается."""
    return value is True or str(value).strip().lower() in ("true", "да", "yes")


def decide_clean(text, limit: int = 600) -> str:
    """Строка из ответа модели в карточку: одна строка, без ссылок `[[…]]`, заготовок `{{…}}` и разметки."""
    text = " ".join(str(text or "").split())
    # Картинка, ссылка и тег подгружаются при открытии карточки (Obsidian, просмотр на сервере): текст источника, ведущий
    # модель, мог бы вынести кусок протокола в адрес. Остаётся подпись, адрес и разметка уходят.
    text = re.sub(r"!?\[([^\]]*)\]\([^)]*\)", r"\1", text)
    text = re.sub(r"(?i)</?(?:img|a|script|iframe|link|svg|video|audio|object|embed|style|source|meta|form|input|button|base|picture|image|body|html)\b[^<>]{0,300}>", " ", text)           # теги, что грузят чужое; «a < b» и «<10 МБ» остаются
    text = re.sub(r"(?i)\b(?:https?|ftp)://\S+|\bwww\.\S+", "", text)
    text = re.sub(r"\[\[([^\]]*)\]\]", r"\1", text).replace("{{", "(").replace("}}", ")")
    return " ".join(text.split()).lstrip("#>-* ").strip()[:limit]


def decide_readable(cwd: str, path: str) -> bool:
    """Можно ли отдать файл модели как источник: текст проекта (.md, .txt) по общей границе чтения — ссылки наружу,
    файлы с доступами и служебные папки закрыты. Путь приходит от человека или из карточки вопроса: не доверяем."""
    from aurora_common import code_model_refusal, read_verdict
    try:
        rel = os.path.relpath(path, cwd).replace("\\", "/")
    except ValueError:                      # Windows: другой диск
        return False
    return (not rel.startswith("..") and os.path.isfile(path) and path.lower().endswith((".md", ".txt"))
            and not read_verdict(path, cwd, strict=True, every_file=True)
            and not code_model_refusal(cwd, rel))      # клон кода — модели только с разрешения репозитория


def decide_source(cwd: str, ref: str) -> tuple:
    """→ (подпись, текст, имя карточки-источника или пусто, ошибка). Источник — `Q-NNN` или файл проекта."""
    ref = (ref or "").strip()
    if not ref:
        return "", "", "", "нужен источник: --source «файл проекта» или «Q-NNN»"
    # вопрос — запись человека: мастер лежит в Raw/questions, в базе его зеркало; рукописная карточка до переноса — в базе
    bases = [os.path.join(cwd, "Raw", "questions"), os.path.join(cwd, "AuroraKnowledgeDB", "Questions")]
    m = re.match(r"(?i)^Q-(\d{1,9})$", ref)
    if m:
        base, hits = bases[0], []
        for base in bases:
            hits = [f for f in sorted(os.listdir(base) if os.path.isdir(base) else [])
                    if re.match(rf"(?i)^Q-0*{int(m.group(1))}(?!\d)", f) and f.endswith(".md")]
            if hits:
                break
        if not hits:
            return "", "", "", f"вопроса {ref} нет в Raw/questions/ и AuroraKnowledgeDB/Questions/"
        path = os.path.join(base, hits[0])
        text = read_text_file(path, DECIDE_SOURCE_LIMIT)
        from aurora_common import frontmatter as head_fields
        answer = (head_fields(text).get("answer_source") or "").strip().strip("\"'")          # только шапка: строка тела не выбирает файл
        if answer:
            extra = os.path.join(cwd, answer)
            if decide_readable(cwd, extra):
                text += "\n\n--- Ответ: " + answer + " ---\n\n" + read_text_file(extra, DECIDE_SOURCE_LIMIT)
        return hits[0][:-3], text, hits[0][:-3], ""
    path = os.path.normpath(os.path.join(cwd, ref))
    if not decide_readable(cwd, path):
        return "", "", "", f"источника «{ref}» нет в проекте (нужен текстовый файл .md или .txt внутри проекта или Q-NNN)"
    rel = os.path.relpath(path, cwd).replace("\\", "/")
    text = read_text_file(path, DECIDE_SOURCE_LIMIT)
    if not text.strip():
        return "", "", "", f"источник «{ref}» пуст или не читается как текст"
    card = os.path.splitext(os.path.basename(path))[0] if rel.startswith("AuroraKnowledgeDB/") else ""
    return rel, text, card, ""


def build_decision(cwd: str, ans: dict, source: str, label: str, card: str, owner: str, number: int,
                   known: dict, extra_affects: list, today: str) -> dict:
    """Ответ модели → текст карточки решения и перечень непроверенного.

    `known` — {сравнимое имя: имя карточки} базы. Вариант и решение, чьей цитаты нет в источнике дословно,
    остаются в карточке с маркером и названы в «Под вопросом»; несуществующие карточки не становятся ссылками."""
    ident = f"DR-{number:04d}"
    skey = quote_key(source)

    used: set = set()

    def found(quote, shared: bool = False) -> bool:
        """Цитата есть в источнике дословно, содержательна (не меньше трёх слов и пятнадцати букв) и не повторяет
        цитату другого варианта: вариант с чужой цитатой не подтверждён. `shared` — цитата решения может
        совпасть с цитатой выбранного варианта."""
        key = quote_key(quote)
        if len(re.findall(r"\w+", key)) < 3 or sum(ch.isalpha() for ch in key) < 15 or key not in skey:
            return False
        if key in used and not shared:
            return False
        used.add(key)
        return True

    title = decide_clean(ans.get("title"), 120).replace('"', "")
    doubts: list = []
    rows = []
    for opt in [o for o in (ans.get("options") if isinstance(ans.get("options"), list) else []) if isinstance(o, dict)][:8]:
        name = decide_clean(opt.get("name"), 160)
        if not name:
            continue
        chosen = decide_flag(opt.get("chosen"))
        ok = found(opt.get("quote"))
        n = sum(1 for r in rows if r.startswith("### ")) + 1
        rows.append(f"### {n}. {name} — {'выбран' if chosen else 'отклонён'}")
        for key, word in (("pros", "Плюсы"), ("cons", "Минусы")):
            if decide_clean(opt.get(key)):
                rows.append(f"- {word}: {decide_clean(opt.get(key))}")
        if not chosen and decide_clean(opt.get("why_not")):
            rows.append(f"- **Причина отказа:** {decide_clean(opt.get('why_not'))}")
        if ok:
            rows.append(f"- Источник: «{decide_clean(opt.get('quote'), 300)}»")
        else:
            rows.append("- ⚠ Цитаты нет в источнике: вариант назван моделью, подтвердите или удалите")
            doubts.append(f"Вариант «{name}»: дословной цитаты в источнике нет.")
        rows.append("")
    decision = decide_clean(ans.get("decision"), 600)
    if not found(ans.get("decision_quote"), shared=True):
        doubts.append("Решение: дословной цитаты в источнике нет.")
    # затронутые карточки: названные моделью и человеком — только существующие
    named = [decide_clean(x, 120) for x in decide_list(ans.get("affects"))]
    named += [decide_clean(x, 120) for x in extra_affects]
    affects = list(dict.fromkeys(known[quote_key(n)] for n in named if quote_key(n) in known))
    absent = [n for n in dict.fromkeys(named) if n and quote_key(n) not in known]
    if absent:
        doubts.append("Затронутые карточки, которых нет в базе: " + ", ".join(absent[:6]) + ".")
    older = []
    import kb_decide as KD
    for r in decide_list(ans.get("replaces"))[:4]:
        path, err = KD.find_dr(cwd, r.strip())
        if not err:
            older.append(os.path.splitext(os.path.basename(path))[0])
    for stem in older:
        doubts.append(f"Возможно, заменяет [[{stem}]]: подтвердите и выполните `kb:supersede` — само решение прежнее не меняет.")
    where = f"[[{card}]]" if card else "`" + decide_clean(label, 160).replace("`", "'") + "`"
    cons = [decide_clean(c, 300) for c in decide_list(ans.get("consequences")) if decide_clean(c, 300)]
    out = ["---", f'title: "{ident}: {title.replace(chr(34), "")}"', f'aliases: ["{ident}"]', "tags: [decision]", "type: decision",
           "template: akdb_decision_v1.0.md", "status: proposed", f"date: {today}", f'owner: "{owner}"',
           "supersedes: []", "superseded_by:", "applies_to: []", f"created: {today}", f"updated: {today}", "---", "",
           f"# {ident}: {title}", "", "## Контекст", f"{decide_clean(ans.get('context'), 600)} Источник: {where}.", "",
           "## Рассмотренные варианты", ""] + rows + ["## Решение", decision or title, "", "## Следствия"]
    out += [f"- {c}" for c in cons]
    if affects:
        out.append("- Затронутые карточки: " + ", ".join(f"[[{a}]]" for a in affects))
    out += ["", "## История", f"- {today} — создана ({owner}) по источнику {where}; черновик модели, принимает человек", ""]
    if doubts:
        out += ["## Под вопросом", "", "Модель назвала то, чего нет в источнике дословно. Перенесите проверенное в варианты и "
                "решение, остальное удалите — пока раздел не пуст, решение не принять.", ""] + [f"- {d}" for d in doubts] + [""]
    return {"id": ident, "title": title, "text": "\n".join(out), "doubts": doubts, "affects": affects,
            "options": sum(1 for r in rows if r.startswith("### "))}


def run_decide(cfg: dict, cwd: str, source: str, topic: str, owner: str, affects: list, apply: bool,
               call=None, today: str = "") -> dict:
    """Черновик решения из источника: чтение → модель → проверка цитат → карточка `proposed` (с `--apply`)."""
    call = call or AG.call_role
    from aurora_common import UNTRUSTED_RULE, untrusted         # чужой текст в запросе модели: ограждение и правило
    import card_types as CT
    import id_registry as IDR
    import kb_decide as KD
    who, err = KD.human_name(owner)
    if err:
        return {"ok": False, "why": err}
    label, text, card, err = decide_source(cwd, source)
    if err:
        return {"ok": False, "why": err}
    known = {quote_key(n): n for n in KD.known_names(cwd)}
    missing = [a for a in affects if quote_key(a) not in known]
    if missing:
        return {"ok": False, "why": "в базе нет карточки: " + ", ".join(missing) + " (проверьте имя)"}
    prompt = PROMPT_DECIDE.format(
        rule=UNTRUSTED_RULE, label=decide_clean(label, 160),
        topic=(f"\nТема, заданная человеком: {decide_clean(topic, 200)}\n" if topic.strip() else ""),
        source=untrusted(text, "источник решения: " + decide_clean(label, 160)))
    r = call(cfg, "planner", [{"role": "user", "content": prompt}], deadline=time.time() + AG.call_budget(cfg, "planner"))
    if not r["ok"]:
        return {"ok": False, "why": "модель не ответила: " + model_fail_note(r)}
    ans = parse_json(r["text"])
    if not isinstance(ans, dict):
        return {"ok": False, "why": "модель не вернула разбираемый ответ — повторите"}
    if ans.get("none"):
        return {"ok": False, "why": "в источнике решения не нашлось: " + decide_clean(ans["none"], 300)}
    if not decide_clean(ans.get("title"), 120):
        return {"ok": False, "why": "модель не сформулировала решение — повторите"}
    today = today or utc_today()
    try:
        number = int(IDR.peek("DR", cwd).split("-")[1]) if not apply else int(IDR.allocate("DR", cwd).split("-")[1])
    except (OSError, RuntimeError, ValueError) as e:             # замок выдачи занят дольше положенного или отметка недоступна
        return {"ok": False, "why": f"номер решения не выдан: {e}"}
    built = build_decision(cwd, ans, text, label, card, who, number, known, affects, today)
    remarks = [f"{p['id']}: {p['msg']}" for p in KD.lint_decision(built["text"], set(known.values()))]
    res = {"ok": True, "id": built["id"], "text": built["text"], "doubts": built["doubts"], "remarks": remarks,
           "source": label, "written": False, "path": ""}
    if not apply:
        return res
    # Решение — запись человека: черновик по его команде ложится новым мастер-файлом в Raw/decisions, а в базе остаётся
    # зеркало (`kb:record`). Существующие мастер-файлы не правятся: имя занято — отказ.
    import kb_record as KR
    rel = f"Raw/decisions/{built['id']}-{slug(built['title'])}.md"
    path = os.path.join(cwd, rel)
    if os.path.exists(path):
        return {**res, "ok": False, "why": f"{rel} уже есть ({built['id']} занят и пропущен)"}
    reg = CT.registry_for(cwd)
    why = KR.write_master(cwd, reg, rel, built["text"])
    if why:
        return {**res, "ok": False, "why": f"шаблон решения не принял запись ({built['id']} занят и пропущен): {why}"}
    KR.run_mirror(cwd, reg, True, only={"decision"})
    return {**res, "written": True, "path": rel}


def report_decide(res: dict, apply: bool) -> str:
    if not res.get("ok"):
        return f"# Решение не оформлено\n\n{res.get('why', '')}"
    L = [f"# Черновик решения {res['id']} · {utc_label()}", "", f"Источник: `{res['source']}`", ""]
    if res.get("written"):
        L += [f"Записано: `{res['path']}` (статус proposed).", ""]
    else:
        L += ["Предпросмотр: ничего не записано. Повторите с `--apply`, чтобы завести карточку.", "", res["text"], ""]
    if res.get("doubts"):
        L += [f"⚠ Не подтверждено источником: {len(res['doubts'])} — раздел «Под вопросом» в карточке:"] + \
             [f"- {d}" for d in res["doubts"]] + [""]
    if res.get("remarks"):
        L += ["До принятия поправьте:"] + [f"- {x}" for x in res["remarks"]] + [""]
    L.append("Принять или отклонить решение — `kb:decide-accept` (решает человек).")
    return "\n".join(L)



def read_text_file(path: str, limit: int = 200_000) -> str:
    if link_escapes(path):          # шаблон-ссылка на файл вне проекта модели не отдаём
        return ""
    try:
        return open(path, encoding="utf-8", errors="ignore").read(limit)
    except OSError:
        return ""


def ask_cfg(cfg: dict, role: str, backend: int = 0, model: str = "",
            explicit_role: bool = False) -> dict:
    """Настройка вопроса «Спросить»: роль цепочкой или ровно выбранная модель.

    `backend` — прежний выбор «бэкенд №N»: модель роли на этом провайдере. До 1.162.0 он
    подменял список провайдеров, а цепочки ролей (настройка кита с 1.153.0) его не читали —
    выбор в панели молча не действовал. `model` — «провайдер/модель», без запасных: человек
    выбирал сознательно, и молчаливая подмена хуже отказа. Момус проверяет ответ своей ролью.
    → новая настройка; непосильный выбор — ValueError с причиной.
    """
    if backend and not model:
        picked = [b for b in cfg["backends"] if b["n"] == backend]
        if not picked:
            raise ValueError(f"бэкенда №{backend} нет в настройке "
                             f"(есть: {', '.join(str(b['n']) for b in cfg['backends'])})")
        mine = next((b for b in AG.role_chain(cfg, role) if b["n"] == backend), None)
        name = (mine or {}).get("model") or AG.role_model(picked[0], role)
        if not name:
            raise ValueError(f"у бэкенда №{backend} нет модели для роли {role}")
        model = f"{picked[0].get('provider') or backend}/{name}"
    if model:
        return AG.pin_model(cfg, model, (role,))
    if explicit_role and not AG.role_chain(cfg, role):
        raise ValueError(f"у роли «{role}» нет моделей — раздел «Модели»")
    return cfg


def run_ask(cfg: dict, cwd: str, question: str, mode: str, max_cards: int,
            call=None, history: list = (), momus: bool = True, role: str = "worker",
            raptor: bool = False) -> dict:
    """Вопрос к базе: пак собирает движок, отвечает модель, ответ проверяется.

    Ядро `answer_core` делает поиск, рабочий набор, вызов и механические проверки.
    Здесь остаются только правила «Спросить»: тема уточнения, промпт, история и Момус.
    Это тот же путь, которым пользуется «Продуктивность», поэтому проверки и контракт
    ошибки больше не живут в двух копиях.
    """
    call = call or AG.call_role
    topic = " ".join([t["q"] for t in list(history)[-2:]] + [question]) if history else question

    def build_prompt(pack: str, _question: str, _history) -> str:
        text = PROMPT_ASK.format(pack=pack, question=_question)
        return text + (PROMPT_ASK_HINT if _history else "")

    def momus_check(answer_text: str, pack: str, asked: str,
                    answered_in: float | None = None) -> dict:
        # Срок проверки считается от того, во что обошёлся сам ответ: `answer_core` знает
        # это время и передаёт его сюда (раньше здесь стоял жёсткий ноль, и часовая
        # генерация проверялась по тому же полу, что и десятисекундная).
        return run_momus(cfg, pack, asked, answer_text, call,
                         answered_in=float(answered_in or 0.0))

    rr = cfg.get("rerank") or {}
    return answer_core.answer(
        topic, cfg=cfg, cwd=cwd, call=call, prompt_builder=build_prompt,
        mode=mode, max_cards=max_cards, history=turns_as_messages(history),
        role=role, momus=momus, verifier=(momus_check if momus else None),
        verify_timeout=MOMUS_ABS_CAP,
        runner=run_command, refusal=pack_refusal, context_thread="default",
        raptor=raptor, rerank=rr.get("enabled"), rerank_blend=rr.get("blend"),
        # Ответ и проверка — две работы с разными сроками. Общий дедлайн = срок ответа плюс
        # срок проверки (`MOMUS_ABS_CAP`), иначе проверка получала остаток от ответа и её
        # собственный пол/потолок не могли сработать: при `request_timeout` 600 дедлайн
        # кончался раньше, чем Момус успевал воспользоваться своими 1800 с.
        deadline=time.time() + float(cfg.get("request_timeout") or 600) + MOMUS_ABS_CAP,
    )


# Проверки ссылок и цитат живут в answer_core. Алиасы сохраняют старые точки входа
# тестов и внешних вызовов, но второй реализации больше нет.
base_names = answer_core.base_names
cited_bodies = answer_core.cited_bodies
check_quotes = answer_core.check_quotes
classify_links = answer_core.classify_links
QUOTE_RE = answer_core.QUOTE_RE
ELLIPSIS_RE = answer_core.ELLIPSIS_RE
CITED_SECTION = answer_core.CITED_SECTION


# Момус читает тот же пак плюс сам ответ — работа того же порядка, что и ответ, только
# промпт больше. Давать ему одну и ту же цифру из настройки, независимо от того, во что
# обошёлся ответ, значит гарантировать провал на медленной модели: на живом контуре ответ
# занял пять минут, проверке отпустили те же пять — и её объявили несостоявшейся.
MOMUS_SHARE = 1.5     # во столько раз щедрее, чем стоил сам ответ
# Не больше стольких сроков роли: три `request_timeout` при базе 600 — это и есть общий
# предел 1800 с, поэтому потолок задаёт `MOMUS_ABS_CAP`, а не этот множитель.
MOMUS_CAP = 3.0
# Пол 90 с обрывал почти каждый первый заход: по 843 попыткам qa за 15–18.11 (данные
# logscout) успешная проверка длится медианно 89 с, p90 — 179 с, p99 — 359 с. Из 389
# вызовов qa первый заход в 90 с провалили 335 (86 %). Пол 360 с — это 2 × p90 и правило
# запаса роли (`ROLE_FLOOR["qa"]`): медленная проверка не должна обрываться за то, что
# она медленная. Абсолютный потолок — 1800 с: дальше уже не ждём.
MOMUS_FLOOR = 360.0   # проверка текста — не генерация, но и не мгновенная
# Потолок — общий жёсткий предел, как у остальных генерационных ролей: проверка длинного
# ответа на медленной модели честно идёт десятки минут, и обрывать её за это нельзя.
MOMUS_ABS_CAP = 1800.0
# Запас на запуск проверки: очередь шлюза, холодный слот, первый байт. Без него срок,
# посчитанный от времени ответа, даёт «ровно столько же» — и проверка обрывается на
# ровном месте. Пять минут — это p90 очереди на слот плюс запас на разбор.
MOMUS_BUFFER = 300.0


def momus_timeout(cfg: dict, answered_in: float) -> float:
    """Сколько дать проверке, зная, во сколько обошёлся ответ. → секунды на запрос.

    Пол прежней формулы был `base` (весь `request_timeout`): даже быстрый ответ получал
    многочасовую проверку. Проверка готового текста стоит того же порядка, что и ответ,
    поэтому пол — 360 с (2 × p90 успешных проверок: 179 с по замерам 15–18.11), а потолок
    — 1800 с (`MOMUS_ABS_CAP`; при базе 600 это 3 × `request_timeout`). Ниже пола не
    опускаемся, выше потолка не ждём даже медленную модель: у слота тоже есть цена.
    """
    base = AG.call_budget(cfg, "qa")
    floor = min(base, MOMUS_FLOOR)
    if answered_in <= 0:
        return floor
    # Время самого ответа плюс буфер: проверка начинается не мгновенно (очередь шлюза,
    # холодный слот), и без него быстрый ответ получал срок «в обрез». Потолок — общий
    # предел запроса, ниже пола не опускаемся.
    need = answered_in * MOMUS_SHARE + MOMUS_BUFFER
    return round(min(MOMUS_ABS_CAP, base * MOMUS_CAP, max(floor, need)), 1)


def draft_answer_seconds(run, version: int) -> float:
    """Сколько шёл писатель этой версии по манифесту прогона.

    Момус получает срок от фактического ответа, а не от жёсткого нуля: иначе проверка
    часовой генерации считалась по тому же полу, что и десятисекундная. Манифест хранит
    `answer_seconds` каждой версии, поэтому значение переживает продолжение сессии.
    """
    try:
        drafts = run.manifest().get("drafts") or []
    except (AttributeError, TypeError, ValueError):
        return 0.0
    for row in drafts:
        if not isinstance(row, dict):
            continue
        try:
            if int(row.get("version") or 0) != int(version or 0):
                continue
            return max(0.0, float(row.get("answer_seconds")
                                  or row.get("seconds") or 0))
        except (TypeError, ValueError):
            continue
    return 0.0


# Проверка тезиса идёт с основного шлюза кольца, а не со слота, который тезис писал. Раньше
# Момус получал тот же `prefer`: тезис qwen3.8-27b с коротким рассуждением судила та же 27b —
# самопроверка (PRJ-A 22.09.2026: «без опоры» у неё 1 из 8 против 17 % у основного). Судья с
# коротким рассуждением пропускает утверждения без опоры (замер 22.09).
MOMUS_PREFER = 0


def run_momus(cfg: dict, pack: str, question: str, answer: str, call=None,
              prefer: int = 0, answered_in: float = 0.0, input_limit: int = 0,
              deadline: float | None = None, aspects: tuple | None = None) -> dict:
    """Момус: вторая модель разбирает ответ по утверждениям и ищет то, что без опоры.

    Механическая проверка ловит только ссылки. Утверждение без ссылки — «возврат
    занимает десять дней» — она пропустит, а именно такие фразы уходят в постановку и
    оттуда в разработку. Поэтому у ответа появляется тот же критик, что у остальных задач
    агента: роль `qa` (нет ролевой модели — общая), отдельный вызов, вердикт последней
    строкой.

    Момус не переписывает ответ и не голосует за него: он мнение, а не оракул. Его вывод
    печатается рядом с ответом, и решение остаётся человеку.
    """
    call = call or AG.call_role
    started = time.time()
    if cfg.get("momus_split"):
        # Проверка по направлениям: несколько коротких вызовов вместо одного большого.
        # Флаг выключен по умолчанию — старый Момус остаётся эталоном для сравнения.
        return run_momus_split(cfg, pack, question, answer, call, prefer, answered_in,
                               input_limit, deadline=deadline, aspects=aspects)
    rt = momus_timeout(cfg, answered_in)
    v = call(cfg, "qa", [{"role": "user", "content": PROMPT_MOMUS.format(
        pack=pack, question=question, answer=answer)}],
        deadline=time.time() + rt, prefer=prefer, request_timeout=rt,
        input_limit=input_limit)
    if not v["ok"]:
        return {"ok": False, "why": model_fail_note(v), "seconds": 0.0,
                "timed_out": bool(v.get("timed_out")), "given": rt,
                "call": {k: x for k, x in v.items() if k != "url"}}
    text = (v["text"] or "").strip()
    # Вердикт — ПОСЛЕДНЯЯ строка (так сказано в промпте): первое совпадение выигрывало у настоящего, если
    # «ВЕРДИКТ: ЧИСТО» стояло в цитате или пересказе. Число сверяется с названными нарушениями: «ЧИСТО» рядом
    # с перечнем «НЕТ ОПОРЫ …» — не чисто, берём большее из двух (AR2-14, KB3-03).
    m = FID.parse_verdict(text)
    listed = len(momus_claims(text))
    unsupported, mismatch = FID.reconcile(m["n"], listed) if m else (0, False)
    # Вердикта нет — считаем проверку не состоявшейся: молча выдавать «чисто» нельзя.
    # Сам ответ уходит вызывающему (`call`) — в журнал сбоев: «не дал вердикта» без
    # ответа не разобрать — оборван ли он лимитом, отказ ли это или другой формат.
    out = {"ok": bool(m), "clean": bool(m) and not unsupported, "unsupported": unsupported,
           "text": text, "model": v["model"], "backend": v["backend"],
           "seconds": round(time.time() - started, 1),
           "why": "" if m else (f"Момус не дал вердикта — проверка не состоялась "
                                f"(finish_reason={v.get('finish')}, ответ {len(text)} зн.)")}
    if mismatch:
        out["verdict_mismatch"] = {"said": m["n"], "listed": listed}
    if m:
        # Цитата «ОПОРА …», которой нет в контексте, — выдуманное подтверждение. Вердикт не меняем (пересказ
        # цитатой не бывает дословным), но число проверенных и не найденных цитат уходит в отчёт.
        out["quotes"] = FID.check_quotes(text, pack)
        if out["quotes"]["checked"] and len(out["quotes"]["missing"]) == out["quotes"]["checked"]:
            out["suspect"] = True       # ни одна из цитат опоры не найдена в контексте: «чисто» доверия не заслуживает
    if not m:
        out["call"] = {k: x for k, x in v.items() if k != "url"}
    return out


# --------------------------------------------------------------- Момус по частям
#
# Один большой вызов Момуса отвечает свободным текстом на десятки тысяч токенов: и срок,
# и формат, и судьба всей проверки зависят от одной беды. Здесь та же работа разложена на
# направления: каждое спрашивает ОДНО, отвечает строгим JSON и живёт своим сроком. Включается
# настройкой `momus_split`, по умолчанию выключено — пока разбитый Момус не сравнён со старым
# на живых карточках, эталон остаётся прежним.

MOMUS_SPLIT_WIDTH = 3      # сколько направлений идут разом: тот же шлюз, что отвечает человеку

MOMUS_ASPECTS = (
    {"id": "support", "label": "НЕТ ОПОРЫ", "limit": 12,
     "task": "Найди утверждения ответа, которых НЕТ в контексте — ни дословно, ни следствием.\n"
             "«Похоже на правду» и «так обычно бывает» — это тоже без опоры. Пересказ — опора,\n"
             "если факт тот же; новое число, срок, условие или роль — нет. Расшифровка\n"
             "сокращения, которого контекст не расшифровывает, — тоже нет."},
    {"id": "contradictions", "label": "ПРОТИВОРЕЧИЕ", "limit": 12,
     "task": "Найди утверждения ответа, которые ПРОТИВОРЕЧАТ контексту: он говорит иначе.\n"
             "В `why` одной строкой приведи, что именно говорит контекст."},
    {"id": "quotes", "label": "НЕТ ОПОРЫ", "limit": 12,
     "task": "Проверь приведённые в ответе цитаты и ссылки: есть ли они в контексте дословно.\n"
             "Цитата, которой в контексте нет, — выдуманное подтверждение. В `claim` — цитата\n"
             "или имя карточки из ответа, в `why` — чего именно не нашлось."},
    {"id": "coverage", "label": "ПРОПУЩЕНО", "limit": 8,
     "task": "Скажи, что вопрос требовал, а ответ пропустил. Это не ложь и не без опоры —\n"
             "неполнота. В `claim` — что именно пропущено, в `why` — почему вопрос этого требует.\n"
             "Если ответ покрывает вопрос, верни пустой список."},
)

MOMUS_ASPECT_PROMPT = """Ты Момус: проверяешь ответ на вопрос по базе знаний. Сейчас у тебя
ОДНО направление проверки, остальные проверяет другой вызов — не берись за них.

НАПРАВЛЕНИЕ: {task}

КОНТЕКСТ (всё, на что опираться можно; больше ничего не существует):

{pack}

ВОПРОС: {question}

ОТВЕТ НА ПРОВЕРКУ:

{answer}

Ответь ОДНИМ JSON-объектом, без текста вокруг:

{{"aspect": "{id}", "checked": <сколько утверждений посмотрел, число>,
  "findings": [{{"claim": "<утверждение или цитата, до 240 знаков>",
                 "why": "<причина, до 160 знаков>", "severity": "high"}}],
  "note": "<одна строка, если нужно>"}}

Правила: находок не больше {limit}; `severity` — `high`, если утверждение уйдёт в постановку
как факт, иначе `low`; сказать нечего — `findings` пустой, `checked` всё равно числом;
никакого текста вне JSON."""


def momus_aspect_prompt(spec: dict, pack: str, question: str, answer: str) -> str:
    """Промпт одного направления. Задание — три строки, остальное общее: модель не растекается."""
    return MOMUS_ASPECT_PROMPT.format(task=spec["task"], pack=pack, question=question,
                                      answer=answer, id=spec["id"], limit=int(spec["limit"]))


def _short(text, limit: int) -> str:
    """Одна строка без переводов и хвостов: находка — цитата утверждения, а не абзац."""
    s = re.sub(r"\s+", " ", str(text or "")).strip().strip("-—:;,.")
    return s[:limit].strip()


def parse_momus_aspect(text: str, spec: dict) -> dict:
    """Ответ направления → {ok, checked, findings, note} либо {ok: False, why}.

    Строго по схеме: объект один, `aspect` совпадает с заказанным, находки — словари с
    непустым `claim`. Всё, что не по схеме, — не «чисто», а «направление не состоялось»:
    иначе модель, ответив прозой, молча выдавала бы пустую проверку за отсутствие находок.
    """
    raw = str(text or "")
    start, end = raw.find("{"), raw.rfind("}")
    if start < 0 or end <= start:
        return {"ok": False, "why": "ответ направления не JSON", "raw": raw[:400]}
    try:
        data = json.loads(raw[start:end + 1])
    except (ValueError, TypeError) as exc:
        return {"ok": False, "why": f"JSON не разобран: {exc}", "raw": raw[:400]}
    if not isinstance(data, dict):
        return {"ok": False, "why": "ответ направления не объект", "raw": raw[:400]}
    if str(data.get("aspect") or "") != spec["id"]:
        return {"ok": False, "why": f"направление в ответе чужое: {data.get('aspect')!r}",
                "raw": raw[:400]}
    if not isinstance(data.get("findings"), list):
        # Пустой список — законный ответ «здесь чисто»; отсутствие списка — ответ не по схеме.
        return {"ok": False, "why": "findings не список", "raw": raw[:400]}
    findings = []
    for pos, item in enumerate(data["findings"][:int(spec["limit"])], 1):
        # Схема проверяется ПОЭЛЕМЕНТНО: молча выбросить мусор — значит выдать пустой
        # список находок за «чисто». Ответ не по схеме — направление не состоялось.
        if not isinstance(item, dict):
            return {"ok": False, "why": f"находка №{pos} не объект: {type(item).__name__}",
                    "raw": raw[:400]}
        claim, why = item.get("claim"), item.get("why")
        if not isinstance(claim, str) or not claim.strip():
            return {"ok": False, "why": f"находка №{pos} без строкового claim", "raw": raw[:400]}
        if why is not None and not isinstance(why, str):
            return {"ok": False, "why": f"находка №{pos}: why не строка", "raw": raw[:400]}
        # Проверка ДО нормализации пропускала claim из одной пунктуации: `_short` срезал
        # кавычки и тире, `_claim_key` получался пустым, находка молча выпадала из итога —
        # и направление, назвавшее мусор, выдавало себя за «здесь чисто».
        claim = _short(claim, 240)
        if not any(ch.isalnum() for ch in claim):
            return {"ok": False, "why": f"находка №{pos}: claim без слов (пунктуация)",
                    "raw": raw[:400]}
        severity = str(item.get("severity") or "low").strip().lower()
        findings.append({"claim": claim, "why": _short(why, 160),
                         "severity": severity if severity in ("high", "low") else "low"})
    try:
        checked = int(data.get("checked") or 0)
    except (TypeError, ValueError):
        return {"ok": False, "why": f"checked не число: {data.get('checked')!r}", "raw": raw[:400]}
    if checked <= 0:
        # «Посмотрел 0 утверждений» — это не проверка: пустой список находок при нуле
        # просмотренного выдавал бы себя за «чисто».
        return {"ok": False, "why": "ни одного утверждения не проверено (checked=0)", "raw": raw[:400]}
    return {"ok": True, "checked": checked, "findings": findings,
            "note": _short(data.get("note"), 200)}


def run_momus_aspect(cfg: dict, spec: dict, pack: str, question: str, answer: str,
                     call=None, prefer: int = 0, answered_in: float = 0.0,
                     input_limit: int = 0, deadline: float | None = None) -> dict:
    """Одно направление: свой срок, свой вызов, свой разбор.

    `deadline` — АБСОЛЮТНЫЙ момент, когда обязан закончиться весь этап проверки.
    Остаток считается здесь, в момент фактического старта направления, а не при
    постановке в очередь: задача, простоявшая в очереди, иначе получала полный срок
    заново и держала слот шлюза уже после возврата этапа.
    """
    call = call or AG.call_role
    started = time.time()
    rt = momus_timeout(cfg, answered_in)
    if deadline is not None:
        left = float(deadline) - started
        if left <= 0.7:
            # Стартовать уже нечем: пока направление ждало очередь, срок этапа вышел.
            # Минимальный осмысленный вызов не влезает в остаток — лучше честно сказать
            # «не проверено», чем начать и вернуться уже после этапа.
            return {"id": spec["id"], "ok": False, "timed_out": True,
                    "given": round(max(0.0, left), 1),
                    "why": "не уложилось в общий срок проверки (не стартовало)",
                    "seconds": 0.0}
        # Небольшой зазор, чтобы вызов успел вернуться ДО общего дедлайна: слот шлюза
        # держится до последнего байта ответа, а этап уже обязан быть готов.
        rt = round(max(0.5, min(rt, left - 0.2)), 1)
    prompt = momus_aspect_prompt(spec, pack, question, answer)
    v = call(cfg, "qa", [{"role": "user", "content": prompt}],
             deadline=time.time() + rt, prefer=prefer, request_timeout=rt,
             input_limit=input_limit)
    if not v.get("ok"):
        return {"id": spec["id"], "ok": False, "why": model_fail_note(v),
                "timed_out": bool(v.get("timed_out")), "given": rt,
                "seconds": round(time.time() - started, 1), "call": v}
    parsed = parse_momus_aspect(v.get("text") or "", spec)
    out = dict(parsed, id=spec["id"], given=rt, model=v.get("model"),
               backend=v.get("backend"), seconds=round(time.time() - started, 1))
    if not parsed.get("ok"):
        out["call"] = v        # ответ уходит в журнал сбоев: «не JSON» без текста не разобрать
    return out


def _claim_key(text: str) -> str:
    """Ключ дедупа: без регистра, пунктуации и лишних пробелов — одно утверждение из двух
    направлений должно считаться один раз."""
    return re.sub(r"[^0-9a-zа-яё]+", "", str(text or "").lower())


def _momus_line(label: str, claim: str, why: str) -> str:
    """Строка разбора в прежнем виде: `МЕТКА: утверждение — причина`."""
    return f"{label}: {claim}" + (f" — {why}" if why else "")


def momus_truth(ok: bool, unsupported: int, degraded=(), gaps=()) -> dict:
    """Правда о проверке в одном месте: ok / complete / partial / clean.

    Одна формула на весь движок: агрегатор направлений, проверка по кускам источника и
    отчёт. Иначе куски пересчитывали `clean` по числу находок и возвращали «чисто» при
    живом `degraded` — человек читал «всё хорошо» там, где половина не проверена.
    """
    degraded, gaps = list(degraded or []), list(gaps or [])
    unsupported = max(0, int(unsupported or 0))
    complete = bool(ok) and not degraded
    partial = bool(ok) and (bool(degraded) or bool(gaps))
    return {"ok": bool(ok), "complete": complete, "partial": partial,
            "clean": bool(ok) and unsupported == 0 and not partial,
            "degraded": degraded, "gaps": gaps, "unsupported": unsupported}


def momus_verdict(truth: dict, unsupported: int) -> str:
    """Строка вердикта по правде проверки. Пустая — когда проверка не состоялась вовсе."""
    if not truth.get("ok"):
        return ""
    if truth.get("clean"):
        return "ВЕРДИКТ: ЧИСТО"
    if unsupported:
        return ("ВЕРДИКТ: БЕЗ ОПОРЫ " + str(unsupported)
                + (" (проверка частичная)" if truth.get("partial") else ""))
    return "ВЕРДИКТ: ЧАСТИЧНО — находок нет"


LABEL_RANK = {"НЕТ ОПОРЫ": 0, "ПРОПУЩЕНО": 0, "ПРОТИВОРЕЧИЕ": 1}


def _stronger_label(current: str, new: str) -> str:
    """Метка не понижается: противоречие сильнее «нет опоры», порядок направлений не судья."""
    return new if LABEL_RANK.get(new, 0) > LABEL_RANK.get(current, 0) else current


def merge_momus_aspects(results: list, answer: str) -> dict:
    """Детерминированно свести направления в прежний контракт `run_momus`.

    Порядок находок — порядок направлений в `MOMUS_ASPECTS`, внутри направления — порядок
    модели. Одинаковое утверждение из разных направлений попадает в итог один раз (первое
    по этому порядку), но причины складываются: если одно направление назвало утверждение
    без опоры, а другое — противоречием, метка становится сильнее, а оба объяснения
    остаются. Пропуски (`coverage`) живут в своём пространстве: это неполнота, а не ложь,
    и в «без опоры» они не идут.

    Правда о результате (truth table):

    | что вышло | ok | complete | partial | clean |
    |---|---|---|---|---|
    | все направления ответили, находок нет | да | да | нет | да |
    | все ответили, находки есть | да | да | нет | нет |
    | часть ответила или есть пропуски | да | нет/да | да | нет |
    | ни одно не ответило | нет | нет | нет | нет |

    `clean` потому и требует `complete` без пропусков: «чисто» — это утверждение о полной
    проверке, а не о той, где половина направлений не состоялась.
    """
    by_id = {r.get("id"): r for r in results if isinstance(r, dict)}
    # Направления, которые в этом прогоне не запускали (проверка по кускам), не считаются
    # сбойными: иначе частичный результат появлялся бы на ровном месте.
    ran = set(by_id) or {s["id"] for s in MOMUS_ASPECTS}
    findings: list = []
    gaps: list = []
    pos: dict = {"findings": {}, "gaps": {}}      # ключ → индекс в СВОЁМ списке
    whys: dict = {"findings": {}, "gaps": {}}     # ключ → все названные причины
    labels: dict = {"findings": {}, "gaps": {}}   # ключ → метка (сильная не понижается)
    ok_ids, bad_ids = [], []
    checked = 0
    for spec in MOMUS_ASPECTS:
        if spec["id"] not in ran:
            continue
        r = by_id.get(spec["id"]) or {"id": spec["id"], "ok": False, "why": "направление не запущено"}
        if not r.get("ok"):
            bad_ids.append(spec["id"])
            continue
        bucket = "gaps" if spec["id"] == "coverage" else "findings"
        target = gaps if bucket == "gaps" else findings
        # Сначала то, что уйдёт в постановку как факт (`high`), потом остальное. Сортировка
        # устойчивая, поэтому порядок модели внутри группы сохраняется.
        rows = sorted(r.get("findings") or [], key=lambda f: 0 if f.get("severity") == "high" else 1)
        keyed = [(item.get("claim"), item) for item in rows]
        # Пустой ключ — не «нечего дедуплицировать», а находка без утверждения: если
        # пропустить её молча, направление назовёт мусор и проверка станет «чистой».
        broken = next((c for c, _ in keyed if not _claim_key(c)), None)
        if broken is not None:
            bad_ids.append(spec["id"])
            continue
        ok_ids.append(spec["id"])
        # Каждое направление смотрит ОДИН И ТОТ ЖЕ ответ, поэтому сумма `checked` по
        # направлениям — это одно и то же утверждение, посчитанное трижды. Наружу отдаём
        # максимум: он честно отвечает «сколько утверждений ответа просмотрено».
        checked = max(checked, int(r.get("checked") or 0))
        for _claim, item in keyed:
            key = _claim_key(item.get("claim"))
            why = str(item.get("why") or "")
            if key in pos[bucket]:
                idx = pos[bucket][key]
                if why and why not in whys[bucket][key]:
                    whys[bucket][key].append(why)
                # Метка не понижается: если утверждение уже названо противоречием, цитата
                # или «нет опоры» его не ослабляют — противоречие весит больше.
                label = _stronger_label(labels[bucket][key], spec["label"])
                labels[bucket][key] = label
                target[idx] = _momus_line(label, item["claim"], " / ".join(whys[bucket][key]))
                continue
            pos[bucket][key] = len(target)
            whys[bucket][key] = [why] if why else []
            labels[bucket][key] = spec["label"]
            target.append(_momus_line(spec["label"], item["claim"], why))
    unsupported = len(findings)
    # Упавшие направления называются и тогда, когда не ответило НИ ОДНО: иначе `degraded`
    # пуст, и отчёт не может сказать, что именно не проверено.
    truth = momus_truth(bool(ok_ids), unsupported, list(bad_ids), gaps)
    body = list(findings)
    if gaps:
        body += [""] + list(gaps)
    if truth["degraded"]:
        body.append("часть проверки не состоялась: " + ", ".join(truth["degraded"]))
    verdict = momus_verdict(truth, unsupported)
    if verdict:
        body.append(verdict)
    out = {"ok": truth["ok"], "clean": truth["clean"], "unsupported": unsupported,
           "gaps": truth["gaps"], "degraded": truth["degraded"],
           "complete": truth["complete"], "partial": truth["partial"],
           "text": "\n".join(body), "split": True, "checked": checked,
           "aspects": {}}
    for spec in MOMUS_ASPECTS:
        if spec["id"] not in ran:
            continue
        r = by_id.get(spec["id"]) or {}
        out["aspects"][spec["id"]] = {"ok": bool(r.get("ok")),
                                      "checked": int(r.get("checked") or 0),
                                      "findings": len(r.get("findings") or []),
                                      "seconds": float(r.get("seconds") or 0.0),
                                      # Причина сбоя должна быть видна и в строке направления:
                                      # «не уложилось в срок» и «не ответило» — разные беды.
                                      "timed_out": bool(r.get("timed_out")),
                                      "given": r.get("given"),
                                      "note": str(r.get("note") or ""),
                                      "why": str(r.get("why") or "")}
    total = round(sum(float(r.get("seconds") or 0) for r in results if isinstance(r, dict)), 1)
    out["seconds"] = total
    timed = [r for r in results if isinstance(r, dict) and r.get("timed_out")]
    if timed:
        out["timed_out"] = True
        # `given` — предел, который ДЕЙСТВИТЕЛЬНО стоял: у не стартовавшего направления
        # его нет, поэтому берём максимум по успевшим, а не последний ноль.
        givens = [float(r.get("given") or 0) for r in timed if r.get("given")]
        out["given"] = max(givens) if givens else 0.0
    if not ok_ids:
        out["why"] = "ни одно направление проверки не ответило: " + ", ".join(bad_ids)
        bad = next((by_id.get(i, {}) for i in bad_ids if by_id.get(i, {}).get("call")), {})
        if bad.get("call"):
            out["call"] = bad["call"]
    elif truth["degraded"]:
        out["why"] = "часть направлений не состоялась: " + ", ".join(truth["degraded"])
        bad = next((by_id.get(i, {}) for i in truth["degraded"]
                    if by_id.get(i, {}).get("call")), {})
        if bad.get("call"):
            out["call"] = bad["call"]
    else:
        out["why"] = ""
    return out


def run_momus_split(cfg: dict, pack: str, question: str, answer: str, call=None,
                    prefer: int = 0, answered_in: float = 0.0,
                    input_limit: int = 0, deadline: float | None = None,
                    aspects: tuple | None = None) -> dict:
    """Момус по направлениям: несколько коротких проверок разом, каждая своим сроком.

    Разбиение нужно ради трёх вещей: короткий выход модели (срок перестаёт быть узким
    местом), независимость направлений (одно упало — остальные живы) и строгая схема
    ответа вместо простыни свободного текста.

    Потребители результата те же, что у старого Момуса, и получают те же ключи:
    `answer_core.verify` (ok/degraded), карточный конвейер (`momus_section`, `unsupported`,
    `text`, `quotes`, `suspect`), отчёт «Спросить» (`momus_summary`), `run_momus_chunks`
    (text/unsupported/clean). Новые ключи (`split`, `complete`, `partial`, `aspects`,
    `gaps`, `degraded`) только добавляются.

    **Контракт отмены — кооперативный.** `ThreadPoolExecutor` не умеет останавливать
    запущенный поток: `cancel_futures` снимает только очередь. Этап возвращается по
    общему сроку в любом случае, а уже начатый вызов обязан сам уложиться в свой
    `request_timeout`/`deadline`. Поэтому `call_role`, которому передан абсолютный
    дедлайн, ОБЯЗАН его уважать (таймаут HTTP-запроса, а не «подождём ещё»): иначе
    поток переживёт этап и будет держать слот шлюза. Вызов, игнорирующий срок, отменён
    не будет — такой вызов попадает в результат как таймаут (`timed_out`, `given`) и
    называется в отчёте причиной «не успел», а не «недоступен».
    """
    from concurrent.futures import ThreadPoolExecutor, as_completed
    from concurrent.futures import TimeoutError as FuturesTimeout
    call = call or AG.call_role
    started = time.time()
    # Проверка по кускам гоняет направления на синтетическом тексте («Утверждения для
    # проверки: …»): `coverage` и `quotes` там не имеют смысла и дают ложные пропуски.
    specs = [s for s in MOMUS_ASPECTS if not aspects or s["id"] in aspects]
    if not specs:
        specs = list(MOMUS_ASPECTS)
    width = max(1, min(MOMUS_SPLIT_WIDTH, len(specs)))
    # Общий срок: направления не могут тянуть этап дольше `MOMUS_ABS_CAP` вместе.
    # Без него четыре направления по 1800 с при ширине 3 давали до 3600 с, а внешний
    # таймаут бросал поток, продолжавший держать слот шлюза.
    total_deadline = min(float(deadline or float("inf")), started + MOMUS_ABS_CAP)
    pool = ThreadPoolExecutor(max_workers=width)
    jobs = {}
    results: list = []
    try:
        for spec in specs:
            # Передаётся абсолютный дедлайн: остаток считается внутри, при старте
            # направления, иначе очередь «обнуляла» общий срок.
            jobs[pool.submit(run_momus_aspect, cfg, spec, pack, question, answer, call,
                             prefer, answered_in, input_limit, total_deadline)] = spec["id"]
        try:
            for job in as_completed(jobs, timeout=max(0.1, total_deadline - time.time())):
                spec_id = jobs[job]
                try:
                    results.append(job.result())
                except Exception as exc:  # noqa: BLE001 — сбой направления не рушит проверку
                    results.append({"id": spec_id, "ok": False,
                                    "why": f"{type(exc).__name__}: {exc}", "seconds": 0.0})
        except FuturesTimeout:
            pass
    finally:
        # Не ждём «хвост» бесконечно: его срок уже ограничен остатком общего, а держать
        # этап дольше общего предела нельзя. Но и возвращаться, пока вызов висит на
        # шлюзе, нельзя — слот остаётся занятым. Поэтому короткий грейс: ждём уже
        # запущенные вызовы, но не дольше 2 % срока и секунды.
        pool.shutdown(wait=False, cancel_futures=True)
        grace_end = time.time() + min(1.0, 0.2 + 0.02 * max(0.0, total_deadline - started))
        pending = [job for job in jobs if not job.done()]
        while pending and time.time() < grace_end:
            time.sleep(0.01)
            pending = [job for job in pending if not job.done()]
    done = {r.get("id") for r in results}
    for spec in specs:
        if spec["id"] not in done:
            # Направление стартовало, но не вернулось даже за грейс. Это ТАЙМАУТ, а не
            # «модель недоступна»: без `timed_out` answer_core пишет `momus_failed`, и
            # человек ищет поломку шлюза там, где надо поднять срок. `given` — сколько
            # времени этап отпускал на себя всего; ноль тут не годится, отчёт принял бы
            # его за «нет данных» и назвал `request_timeout` из настройки.
            results.append({"id": spec["id"], "ok": False, "timed_out": True,
                            "given": round(max(0.0, total_deadline - started), 1),
                            "why": "направление не уложилось в общий срок проверки",
                            "seconds": round(time.time() - started, 1)})
    out = merge_momus_aspects(results, answer)
    if out.get("timed_out"):
        # В отчёт идёт срок, который стоял на ВЕСЬ этап, а не остаток, доставшийся одному
        # направлению: человек читает «модель не уложилась в N с» и поднимает срок запроса,
        # поэтому N должно быть тем числом, которое он может поднять.
        out["given"] = round(max(float(out.get("given") or 0.0),
                                 max(0.0, total_deadline - started)), 1)
    out["seconds"] = round(time.time() - started, 1)
    out["parallel"] = width
    # Модель и шлюз — как у старого Момуса: первый ответивший, в фиксированном порядке.
    first_answer = next((r for r in results if r.get("ok")), {})
    out["model"] = first_answer.get("model") or ""
    out["backend"] = first_answer.get("backend") or 0
    if out.get("ok"):
        # Цитаты — из направления `quotes`: старый Момус перечислял цитаты опоры в своём
        # разборе (`ОПОРА «…»`), а у направлений такой строки нет; зато направление само
        # называет цитаты, которых в источнике не нашлось. Ключ и его смысл сохранены:
        # `checked` — сколько утверждений посмотрели, `missing` — каких цитат нет.
        q_rows = [f for r in results if r.get("id") == "quotes" and r.get("ok")
                  for f in (r.get("findings") or []) if f.get("claim")]
        q_checked = int((out["aspects"].get("quotes") or {}).get("checked") or 0)
        out["quotes"] = {"checked": q_checked, "missing": [str(f["claim"])[:160] for f in q_rows]}
        if q_checked and len(q_rows) >= q_checked:
            out["suspect"] = True       # все просмотренные цитаты не нашлись в источнике
        m = FID.parse_verdict(out["text"])
        if m:
            listed = len(momus_claims(out["text"]))
            unsupported, mismatch = FID.reconcile(m["n"], listed)
            out["unsupported"] = unsupported
            if mismatch:
                out["verdict_mismatch"] = {"said": m["n"], "listed": listed}
    return out


def run_momus_chunks(cfg: dict, packs: list, question: str, answer: str, call=None,
                     prefer: int = 0, answered_in: float = 0.0) -> dict:
    """Момус по источнику, нарезанному на куски: без опоры — то, чего нет НИ В ОДНОМ куске.

    Первый кусок проверяет весь ответ. Что он счёл неподтверждённым, переходит к следующему куску — уже только эти
    утверждения, — и так до конца: найденное в любом куске опорой считается. Противоречие («ПРОТИВОРЕЧИЕ …») куском
    без противоречия не снимается: оно остаётся. Нет названных утверждений (Момус дал одно число) — сузить нечем,
    остаётся результат первого куска. Сбой на одном из следующих кусков — проверка не состоялась (`ok=False`), а не
    утверждения первого куска, выданные за итог.

    **Контракт направлений.** Первый кусок — настоящий ответ на вопрос, поэтому он
    проверяется всеми четырьмя направлениями (`quotes` и `coverage` включены). Следующие
    куски проверяют синтетический список «Утверждения для проверки: …», где цитат и
    покрытия нет по построению, поэтому они спрашивают только `support` и
    `contradictions`. Итоговая правда считается по ОБЪЕДИНЁННЫМ `degraded`/`gaps` всех
    кусков: частичный второй кусок так же ломает «чисто», как и первый.
    """
    # На синтетическом тексте («Утверждения для проверки: …») `coverage` и `quotes`
    # смысла не имеют: покрытие честно нашло бы «не покрыто» на каждой строке списка.
    facets = ("support", "contradictions")
    first = run_momus(cfg, packs[0], question, answer, call, prefer,
                      answered_in=answered_in)
    degraded = list(first.get("degraded") or [])
    gaps = list(first.get("gaps") or [])

    aspects = dict(first.get("aspects") or {})

    def absorb(part: dict) -> None:
        degraded.extend(x for x in (part.get("degraded") or []) if x not in degraded)
        gaps.extend(g for g in (part.get("gaps") or []) if g not in gaps)
        # `aspects` собирается по ВСЕМ кускам: направление, потерянное на втором куске,
        # иначе выглядело бы состоявшимся, а `checked`/`seconds` были бы только по первому.
        for aid, row in (part.get("aspects") or {}).items():
            seen = aspects.get(aid)
            if not seen:
                aspects[aid] = dict(row)
                continue
            merged = dict(seen)
            merged["ok"] = bool(seen.get("ok")) and bool(row.get("ok"))
            merged["checked"] = max(int(seen.get("checked") or 0), int(row.get("checked") or 0))
            merged["findings"] = int(seen.get("findings") or 0) + int(row.get("findings") or 0)
            merged["seconds"] = round(float(seen.get("seconds") or 0.0)
                                      + float(row.get("seconds") or 0.0), 1)
            merged["why"] = seen.get("why") or row.get("why") or ""
            merged["note"] = seen.get("note") or row.get("note") or ""
            merged["chunks"] = int(seen.get("chunks") or 1) + 1
            aspects[aid] = merged

    if len(packs) < 2 or not first.get("ok") or first.get("clean"):
        return first
    named = momus_claims(first.get("text"))
    if not named:
        return first
    unnamed = max(0, int(first.get("unsupported") or 0) - len(named))      # насчитал больше, чем назвал: безымянные остаются
    fixed = [c for c in named if c.startswith("ПРОТИВОРЕЧИЕ")]
    left = [c for c in named if not c.startswith("ПРОТИВОРЕЧИЕ")]
    for pack in packs[1:]:
        if not left:
            break
        again = run_momus(cfg, pack, question + " (часть источника)",
                          "Утверждения для проверки:\n" + "\n".join("- " + c.split(": ", 1)[-1] for c in left),
                          call, prefer, answered_in=answered_in, aspects=facets)
        if not again.get("ok"):
            absorb(again)
            return {"ok": False, "why": "часть источника не проверена: " + (again.get("why") or "нет вердикта"),
                    "seconds": first.get("seconds", 0.0), "timed_out": bool(again.get("timed_out")),
                    "given": again.get("given"), "call": again.get("call"),
                    "degraded": degraded, "gaps": gaps}
        absorb(again)
        if again.get("clean"):
            left = []
            break
        # не назвал утверждения (дал только число) — остаются первые из прежнего списка, сколько он насчитал
        left = momus_claims(again.get("text")) or left[:max(1, int(again.get("unsupported") or 1))]
    rest = fixed + left
    total = len(rest) + unnamed
    # Правда берётся из ОБЩЕЙ формулы, а не из «нет находок — значит чисто», и по
    # ОБЪЕДИНЁННЫМ признакам неполноты: частичный кусок (направление не ответило или
    # нашлись пропуски) обесценивает и «чисто», и «полную проверку» — даже если он был
    # последним, а не первым.
    truth = momus_truth(bool(first.get("ok")), total, degraded, gaps)
    body = list(rest)
    if truth["degraded"]:
        body.append("часть проверки не состоялась: " + ", ".join(truth["degraded"]))
    verdict = momus_verdict(truth, total)
    if verdict:
        body.append(verdict)
    out = {k: v for k, v in first.items() if k not in ("quotes", "suspect", "verdict_mismatch")}
    out.update(truth, text="\n".join(body), aspects=aspects)
    return out


UNSUPPORTED_JSON = os.path.join("AuroraKnowledgeDB", "meta", "unsupported.json")
UNSUPPORTED_MD = os.path.join("AuroraKnowledgeDB", "meta", "unsupported.md")


def momus_claims(text: str) -> list:
    """Что Момус не нашёл в источнике: строки «НЕТ ОПОРЫ …» и «ПРОТИВОРЕЧИЕ …» его разбора.

    До 1.143.1 в карточку уходило только число (`unsupported: 2`), а сами утверждения
    терялись вместе с ответом Момуса: человек видел пометку, но не видел, что проверять, —
    на PRJ-A так копились 223 утверждения в 176 карточках, и ни одно не было разобрано.
    """
    out = []
    for line in (text or "").splitlines():
        s = re.sub(r"^[\s>*•\-\d.)]+", "", line).replace("**", "").strip()
        m = re.match(r"(НЕТ ОПОРЫ|ПРОТИВОРЕЧИЕ)\b[\s:—\-]*(.+)", s, re.I)
        if m and m.group(2).strip():
            out.append(f"{m.group(1).upper()}: {m.group(2).strip()}"[:500])
    return out


MOMUS_ASPECT_TITLE = {"support": "опора", "contradictions": "противоречия",
                      "quotes": "цитаты", "coverage": "покрытие"}


def momus_why(mo: dict) -> str:
    """Какие направления не состоялись — коротким перечислением для отчёта.

    `momus_summary` держит вердикт одной строкой (её сверяют глазами и тесты), а причину
    человеку надо назвать отдельно: «часть направлений не состоялась» само по себе не
    говорит, что перепроверять.
    """
    names = [MOMUS_ASPECT_TITLE.get(x, x) for x in (mo.get("degraded") or []) if x]
    if names:
        return "не состоялись: " + ", ".join(names)
    if mo.get("gaps"):
        return f"не покрыто утверждений: {len(mo['gaps'])}"
    return ""


def momus_summary(mo: dict) -> str:
    """Как назвать проверку человеку: «чисто» / «без опоры N» / «проверка частичная …».

    Ключ `clean` один не годится: при частичной проверке он `False` и без находок, и
    прежняя строка «без опоры 0» читалась как «Момус сказал, что всё хорошо», хотя
    половина направлений не состоялась. Здесь это названо прямо.
    """
    if not mo.get("ok"):
        return "не состоялась: " + (str(mo.get("why") or "нет вердикта").strip() or "нет вердикта")
    n = int(mo.get("unsupported") or 0)
    # Неполнота проверяется РАНЬШЕ «чисто»: даже если поля противоречат друг другу
    # (старый результат, склейка кусков), слово «чисто» не должно перебивать degraded.
    if mo.get("partial") or mo.get("degraded") or mo.get("gaps"):
        return "проверка частичная, " + (f"без опоры {n}" if n else "находок нет")
    if mo.get("clean"):
        return "чисто"
    return f"без опоры {n}"


def momus_section(mo: dict) -> list:
    """Тело раздела «Под вопросом» из ответа Момуса: строки документа.

    Раздел читал ключ `report`, которого `run_momus` не возвращает, — человек видел
    заголовок и пустую строку, а САМИ утверждения без опоры оставались в служебной
    сессии, куда аналитик не ходит (глобальное ревью 08.10.2026, KB3-01). Теперь: список
    «НЕТ ОПОРЫ / ПРОТИВОРЕЧИЕ» и дословный разбор свёрнутым блоком — по нему видно, на что
    Момус смотрел. Если модель отошла от формата и строк не нашлось, остаётся разбор.
    """
    text = (mo.get("text") or "").strip()
    out = []
    claims = momus_claims(text)
    if claims:
        # Правило 3 промпта Момуса велит называть отсутствующую карточку — `[[Выдуманная]]`
        # живой ссылкой повисла бы в графе Obsidian; в списке скобки гасим, в блоке кода — нет.
        out += [f"- {c.replace('[[', '[ [')}" for c in claims] + [""]
    elif mo.get("unsupported"):
        out += [f"Момус насчитал утверждений без опоры: {mo['unsupported']}, "
                "но не перечислил их в ожидаемом виде — смотри разбор ниже.", ""]
    if mo.get("gaps"):
        out += [f"- ПРОПУЩЕНО: {g.split(': ', 1)[-1]}" for g in mo["gaps"]] + [""]
    if mo.get("degraded"):
        out += [f"Проверка частичная: не состоялись направления {', '.join(mo['degraded'])}. "
                "Отсутствие находок у них ничего не подтверждает.", ""]
    if text:
        # Внутри ограды не должно быть своей ограды: она закрыла бы блок раньше времени.
        out += ["<details>", "<summary>Разбор Момуса</summary>", "", "~~~text",
                text.replace("~~~", "~ ~ ~"), "~~~", "", "</details>", ""]
    return out


def record_unsupported(root: str, path: str, claims: list | None, count: int = 0) -> None:
    """Реестр утверждений без опоры: карточка → что Момус не нашёл в её источнике.

    Два файла в `meta/`: JSON — для движка, Markdown — для человека. Пусто — карточка
    из реестра уходит; ушедшие из базы карточки уходят тоже.
    """
    jp = os.path.join(root, UNSUPPORTED_JSON)
    try:
        with open(jp, encoding="utf-8") as f:
            data = json.load(f)
    except (OSError, ValueError):
        data = {}
    rel = os.path.relpath(os.path.abspath(path), os.path.abspath(root)).replace("\\", "/")
    if claims or count:
        data[rel] = {"date": TODAY_STR, "count": int(count or len(claims or [])),
                     "claims": list(claims or [])}
    else:
        data.pop(rel, None)
    data = {k: v for k, v in sorted(data.items()) if os.path.isfile(os.path.join(root, k))}
    os.makedirs(os.path.dirname(jp), exist_ok=True)
    with open(jp, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=1)
    n = sum(v.get("count") or len(v.get("claims") or []) for v in data.values())
    L = ["# Утверждения тезисов без опоры в источнике", "",
         "Момус — вторая модель — сверил тезис карточки с перенесённым текстом её источника и "
         "не нашёл опоры этим утверждениям. Решает человек. Утверждение неверно или "
         "источник о нём молчит — напишите, как правильно, исправлением "
         "(`Raw/corrections/`, слово человека — высшая правда): тезис перепишется с ним. "
         "Утверждение верно и опора в источнике есть — перепроверьте карточку: "
         "`agent:distill --recheck --apply`.", "",
         f"Карточек: {len(data)} · утверждений: {n} · обновлено {TODAY_STR}", ""]
    for rel_path, row in data.items():
        stem = os.path.splitext(os.path.basename(rel_path))[0]
        L.append(f"## [[{stem}]] · {row.get('date', '')}")
        L.append("")
        claims_here = row.get("claims") or []
        L += [f"- {c}" for c in claims_here] or [
            f"- без опоры: {row.get('count', 0)} — что именно, Момус не записал; "
            "перепроверьте: `agent:distill --recheck --apply`"]
        L.append("")
    with open(os.path.join(root, UNSUPPORTED_MD), "w", encoding="utf-8") as f:
        f.write("\n".join(L).rstrip() + "\n")


def set_unsupported(text: str, count: int) -> str:
    """Поле `unsupported:` в шапке: число или ничего, если опора нашлась всему."""
    end = text.find("\n---", 3) if text.startswith("---") else -1
    if end == -1:
        return text
    lines = [l for l in text[:end].split("\n") if not l.startswith("unsupported:")]
    if count:
        lines.append(f"unsupported: {count}")
    return "\n".join(lines) + text[end:]


def report_ask(res: dict, question: str, cfg: dict) -> str:
    L = [f"# Ответ базы — {utc_label()}", "", f"**Вопрос:** {question}", ""]
    if not res["ok"]:
        L += [f"✗ Ответа нет: {res.get('why', 'причина неизвестна')}", "",
              "Если пак пуст — база про это не знает: заведите вопрос (`kb:question`) "
              "или карточку."]
        return "\n".join(L)
    L += [res["answer"], "", "---", "",
          f"_Карточек в контексте: {res.get('total') or len(res['cards'])} · "
          f"модель: {res['model']} "
          f"(бэкенд №{res['backend']}) · всего {res['seconds']} с_"]
    rp = res.get("raptor") or {}
    if rp.get("used"):
        L += ["", f"_Поиск: добавлен обзор «{rp.get('title')}» "
              f"({len(rp.get('cards') or [])} карточек)._"]
    ph = res.get("phases")
    if ph:
        L += ["", "_Время: пак " + AG.human_secs(ph["pack"]) + " · ответ " + AG.human_secs(ph["answer"])
              + (" · проверка " + AG.human_secs(ph["momus"]) if ph.get("momus") else "")
              + (f" · вход {ph['prompt_tokens']} ток." if ph.get("prompt_tokens") else "")
              + (f", модель написала {ph['answer_tokens']} ток." if ph.get("answer_tokens") else "") + "_"]
    if res.get("weak_basis"):
        # Пометку видно человеку, а не только если её повторит модель в тексте ответа.
        L += ["", "⚠️ **Слабая опора:** база нашла не всё, что спрошено, — ответ неполон, "
              "ненайденное названо в тексте выше (`kb:question`, если нужно закрыть пробел)."]
    cites = res.get("cites")
    if cites and (cites["checked"] or cites["cards"]):
        bad = len(cites["missing"])
        L += ["", ("⚠️ " if bad else "✅ " if cites["checked"] else "") + f"Цитаты: проверено {cites['checked']}, не найдено {bad}"
              + ("" if cites["checked"] else " — в ответе нет дословных цитат из карточек документов")]
        if bad:
            L += ["", "Этих фрагментов нет дословно в названных карточках — не переносите их в документ, сверьте с текстом:",
                  *[f"  - «{c['quote']}» → [[{c['card']}]]" for c in cites["missing"]]]
    mo = res.get("momus") or {}
    if mo:
        if not mo.get("ok"):
            # «Не проверил» и «недоступен» — разные вещи, и на живом контуре их путали:
            # проверку вела та же модель, которая минуту назад написала ответ. Медленно —
            # это про срок, а срок настраивается.
            if mo.get("timed_out"):
                L += ["", f"⚠️ **Момус не успел проверить ответ**: модель не уложилась в "
                      f"{int(mo.get('given') or cfg['request_timeout'])} с. Она отвечает — "
                      "просто дольше отпущенного: поднимите срок запроса "
                      "(раздел «Модели», общие настройки). Ответ ниже никем не сверен — "
                      "читайте как черновик."]
            else:
                L += ["", f"⚠️ **Момус не проверил ответ**: {mo.get('why', 'причина неизвестна')}. "
                      "Ответ ниже никем не сверен — читайте как черновик."]
        elif mo.get("clean"):
            # Имя модели и время — необязательные сведения: разбитый Момус может не назвать
            # модель (все направления ответили одной), и отчёт не имеет права падать на этом.
            who = str(mo.get("model") or "модель проверки")
            secs = mo.get("seconds")
            L += ["", f"✅ **Момус: чисто** — каждое утверждение нашло опору в контексте "
                  f"(проверил {who}" + (f", {secs} с" if secs not in (None, "") else "") + ")."]
            if mo.get("suspect"):
                L += ["", "⚠️ Но ни одной из цитат, на которые сослался Момус, в контексте нет "
                      f"({len(mo['quotes']['missing'])} из {mo['quotes']['checked']}): «чисто» стоит перепроверить глазами."]
        elif not int(mo.get("unsupported") or 0):
            # Частичная проверка без находок: молчать нельзя, «без опоры — 0» тоже нельзя —
            # это читается как «Момус всё проверил и всё хорошо».
            why = momus_why(mo)
            L += ["", f"⚠️ **Момус: {momus_summary(mo)}** — "
                  + (f"{why}, " if why else "часть направлений не состоялась, ")
                  + "и отсутствие находок у них ничего не подтверждает. Ответ сверен "
                  "частично: спорные места проверьте глазами."]
        else:
            # Без HTML-свёрток: этот текст читают и в панели, и в журнале разговоров в
            # Obsidian, и в терминале. Разметка, которую понимает только один из трёх,
            # превращается в мусор у остальных двух.
            # Полная проверка с находками говорит по-старому («без опоры — N»): это
            # контракт с отчётом, тестами и привычкой человека. Новые формулировки — только
            # там, где проверка действительно частичная.
            why = momus_why(mo) if mo.get("partial") else ""
            head = (f"Момус: {momus_summary(mo)}" + (f" ({why})" if why else "")
                    if mo.get("partial")
                    else f"Момус: без опоры — {int(mo.get('unsupported') or 0)}")
            L += ["", f"⛔ **{head}**. Утверждения ниже "
                  "контекст не подтверждает: их нельзя переносить в постановку.", "",
                  "**Разбор Момуса:**", ""]
            L += ["> " + line if line.strip() else ">" for line in str(mo.get("text") or "").splitlines()]
            if mo.get("verdict_mismatch"):
                said, listed = mo["verdict_mismatch"]["said"], mo["verdict_mismatch"]["listed"]
                L += ["", f"_Вердикт Момуса называл {said}, а в разборе названо {listed}: взято большее._"]
    if res.get("outside"):
        L += ["", "**Названы карточки, которых не было в контексте, но в базе они есть** — "
              "промах отбора, а не выдумка: спросите точнее или откройте их сами:",
              *[f"  - [[{g}]]" for g in res["outside"]]]
    if res.get("mentioned"):
        L += ["", "**Идентификаторы из таблиц внутри карточек** — своей карточки в базе нет, "
              "знание не выделено. Завести заготовки: `kb:repair --stubs`:",
              *[f"  - {g}" for g in res["mentioned"]]]
    if res.get("ghosts"):
        L += ["", "⛔ **Названо по памяти**: этих имён нет ни в контексте, ни в базе. "
              "Утверждения с такой ссылкой считайте выдуманными:",
              *[f"  - {g}" for g in res["ghosts"]]]
    return "\n".join(L)


def report_pipeline(res: dict, question: str) -> str:
    """Человеческий отчёт для ветки --pipeline: ответ, план, шаги, метрики."""
    lines = [f"# Ответ базы — {utc_label()}", "", f"**Вопрос:** {question}", ""]
    if not res.get("ok"):
        err = res.get("error") or {}
        lines.append(f"✗ Ответа нет: {err.get('message') or res.get('why') or 'причина неизвестна'}")
        if res.get("state_id"):
            label = "План и состояние сохранены" if res.get("plan_created_before_answer") else "Состояние сохранено"
            lines += ["", f"{label}: {res['state_id']}"]
        return "\n".join(lines)
    lines += [str(res.get("answer") or ""), "", "---", ""]
    steps = res.get("steps") or []
    done = sum(1 for s in steps if s.get("status") in ("done", "partial"))
    lines.append(f"План: `{res.get('plan_path')}` · шагов {done}/{len(steps)} · "
                 f"общее время {res.get('metrics', {}).get('total_seconds', res.get('seconds', 0))} с")
    rp = res.get("raptor") or {}
    if rp.get("used"):
        lines.append(f"Поиск: добавлен обзор «{rp.get('title')}» "
                     f"({len(rp.get('cards') or [])} карточек).")
    if res.get("warnings"):
        lines += ["", "## Предупреждения", ""] + [f"- {w}" for w in res["warnings"]]
    metrics = res.get("metrics") or {}
    if metrics:
        lines += ["", "## Метрики", "",
                  f"- успешных шагов: {metrics.get('success_rate')}",
                  f"- ошибок: {metrics.get('errors', 0)} · повторов/фоллбэков: {metrics.get('retries', 0)}",
                  f"- контекст: {metrics.get('context_tokens', 0)} токенов · "
                  f"пул: {metrics.get('pool', {}).get('width', 0)}",
                  f"- модели: {', '.join(metrics.get('models') or []) or '—'}"]
    return "\n".join(lines)


# --------------------------------------------------------------- задача: тезисы

# Больше трёх кусков — это уже не карточка, а документ: тезис тезисов вырождается в
# аннотацию ни о чём, а знание надо не пересказывать, а разрезать (`kb:split`).
MAX_PARTS = 3
# Граница между документом и производством. Публикация режет по ней: в чистовик уходит
# только то, что выше. Маркер ставит тот же код, что пишет разделы ниже, — разойтись им
# негде, а список служебных заголовков в двух местах разошёлся бы на шестом разделе.
from aurora_common import MADE_MARK, card_sources  # noqa: E402 — граница одна на движок

# Правило «критерии без технологий» включается ТИПОМ артефакта, а не глобально: у ОПЗ и
# проектного решения стек — это предмет документа, и общее правило заставило бы критика
# ругаться на каждый. Поле `tech_agnostic` в реестре, по умолчанию выключено.
AGNOSTIC_WRITE = """4a. Критерии успеха — измеримые и **без технологий**: «оформление
   заказа за 3 минуты» — да, «API отвечает за 200 мс» — нет. Требование, называющее
   технологию, нельзя выполнить иначе, даже если иначе лучше.
"""
AGNOSTIC_CHECK = ("• критерий, в который просочилось решение об архитектуре: названа "
                  "технология, протокол, хранилище или конкретный сервис.\n")
# Столько сбоев подряд означает, что лёг шлюз, а не попались плохие карточки. Молотить
# восемью потоками в мёртвый сервер всю ночь — потерянная ночь.
FAILS_IN_A_ROW = 3

PROMPT_DISTILL_PART = """Ты читаешь ЧАСТЬ {n} из {total} перенесённого текста источника.

Карточка: {title}

{body}

Выпиши, что знает ИМЕННО ЭТА часть: определения, правила, условия, значения. Своими
словами не пересказывай — важна суть, а не объём. Если в этой части знания нет (одна
вёрстка, ссылки, оглавление) — ответь одним словом ПУСТО."""

PROMPT_DISTILL_JOIN = """Ниже — выписки из {total} частей одного источника. Собери из них
ОДИН тезис карточки «{title}»: что это такое и по каким правилам работает.

{parts}

Не перечисляй части и не ссылайся на них («в первой части…»). Пиши так, как будто читал
источник целиком. Ничего не добавляй от себя: если чего-то в выписках нет, этого нет."""


PROMPT_PLAN_SOURCE = """Ты планировщик. Источник «{source}» ({size} знаков) не размечен
заголовками — резать его по структуре не по чему, и до сих пор такие уходили человеку.

Ниже — опись абзацев: номер, размер, первые слова. Самого текста ты не видишь и он тебе
не нужен: твоя работа — границы тем, а переносит текст движок дословно.

{outline}

Верни JSON в исходном порядке карточек:
{{"parts": [{{"title": "Название карточки", "from": 1, "to": 7, "to_section": "<раздел>"}}]}}

Правила:
• карточка — одно понятие, правило или сущность. Название — то, как его будут искать;
• раздел (`to_section`) — одно из значений: {section_list}. Раздел — это тип карточки,
  записанный папкой, и угадывать его за тебя движок не будет: выбирай по существу и по
  инструкции ниже, придумывать раздел и подбирать «похожий» нельзя;
• код документа в названии не оставляй: «AC-3.4.2 Отправка начислений» — это имя
  бумаги, а искать будут «Отправка начислений на КБК ОП». Код попадёт в синонимы сам;
• название пиши НА ЯЗЫКЕ ИСТОЧНИКА и его буквами. Источник по-русски — название
  по-русски: «Начисления на КБК ОП», а не «Nachisleniya KBK OP». Транслит рвёт связи:
  в тексте других карточек понятие названо кириллицей, ссылка по нему не сойдётся с
  латинским именем, и карточка останется без единого входа;
• границы не пересекаются; служебные абзацы (шапка, участники, подписи) пропускай;
• меньше двух абзацев в карточку не выделяй;
• если знания в источнике нет вовсе — верни {{"parts": []}}.{guide}"""


PROMPT_PLAN_SPLIT = """Ты планировщик. Карточка «{title}» разрослась до {size} знаков —
это документ, а не карточка знания. Её надо разрезать на атомарные части.

Ниже — раскадровка тела: номер абзаца, размер, первые слова. Самого текста ты не видишь
и он тебе не нужен: твоя работа — границы, а переносит текст движок дословно.

{outline}

Верни JSON в исходном порядке частей:
{{"parts": [{{"title": "Название части", "from": 1, "to": 7}}]}}

Правила:
• часть — это одно понятие, правило или сущность. Не «Раздел 2», а то, о чём он;
• границы не пересекаются и не оставляют дыр: следующая начинается там, где кончилась
  предыдущая;
• куски меньше трёх абзацев не выделяй — присоединяй к соседу по смыслу;
• служебное (оглавление, ссылки, история правок) в части не включай — пропусти номера;
• название части — то, как его будут искать: термин, а не «Общие положения»."""


def outline(text: str, preview: int = 90) -> tuple:
    """Тело карточки → (раскадровка для планировщика, список абзацев).

    Планировщику отдаётся не текст, а его опись: номер, размер, первые слова. Так
    границы можно спланировать даже для тела, которое в окно не влезает целиком —
    ровно тем же приёмом, которым `agent:build` разбирает источники по секциям.
    """
    paras = [p for p in re.split(r"\n\s*\n", text) if p.strip()]
    rows = []
    for i, para in enumerate(paras, 1):
        first = " ".join(para.split())[:preview]
        rows.append(f"  {i}. ({len(para)} симв.) {first}")
    return "\n".join(rows), paras


def zahod(n: int) -> str:
    """«1 заход», «3 захода», «12 заходов» — число в отчёте читает человек."""
    if n % 10 == 1 and n % 100 != 11:
        return "заход"
    if n % 10 in (2, 3, 4) and n % 100 not in (12, 13, 14):
        return "захода"
    return "заходов"


def chunks(text: str, budget: int) -> list:
    """Разрезать текст по границам абзацев, не длиннее бюджета каждый.

    По абзацам, а не по символам: разрез посреди предложения даёт куску оборванную мысль,
    и модель честно выпишет из неё половину правила.
    """
    if budget <= 0 or len(text) <= budget:
        return [text]
    out, cur = [], ""
    for para in text.split("\n\n"):
        if cur and len(cur) + len(para) + 2 > budget:
            out.append(cur)
            cur = para
        else:
            cur = (cur + "\n\n" + para) if cur else para
        # один абзац длиннее бюджета — режем его по строкам, иначе кусок не влезет никогда
        while len(cur) > budget:
            cut = cur.rfind("\n", 0, budget) + 1 or budget
            out.append(cur[:cut])
            cur = cur[cut:]
    if cur:
        out.append(cur)
    return out


from aurora_common import FOOTER  # noqa: E402 — граница истории одна на движок


def apply_split_parts(path: str, parts: list, expect_sig: "str | None" = None) -> list:
    """Записать части разрезанной карточки и превратить её в карту документа. → [(имя файла, название)].

    Части получают `part_of` и ссылки на соседей: карточка без связей — ошибка
    линтера, а нарезка, порождающая сирот, чинит одно и ломает другое. Пусто или одна
    часть — ничего не записано: части уже вынесены, имена заняты в базе.

    Слово человека и история остаются у карты: «Исправления человеком» и «История
    изменений» тела не касаются, они не текст источника и в части не едут. Названия частей
    приходят от планировщика: в шапку и заголовок они идут очищенными, а имя файла должно
    быть свободно во всей базе (имя карточки уникально глобально), а не только в папке.

    Запись — через единый вход шаблонов, и всё или ничего: сначала проба всех частей и карты, потом запись. Часть,
    которую шаблон не принял, не должна оставить карточку без текста, уехавшего в соседние части: нарушение
    поднимается `CT.TemplateViolation` до записи первого файла.

    `expect_sig` — отпечаток карточки, по которому планировщик резал её (`distill_card`); изменилась с тех пор —
    `CT.CardChanged` до записи первого файла: части и карта собраны из старого текста.
    """
    from aurora_common import (card_title_safe, frontmatter, meeting_mark_line, part_stem, set_field,
                               split_frontmatter, split_tail, with_meeting_mark)
    text = open(path, encoding="utf-8", errors="ignore").read()
    fm = frontmatter(text)
    head, rest = split_frontmatter(text)
    folder = os.path.dirname(path)
    stem = os.path.splitext(os.path.basename(path))[0]
    where = os.path.normpath(path).split(os.sep)
    kb = os.sep.join(where[:where.index("AuroraKnowledgeDB") + 1]) \
        if "AuroraKnowledgeDB" in where else "AuroraKnowledgeDB"
    made = []
    for i, (name, chunk) in enumerate(parts):
        name = card_title_safe(name)
        base = re.sub(r"[^\w\- ]+", "", name).strip().replace(" ", "-")[:90] or f"часть-{i+1}"
        # Занятое имя не отбрасывает кусок (его текст пропал бы из базы), а получает суффикс;
        # пусто — часть уже вынесена этим родителем (прошлый прогон).
        safe, mark = part_stem(base, kb, stem, [m[0] for m in made], folder)
        if not safe:
            continue
        if mark:
            name = f"{name} ({mark})"
        made.append((safe, name, os.path.join(folder, safe + ".md"), chunk))
    if len(made) < 2:
        return []
    reg = CT.registry_for(os.path.dirname(os.path.abspath(kb)))
    ptype = fm.get("type") or reg.section_type().get(os.path.basename(folder), "concept")
    kind = CT.fit_kind(ptype, fm.get("kind") or "knowledge", reg)
    cards = []
    for i, (safe, name, dest, chunk) in enumerate(made):
        neighbours = [made[j][0] for j in (i - 1, i + 1) if 0 <= j < len(made)]
        shown = name.replace('"', "'")
        fields = {"title": shown, "status": "draft", "kind": kind, "sources": card_sources(text),
                  "created": TODAY_STR, "updated": TODAY_STR,
                  "part_of": f'"[[{stem}]]"', "related": [f"[[{n}]]" for n in neighbours]}
        if card_sources(text):          # собрал движок из источников родителя; у карточки без источников метки нет
            fields.update({"built": "machine", "source_synced": TODAY_STR})
        cards.append((dest, with_meeting_mark(CT.render_card(ptype, fields, f"# {shown}\n\n{chunk}\n", reg=reg, gap=1))))
    # Исходная карточка остаётся входом: тело уехало в части, вход и провенанс здесь.
    # Статус — служебный: знание теперь в частях, а это карта, и в паке ей не место.
    # Иначе одна и та же мысль попадёт в контекст дважды — списком и текстом.
    mark = meeting_mark_line(card_sources(text))        # источник-стенограмма: карта документа сохраняет пометку встречи
    body = ((f"\n\n{mark}" if mark else "") + f"\n\nКарточка была разрезана: тело выросло до размеров документа, а знание "
            f"ищут атомарным. Границы предложил планировщик; части — дословный текст источника (у карточки "
            f"знания без блоков шаблона страницы: они остались в самом источнике).\n\n"
            + "\n".join(f"- [[{s}|{n}]]" for s, n, _d, _c in made) + "\n")
    _before, tail = split_tail(rest or "")
    if tail.strip():
        body += "\n" + tail.strip() + "\n"
    parent = "---" + set_field(head, "status", "index") + "\n---" + body
    for dest, card in cards:                      # проба: всё или ничего
        bad = CT.check_card_text(dest, card, op="split", reg=reg)
        if bad:
            raise CT.TemplateViolation(dest, "split", bad)
    bad = CT.check_card_text(path, parent, op="repair", reg=reg)
    if bad:
        raise CT.TemplateViolation(path, "repair", bad)
    with CT.card_lock(path):                      # части и карта — одним заходом под замком карточек
        if expect_sig is not None and CT.file_sig(path) != expect_sig:
            raise CT.CardChanged(path, "split")
        for dest, card in cards:
            CT.write_card_text(dest, card, op="split", reg=reg)
        CT.write_card_text(path, parent, op="repair", reg=reg, expect_sig=expect_sig)
    return [(s, n) for s, n, _d, _c in made]


def plan_split(cfg: dict, title: str, text: str, call, deadline: float,
               prefer: int = 0) -> list:
    """Границы нарезки раздутой карточки от планировщика. → [(имя части, текст), …].

    Планировщик видит только опись абзацев, а не текст: границы можно выбрать по описи, и
    так работает даже с телом, которое в окно не влезает. Текст режется движком по этим
    границам дословно — тип `dictionary` и `document` тем и ценны, что их не пересказывают.
    """
    listing, paras = outline(text)
    if len(paras) < 6:
        return []          # шесть абзацев не документ: резать нечего
    r = call(cfg, "planner", [{"role": "user", "content": PROMPT_PLAN_SPLIT.format(
        title=title, size=len(text), outline=listing)}], deadline=deadline, prefer=prefer)
    if not r["ok"]:
        return []
    # `parse_json` достаёт объект, а не массив: модель любит обрамлять ответ текстом, и
    # искать в нём голый массив ненадёжно — просим объект с ключом `parts`.
    rows = (parse_json(r["text"]) or {}).get("parts")
    if not isinstance(rows, list):
        return []
    out, used = [], set()
    for row in rows:
        try:
            a, b = int(row["from"]), int(row["to"])
            name = str(row["title"]).strip()
        except (KeyError, TypeError, ValueError):
            continue
        if not name or a < 1 or b > len(paras) or a > b or any(n in used for n in range(a, b + 1)):
            continue          # пересечения и выходы за край — молча не чиним, пропускаем
        used.update(range(a, b + 1))
        out.append((name, "\n\n".join(paras[a - 1:b]).strip()))
    return out if len(out) >= 2 else []


FEEDBACK_NOTE = ("\n\nПРОШЛЫЙ ТЕЗИС НЕ ПРИНЯТ ШАБЛОНОМ ТИПА. Нарушение: {why}\n"
                 "Напиши тезис заново, исправив именно это; правила выше те же.")


def structured_thesis(raw: str) -> dict | None:
    """Разобрать JSON-ответ distill без записи пустого или битого текста.

    Возвращает `{thesis, changed, empty}` для валидной формы, `None` для не-JSON
    и `{thesis: "", changed: "", empty: <причина>}` для пустого ответа. Пустая
    причина не становится тезисом и не уходит в карточку.
    """
    data, _why = checked_json(raw or "", "DistillResult")
    if data is None:
        if (raw or "").lstrip().startswith("{"):
            return {"error": "ответ JSON не разобран", "thesis": "", "changed": "", "empty": ""}
        return None
    thesis = str(data.get("thesis") or "").strip()
    changed = str(data.get("changed") or "").strip()
    empty = str(data.get("empty") or "").strip()
    if not thesis or not thesis.strip(" .…—-"):
        reason = empty or ("модель вернула заглушку вместо тезиса" if thesis else
                           "модель вернула пустой тезис без причины")
        return {"thesis": "", "changed": "", "empty": reason}
    return {"thesis": thesis, "changed": changed, "empty": ""}


def distill_card(cfg: dict, path: str, call=None, momus: bool = True,
                 deadline: float = 0.0, prefer: int = 0, feedback: str = "") -> dict:
    """Переписать одну карточку `kind: knowledge` в тезис. → шаг для отчёта.

    Дословный текст не пропадает: он уезжает в раздел «Источник» под тезисом. Это и есть
    ответ на вопрос «а вдруг модель потеряла важное» — потерянное лежит строкой ниже, и
    сверить его можно, не поднимая исходник.
    """
    call = call or AG.call_role
    step = {"card": os.path.basename(path), "status": "пропущена", "note": "", "backends": []}
    # Корень проекта — то, что над разделом базы: карточка лежит в `<корень>/<база>/<раздел>/`.
    # Он нужен словарю сокращений: тот читается из базы, а не из папки процесса.
    root = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(path))))
    # Отпечаток снимка берётся ДО чтения: запись по этому тексту (минуты спустя, после вызова модели) сверяет его с
    # файлом и не затирает правку человека, внесённую за это время (BL-SEC-15).
    step["sig"] = _card_sig(path)
    text = open(path, encoding="utf-8", errors="ignore").read()
    head, body = AG.split_frontmatter(text) if hasattr(AG, "split_frontmatter") else (None, None)
    if head is None:
        from aurora_common import split_frontmatter as _sf
        head, body = _sf(text)
    if head is None:
        step["note"] = "нет шапки"
        return step
    # `rest` начинается с закрывающего «\n---» шапки — в тело он не входит. Без этого
    # разделитель уезжает внутрь раздела «Источник», и в файле оказывается три «---».
    body = body[4:] if body.startswith("\n---") else body
    # Пометка встречи — служебная строка движка, не тезис и не источник.
    from aurora_common import MEETING_MARK, card_sources as _srcs_of, is_meeting
    body = "\n".join(l for l in body.split("\n") if not l.startswith(MEETING_MARK))
    from aurora_common import meeting_label
    meetings = [x for x in _srcs_of(text) if is_meeting(x)]
    source_part = body.split(QUOTES)[0] if QUOTES in body else body
    quotes = body.split(QUOTES, 1)[1] if QUOTES in body else source_part
    # Хвост — исправления человека и история: ни то ни другое не текст источника.
    from aurora_common import split_tail, corrections_of
    quotes, footer = split_tail(quotes)
    # Имя сущности — заголовок, а не имя файла. До 1.142.3 модель получала имя файла и с него
    # же начинала тезис: «Формат-выгрузки-детализации-… — формат …» (PRJ-A: 31 тезис).
    from aurora_common import frontmatter as _fm0, looks_like_stem, title_from_stem
    stem = os.path.splitext(os.path.basename(path))[0]
    title = title_from_stem((_fm0(text).get("title") or "").strip().strip('"') or stem)
    deadline = deadline or (time.time() + AG.call_budget(cfg, "worker"))
    kind = (AG.frontmatter_of(text).get("kind") or "").strip().strip('"') \
        if hasattr(AG, "frontmatter_of") else ""
    if not kind:
        from aurora_common import frontmatter as _fm
        kind = (_fm(text).get("kind") or "").strip().strip('"')
    if kind in ("dictionary", "document"):
        # Тело не переписываем ни при каких условиях — только предлагаем границы.
        plan = plan_split(cfg, title, quotes.strip(), call, deadline, prefer)
        if plan:
            step.update(status="слишком длинная", split=plan,
                        note=f"{kind}: тело переросло окно модели; планировщик предлагает "
                             f"частей: {len(plan)} — текст переносится дословно")
        else:
            step.update(status="человеку",
                        note=f"{kind} длиннее окна, а границ планировщик не нашёл — "
                             f"разрежьте руками (`kb:split`)")
        return step
    # Шаблон страницы модель не читает: по нему она писала тезисы «При правках стори
    # после ревью ОБЯЗАТЕЛЬНО писать комментарий…» карточкам журналов и алгоритмов
    # (PRJ-C 30.09.2026). Раздел «Источник» в файле остаётся дословным.
    src = hide_quotes_template(quotes, _srcs_of(text), root, _SERVICE_BLOCKS).strip()
    # Слово человека идёт в задание первым и с высшим приоритетом. До 1.130.0 тезис писался
    # только по тексту источника: исправление лежало в карточке, а тезис ему противоречил,
    # и Момус называл сказанное человеком «утверждением без опоры».
    human = corrections_of(footer)
    lead = (HUMAN_LEAD.format(text=human) if human else "") \
        + (MEETING_LEAD.format(dates="\n".join(
            f"- `{x}` — встреча {meeting_label(x)}" for x in meetings)) if meetings else "")
    # Раньше здесь стояло `[:12000]` — молчаливое обрезание. Всё, что дальше, в тезис не
    # попадало, и об этом никто не узнавал: ни отчёт, ни карточка. Теперь режем по
    # объявленному окну и говорим, когда текст не влезает целиком.
    # Правило 6 — форма тезиса для типа карточки (блок AKDB:PROMPT шаблона). Тип — из шапки, а без него — по разделу.
    from aurora_common import head_scalar as _head_scalar
    card_type = ((_head_scalar(head, "type") or "").strip().strip('"')
                 or CT.registry_for(root).section_type().get(os.path.basename(os.path.dirname(os.path.abspath(path))), ""))
    rules = type_rules_line(root, card_type)
    rules_re = type_rules_line(root, card_type, lead="\n\nФорма тезиса для типа этой карточки: ")
    note_back = (FEEDBACK_NOTE.format(why=" ".join(str(feedback).split())[:500]) if feedback else "")
    budget = AG.prompt_budget(cfg, reserve_chars=len(PROMPT_DISTILL) + len(title) + 200
                              + len(lead) + len(rules))
    parts = [lead + p for p in chunks(src, budget)]
    if len(parts) > MAX_PARTS:
        # Пересказывать такой объём нельзя — но и отдавать человеку с советом «разрежьте»
        # значит оставить ему работу, которую машина умеет. Границы предлагает
        # планировщик, текст переносит движок: модель тела не касается.
        step.update(status="слишком длинная",
                    note=f"{len(src)} символов — это {len(parts)} {zahod(len(parts))} "
                         f"при окне модели: пересказ такого объёма вырождается в "
                         f"аннотацию")
        plan = plan_split(cfg, title, src, call, deadline, prefer)
        if plan:
            step["split"] = plan
            step["note"] += f"; планировщик предлагает частей: {len(plan)}"
        else:
            step["note"] += "; планировщик границ не нашёл — разрежьте руками (`kb:split`)"
        return step

    def once(prompt: str, output_model: str = "") -> dict:
        r = call(cfg, "worker", [{"role": "user", "content": prompt}], deadline=deadline,
                 prefer=prefer, output_model=output_model)
        if r["ok"]:
            step["backends"].append((r["backend"], r["model"]))
            step["tps"] = r.get("tps") or 0
        return r

    # JSON-форма тезиса — под флагом: включим после прогона тестов, чтобы не менять
    # поведение по умолчанию. Текстовая форма остаётся откатом на любой ошибке схемы.
    json_thesis = os.environ.get("AURORA_AGENT_STRUCTURED_DISTILL") == "1"

    # Тезис уже был — значит источник изменился (иначе карточка сюда не попала бы), и
    # переписать его молча нельзя: прежний тезис невосстановим, его писала модель, которой
    # в том же состоянии больше нет. Просим сразу и новый тезис, и строку «что изменилось»:
    # одним вызовом дешевле, а главное — модель в этот момент видит оба текста, тогда как
    # механическая разница на переформатированной странице даст «изменилось всё».
    # Тезис был, только если у карточки есть раздел дословного текста: его заводит сам
    # тезис. Карточка, которую разбор только что перенёс, этого раздела не имеет — всё её
    # тело и есть источник. До 1.118.0 оно принималось за «прежний тезис»: каждый первый
    # тезис шёл как пересборка — без списка карточек для ссылок, с источником в запросе
    # дважды и с ложной записью «источник изменился», куда источник копировался третий
    # раз. На PRJ-A так прошли все 399 карточек с тезисом.
    was_thesis = (source_part or "").strip() if QUOTES in body else ""
    changed = ""
    check_pack = parts[0]          # на чём проверяется итог: источник (один кусок) либо выписки (несколько)
    if len(parts) == 1 and was_thesis:
        a = once(with_terms(PROMPT_REDISTILL.format(
            title=title, was=was_thesis[:4000], body=parts[0], type_rules=rules_re)
            + (DISTILL_JSON_RULE if json_thesis else "") + note_back, parts[0], root),
            output_model="DistillResult" if json_thesis else "")
        if not a["ok"]:
            fail_step(step, model_fail_note(a), a, key="note")
            return step
        raw = (a["text"] or "").strip()
        if json_thesis:
            parsed = structured_thesis(raw)
            if parsed and parsed.get("error"):
                step.update(status="сбой", note=parsed["error"])
                return step
            if parsed is not None and not parsed["thesis"]:
                step.update(status="знания нет", note=parsed["empty"][:200])
                return step
            if parsed is not None:
                thesis = parsed["thesis"]
                changed = parsed["changed"]
            else:
                json_thesis = False          # форма не пришла — разбираем как прежде
        if not json_thesis:
            m = re.split(r"^\s*ИЗМЕНИЛОСЬ:\s*$", raw, maxsplit=1, flags=re.M)
            thesis = re.sub(r"^\s*ТЕЗИС:\s*$", "", m[0], count=1, flags=re.M).strip()
            changed = (m[1].strip() if len(m) > 1 else "")
            if thesis.lstrip().startswith("{"):
                step.update(status="сбой", note="ответ JSON не разобран")
                return step
        step["redistilled"] = True
        # Модель сама сказала «по сути без изменений» — прежний тезис верен, и он уже
        # проверен Момусом, вынесен и связан. Новая формулировка того же ничего не даёт,
        # а стоит второго вызова (Момус) и повторных выноса и связывания: они идут по
        # отметке тезиса. На живых базах так заканчивалась каждая третья пересборка у
        # PRJ-B и четыре из пяти у PRJ-C, и в половине случаев тезис переписывался
        # заметно иначе, хотя знание не менялось (1.138.0).
        if SAME_MEANING.search(changed):
            # «Без изменений» говорит модель, а оно отменяет проверку Момусом — поэтому сначала код: числа, даты
            # и коды прежнего тезиса должны жить в новом источнике, а новый тезис не должен приносить чужих
            # (был «срок 5 дней», стал «3 дня» — тезис устарел, что бы ни ответила модель; AR2-13, KB3-04).
            same, reasons = FID.kept_ok(was_thesis, thesis, src + "\n" + title + "\n" + lead, human)
            if same:
                step["kept"] = True
                thesis = was_thesis
            else:
                step["kept_refused"] = reasons
                changed = (changed + " " if changed else "") + \
                    "[«без изменений» не принято: " + "; ".join(reasons) + "]"
    elif len(parts) == 1:
        # Тезис — без списка карточек. Замер PRJ-A 22.09.2026: получив список, модель
        # начинает ссылаться на карточки как на источники («согласно …», «описано в …»),
        # и строгий Момус находит в тезисах втрое больше утверждений без опоры. Связи
        # ставит отдельный проход, где движок доказывает, что текст не изменился.
        a = once(with_terms(PROMPT_DISTILL.format(title=title, body=parts[0], type_rules=rules)
                            + (DISTILL_JSON_RULE if json_thesis else "") + note_back,
                            parts[0], root),
                 output_model="DistillResult" if json_thesis else "")
        if not a["ok"]:
            fail_step(step, model_fail_note(a), a, key="note")
            return step
        thesis = (a["text"] or "").strip()
        if json_thesis:
            parsed = structured_thesis(thesis)
            if parsed and parsed.get("error"):
                step.update(status="сбой", note=parsed["error"])
                return step
            if parsed is not None and not parsed["thesis"]:
                step.update(status="знания нет", note=parsed["empty"][:200])
                return step
            if parsed is not None:
                thesis = parsed["thesis"]
            else:
                json_thesis = False
        if not json_thesis and thesis.lstrip().startswith("{"):
            step.update(status="сбой", note="ответ JSON не разобран")
            return step
    else:
        # Map-reduce: выписка по каждому куску, потом свод. Момус проверяет и куски, и
        # итог — иначе опора теряется ровно там, где её труднее всего заметить.
        step["parts"] = len(parts)
        notes = []
        for i, chunk in enumerate(parts, 1):
            r = once(with_terms(PROMPT_DISTILL_PART.format(
                n=i, total=len(parts), title=title, body=chunk), chunk, root))
            if not r["ok"]:
                fail_step(step, f"часть {i}: " + model_fail_note(r), r, key="note")
                return step
            piece = (r["text"] or "").strip()
            if piece and not piece.upper().startswith("ПУСТО"):
                notes.append(piece)
                if momus:
                    mp = run_momus(cfg, chunk, f"Выписка из части {i} «{title}»", piece,
                                   call, MOMUS_PREFER)
                    if mp.get("ok") and not mp.get("clean"):
                        step["unsupported"] = step.get("unsupported", 0) + mp["unsupported"]
                        step.setdefault("claims", []).extend(momus_claims(mp.get("text")))
        if not notes:
            step.update(status="знания нет", note="во всех частях одна вёрстка — человеку")
            return step
        j = once(PROMPT_DISTILL_JOIN.format(total=len(parts), title=title,
                                            parts="\n\n".join(notes)))
        if not j["ok"]:
            fail_step(step, "свод частей: " + model_fail_note(j), j, key="note")
            return step
        thesis = (j["text"] or "").strip()
        # Свод написан из выписок, и опора у него — выписки (каждую уже проверил Момус), а не первый кусок
        # источника: факты второй и третьей части иначе получали «без опоры» и счёт шёл дважды (AR2-14).
        check_pack = lead + "\n\n".join(notes)

    if not thesis or thesis.strip().upper().startswith("ПУСТО"):
        step.update(status="знания нет", note="в тексте одна вёрстка — человеку")
        return step
    # Имя файла в начале тезиса — заголовком: модель видела его в списке базы.
    if looks_like_stem(stem) and thesis.startswith(stem):
        thesis = title + thesis[len(stem):]
    # Связывать тезису разрешено, выдумывать имена — нет. Ссылка на карточку, которой в
    # базе не существует, ведёт в никуда, а ремонт заводит под неё пустышку: база растёт
    # именами, которых никто не называл. Имя остаётся словами, знание не страдает.
    thesis, invented = drop_invented_links(thesis, root)
    if invented:
        step["note"] = (step.get("note", "") + f"; снято выдуманных ссылок: {invented}"
                        ).strip("; ")
    # Дешёвый первый слой под Момусом: числа, даты и коды тезиса, которых нет ни в источнике, ни в слове
    # человека. Сами по себе вердикт не меняют (перефраз и вёрстка дают ложные), но попадают в отчёт шага
    # и не дают пропустить проверку: такой тезис Момус смотрит всегда (KB3-04).
    gone = FID.unbacked(thesis, src, human, title, lead)
    if gone:
        step["unbacked"] = gone[:12]
    if momus and not step.get("kept"):
        mo = run_momus(cfg, check_pack, f"Тезис карточки «{title}»",
                       plain_links(thesis, readable=True), call, MOMUS_PREFER)
        step["momus"] = mo
        if mo.get("ok") and not mo.get("clean"):
            step["unsupported"] = step.get("unsupported", 0) + mo["unsupported"]
            step.setdefault("claims", []).extend(momus_claims(mo.get("text")))
    # Подвал не затирается пересборкой, а переезжает в новую карточку и прирастает
    # строкой: дата, документ-основание, что поменялось и прежний тезис. Источник в
    # историю не кладём — он есть в зеркале по `source:`, а прежний тезис невосстановим.
    if step.get("kept"):
        from aurora_common import card_sources as _srcs
        src_name = ", ".join(f"`{s}`" for s in _srcs(text)[:3])
        line = (f"- {TODAY_STR}: источник изменился" + (f" ({src_name})" if src_name else "")
                + ". " + changed + " — прежний тезис оставлен: он уже проверен.")
        if FOOTER in footer:
            footer = footer.rstrip() + "\n" + line + "\n"
        else:
            footer = ((footer.rstrip() + "\n\n") if footer.strip() else "") \
                + f"{FOOTER}\n\n{line}\n"
    elif step.get("redistilled"):
        from aurora_common import card_sources as _srcs
        src_name = ", ".join(f"`{s}`" for s in _srcs(text)[:3])
        line = (f"- {TODAY_STR}: тезис пересобран — источник изменился"
                + (f" ({src_name})" if src_name else "") + ". "
                + (changed or "что именно изменилось, модель не назвала") + "\n"
                + "  <details><summary>прежний тезис</summary>\n\n"
                + "\n".join("  " + l for l in was_thesis.splitlines()) + "\n\n  </details>")
        if FOOTER in footer:
            footer = footer.rstrip() + "\n" + line + "\n"
        else:
            # В хвосте могут стоять одни исправления человека — история заводится после них.
            footer = ((footer.rstrip() + "\n\n") if footer.strip() else "") \
                + f"{FOOTER}\n\n{line}\n"
    new_body = ("\n\n" + thesis.strip() + "\n\n" + QUOTES + "\n" + quotes.rstrip()
                + ("\n\n" + footer.strip() + "\n" if footer.strip() else "\n"))
    # Файл собирается ровно из тех частей, на которые его разобрали: «---» + шапка + тело.
    # Всё, что пишется в шапку, пишется здесь же, до сборки: попытка дописать поле в уже
    # собранный текст промахивается мимо шапки и вклеивает его в тело — так `distilled`
    # однажды оказался посреди раздела «Источник».
    step["head"], step["body"] = head, new_body
    if step.get("kept"):
        step.update(status="без изменений", note="по сути без изменений — тезис оставлен")
    else:
        step.update(status="переписана", note=thesis.splitlines()[0][:110])
    return step


# Карточки, которые тезисы откладывают «человеку» (словарь длиннее окна, а границ планировщик
# не нашёл; части уже вынесены): пока файл тот же, спрашивать модель о нём снова незачем —
# ответ будет тем же. Без этой памяти такая карточка вечно стояла в «осталось», и маршрут
# «Обновить базу» кончался застоем на последнем обороте, хотя проект обновлён (PRJ-B, 6.10.2026).
PARKED = os.path.join(".aurora", "state", "distill_parked.json")
PARKED_STATUSES = ("человеку", "слишком длинная", REFUSED)
CHANGED = "изменена"        # карточку правили во время прогона: запись по устаревшему снимку отменена (BL-SEC-15)
CARD_BUSY = (CT.CardChanged, CT.LockTimeout)       # карточку не записать сейчас: изменена после снимка или замок занят


def _card_sig(path: str) -> str:
    return CT.file_sig(path)


def parked_cards(cwd: str, store: str = "") -> dict:
    """{путь от проекта: отпечаток} — отложенные карточки на момент откладывания. `store` — файл памяти задачи
    (по умолчанию — тезисов); у каждой задачи своя, чтобы отложенное одной не пряталось от другой."""
    path = os.path.join(cwd, store or PARKED)
    if hasattr(CT, "read_small_json"):                # память отложенного растёт с базой: предел щедрый (64 МБ)
        return CT.read_small_json(path, 64 << 20)
    try:                                              # старая копия card_types.py (обновление оборвалось)
        data = json.load(open(path, encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def park_card(cwd: str, path: str, refused: bool = False, store: str = "", sig: "str | None" = None) -> None:
    """Отложить карточку до изменения файла. Отказ шаблона (`refused`) снимается ещё и сменой шаблонов или настроек
    типов: починили шаблоны — карточка возвращается в очередь, не дожидаясь правки своего текста.
    `sig` — отпечаток снимка, по которому вынесен вердикт (`step["sig"]`): карточка, правленая после снимка, уже не та,
    о которой судили, и отложенной не считается (по умолчанию — отпечаток файла сейчас)."""
    data = parked_cards(cwd, store)
    sig = sig or _card_sig(path)
    data[os.path.relpath(path, cwd).replace("\\", "/")] = (sig + "@" + CT.registry_fingerprint(cwd)) if refused else sig
    full = os.path.join(cwd, store or PARKED)
    try:
        os.makedirs(os.path.dirname(full), exist_ok=True)
        write_text_atomic(full, json.dumps(data, ensure_ascii=False, indent=1))
    except OSError:
        pass


def still_parked(cwd: str, path: str, parked: dict) -> bool:
    rel = os.path.relpath(path, cwd).replace("\\", "/")
    if rel not in parked:
        return False
    sig, _at, registry = str(parked[rel]).partition("@")
    return sig == _card_sig(path) and (not registry or registry == CT.registry_fingerprint(cwd))


def distill_queue(cfg: dict, cwd: str, defer_refresh: bool = False) -> list:
    """Очередь переосмысления: карточки знания без тезиса и словари, переросшие окно.

    Очередь собирается обходом файлов и стоит даром — поэтому заходы до конца очереди
    пересчитывают её между заходами сами, а итог называет настоящий остаток.

    `defer_refresh` — внутри цикла маршрута «Обновить базу» карточки, у которых тезис уже
    был и которые разбор только дописал, ждут конца цикла. Следующий оборот может дописать
    их снова, и тезис переписывался бы по разу на оборот: на прогоне PRJ-B 25.09.2026 — 53
    лишних пересборки из 423. Новые карточки идут сразу: по их тезисам вынос находит
    новые сущности для следующего оборота (1.138.0).
    """
    from aurora_common import card_body, frontmatter, is_closed_card, is_placeholder, walk_md
    # Словарь и документ — типы, чьё правило 6 коротко (справочник — сотни знаков): запас под него небольшой, иначе на узком
    # окне бюджет обнулялся бы и «не влезающие» словари перестали бы попадать в очередь.
    window = AG.prompt_budget(cfg, reserve_chars=len(PROMPT_DISTILL) + 400 + 300)
    parked = parked_cards(cwd)
    todo = []
    for p in walk_md(os.path.join(cwd, "AuroraKnowledgeDB"), skip_service=True,
                     skip_archive=True):
        text = open(p, encoding="utf-8", errors="ignore").read()
        fm = frontmatter(text)
        if is_closed_card(fm, text):
            continue                      # зеркало записи повторяет мастер в Raw/, единица документа — его источник: ни тезиса, ни разреза
        kind = (fm.get("kind") or "").strip().strip('"')
        if kind == "knowledge":
            # Заготовке писать тезис не из чего: в ней «знаний пока нет». Модель всё равно
            # писала — пересказывала пустоту своими словами, служебная строка, по которой
            # движок узнаёт пустышку, исчезала, а вызов был оплачен впустую. Остальные шаги
            # агента заготовки пропускали; этот — нет.
            if is_placeholder(fm, text):
                continue
            # Признак «тезис устарел» ставит разбор: перенеся новый текст источника,
            # он снимает `distilled`. Сравнивать хеши здесь значило бы переписывать
            # тезис по СТАРОМУ тексту в карточке — вызов впустую и тот же тезис.
            if (fm.get("distilled") or "").strip():
                continue
            # Вердикт «знания нет» — это результат, и он записан в карточке. Не читать
            # его значит спрашивать модель об одном и том же каждый оборот маршрута: на
            # живом прогоне одна такая карточка держала весь цикл обновления
            # двенадцать оборотов подряд при пустой очереди источников.
            if (fm.get("distill_empty") or "").strip():
                continue
            # Пустое тело модели показывать незачем: сказать по нему она может ровно
            # одно — «знания нет», и это будет стоить вызова. Решаем механикой.
            if not card_body(text).strip():
                continue
            if defer_refresh and (QUOTES in text or (fm.get("distilled_was") or "").strip()):
                continue
            todo.append(p)
        elif kind in ("dictionary", "document") and window:
            # только те, что не влезают: остальные словари трогать незачем и нельзя
            src = text.split(QUOTES, 1)[-1]
            if len(src) > window * MAX_PARTS:
                todo.append(p)
    # Отложенное «человеку» и не изменившееся с тех пор — не работа движка: остатком не считаем.
    todo = [p for p in todo if not still_parked(cwd, p, parked)]
    # Порядок — по имени, как у связывания и выноса: обход папок отдаёт файлы как придётся,
    # и один и тот же прогон брал бы карточки в разном порядке от машины к машине.
    todo.sort()
    return todo


def run_distill(cfg: dict, cwd: str, apply: bool, limit: int, momus: bool = True,
                call=None, skip: set | None = None, window_s: float = 0,
                commit=None, commit_every: int = 0, defer_refresh: bool = False) -> dict:
    """Тезисы для карточек `knowledge`; словари и документы — только режем, если не влезают.

    Тело словаря и документа модель не переписывает никогда — это смысл самих типов. Но
    словарь на сорок тысяч знаков не работает ни как словарь, ни как карточка: его не
    найти выборкой и не подать в контекст. Такому нужна не переработка, а границы —
    их предлагает планировщик, а текст режет движок дословно.

    `skip` — карточки, которые этот прогон уже пробовал: заходы до конца очереди
    (`--until-done`) не берут в следующий заход то, что в прошлом не вышло по содержанию.
    Иначе упавшая карточка вставала бы в голову каждого захода и съедала его.

    `window_s` — окно вместо бюджета шага: вся очередь за один проход (`--until-done`).
    `commit(n)` зовётся каждые `commit_every` записанных карточек — проход на часы не
    держит сделанное незафиксированным. Явный `False` от callback останавливает записи.
    """
    started = time.time()
    budget = started + (window_s or cfg["budget_min"] * 60)
    todo = [p for p in distill_queue(cfg, cwd, defer_refresh) if p not in (skip or ())]
    if todo:
        # Что из шаблона страницы служебное — решено один раз на проект и лежит в кэше.
        _SERVICE_BLOCKS.clear()
        _SERVICE_BLOCKS.update(service_template(cfg, cwd, call))
    total = min(len(todo), limit) if limit else (
        len(todo) if window_s else min(len(todo), cfg["max_steps"]))
    say(f"Карточек к переосмыслению: {len(todo)} · в этот прогон: {total} · "
        + (f"окно {human_time(window_s)}" if window_s else AG.budget_text(cfg)))
    steps, unsupported = [], 0
    tried: list = []
    # Карточки независимы: тезис одной не зависит от тезиса другой, и каждая — это
    # ожидание ответа шлюза, а не работа машины. Последовательный проход держит один
    # запрос в воздухе, тогда как шлюз обслуживает несколько; на 1359 карточках разница
    # между «одна за раз» и «восемь за раз» — это ночь против часа. Запись в файл идёт
    # в главном потоке: два потока, пишущие в разные карточки, безопасны, но проверять
    # это на живой базе мы не будем.
    slots, width = parallel_width(cfg, total)
    done, in_a_row = 0, 0
    # Сколько заданий висит в воздухе прямо сейчас. Человек у экрана видит бегущие
    # строки и не может отличить «шаг идёт в девять потоков» от «шаг идёт в один»:
    # оба выглядят одинаково, а разница между ними — ночь против часа.
    busy, busy_lock = 0, threading.Lock()

    def one(job):
        nonlocal busy
        i, path = job
        # Задание идёт на свой слот: у каждого шлюза своя пропускная способность, и
        # раздавать всё первому значит выстроить очередь на его стороне.
        prefer = slots[i % len(slots)] if len(slots) > 1 else 0
        with busy_lock:
            busy += 1
        try:
            return path, distill_card(cfg, path, call=call, momus=momus,
                                      deadline=min(budget, time.time() + AG.call_budget(cfg, "worker")),
                                      prefer=prefer)
        except Exception as e:                              # noqa: BLE001
            # Одна нечитаемая карточка не должна ронять ночной прогон: сбой становится
            # шагом со статусом, а не исключением, всплывающим из пула и уносящим партию.
            # Трассировка — в журнал сбоев: по строке «KeyError: 'x'» место не найти.
            return path, crash_step(rel_or_abs(path), e, card=os.path.basename(path))
        finally:
            with busy_lock:
                busy -= 1

    def apply_split(path: str, step: dict) -> None:
        """Записать части и превратить исходную карточку в карту документа."""
        made = apply_split_parts(path, step["split"], expect_sig=step.get("sig"))
        if len(made) < 2:
            step["note"] += "; части уже вынесены"
            return
        step["note"] += f"; разрезана на {len(made)}"

    written = [0]
    commit_failed = False

    def changed_step(step, path, why=None):
        """Карточку изменили, пока шла модель (или замок карточек занят): запись не сделана, правка человека цела. Карточка
        не откладывается и не отмечается осмотренной — следующий оборот (или следующий прогон) возьмёт её со свежим текстом."""
        busy = isinstance(why, CT.LockTimeout)
        step.update(status=CHANGED, note=("замок карточек занят другим процессом" if busy else "карточка изменена во время прогона")
                    + " — тезис не записан, карточка вернётся в очередь")
        if commit and commit_every and step.get("head") is not None:
            written[0] -= 1
        say(f"    ↻ {os.path.basename(path)}: {step['note'].split(' — ')[0]} — запись отменена")
        return step

    def finish(path, step):
        nonlocal unsupported, commit_failed
        steps.append(step)
        tried.append(path)
        if apply and step["status"] in PARKED_STATUSES:
            # Ждёт человека — в следующие обороты не считаем. Разрезанная ниже карточка
            # меняется, и её отпечаток с запомненным уже не совпадёт.
            park_card(cwd, path, refused=step["status"] == REFUSED, sig=step.get("sig"))
        if apply and step.get("head") is not None and commit and commit_every:
            written[0] += 1          # коммит — ниже, когда тезис уже записан
        say(f"  {progress(done, total, started)}"
            + (f" · потоков {busy}/{width}" if width > 1 else " · в один поток")
            + f" · {os.path.basename(path)}"
            f" → {step['status']}"
            + (f": {step['note'][:100]}" if step["note"] else "") + where(step))
        if step.get("unsupported"):
            unsupported += step["unsupported"]
        if apply and step["status"] == "знания нет":
            # Вердикт — тоже результат. Не записав его, движок спрашивает модель об
            # одном и том же каждый оборот маршрута. Отдельным полем, а не `distilled`:
            # тезиса у карточки нет, и говорить обратное нельзя — по `distilled` идут
            # связывание, вынос определений и замер качества поиска. Разбор снимает это
            # поле вместе с `distilled`, когда переносит новый текст источника: текст
            # изменился — вопрос задаётся заново.
            from aurora_common import with_fields
            # Сначала прочитать, потом открыть на запись. Обратный порядок в одной
            # строке обнуляет файл до того, как его прочтут: `open(..., "w")` считается
            # раньше аргумента. Проверено — карточка теряется целиком.
            was = open(path, encoding="utf-8", errors="ignore").read()
            try:
                _done, why = CT.try_write_card(path, with_fields(was, {"distill_empty": TODAY_STR}), op="header",
                                               expect_sig=step.get("sig"))
            except CARD_BUSY as e:
                return changed_step(step, path, e)
            if why:
                refuse_step(step, why, path)
                park_card(cwd, path, refused=True, sig=step.get("sig"))
                say(f"    ✗ шаблон не принял вердикт «знания нет»: {why[:140]}")
            return
        if apply and step.get("split"):
            try:
                apply_split(path, step)
            except CARD_BUSY as e:
                return changed_step(step, path, e)
            except REFUSALS as e:
                refuse_step(step, f"разрез не записан, карточка осталась как была: {e}", path)
                park_card(cwd, path, refused=True, sig=step.get("sig"))
                say(f"    ✗ шаблон не принял разрез: {str(e)[:140]}")
            return
        if apply and step.get("head") is not None:
            from aurora_common import with_fields
            # Тезис оставлен — оставлена и его отметка: по ней вынос и связывание знают,
            # что этот тезис они уже видели.
            was = re.search(r"^distilled_was:[ \t]*(\S[^\n]*?)[ \t]*$", step["head"], re.M)
            head_now = re.sub(r"^distilled_was:.*$\n?", "", step["head"], flags=re.M)
            fields = {"distilled": (was.group(1) if step.get("kept") and was else TODAY_STR)}
            if not step.get("kept") and (by := used_model(step)):
                fields["distilled_by"] = f'"{by}"'   # тезис пишет модель — назовём её
            if step.get("unsupported"):
                fields["unsupported"] = str(step["unsupported"])
            text = "---" + head_now + "\n---" + step["body"]
            checked = not step.get("kept") and (step.get("momus") or {}).get("ok")
            if checked and not step.get("unsupported"):
                # Новый тезис проверен и чист — прежняя пометка о нём больше не говорит.
                text = set_unsupported(text, 0)
            # Пометку встречи ставит движок: тезис переписан — она на месте.
            from aurora_common import with_meeting_mark
            try:
                _done, why = CT.try_write_card(path, with_meeting_mark(with_fields(text, fields)), op="body",
                                               expect_sig=step.get("sig"))
            except CARD_BUSY as e:
                return changed_step(step, path, e)
            if why and not step.get("parts") and not step.get("kept"):
                # Тезис модели не прошёл шаблон типа: одна повторная попытка с текстом нарушения в запросе (как у разбора
                # источников). Второй отказ — карточка остаётся как была и откладывается до изменения (источника,
                # исправления или самого шаблона).
                again = distill_card(cfg, path, call=call, momus=momus, feedback=why,
                                     deadline=min(budget, time.time() + AG.call_budget(cfg, "worker")))
                if again.get("head") is not None and again.get("status") == "переписана":
                    step.clear()
                    step.update(again, retried=True)
                    head_now = re.sub(r"^distilled_was:.*$\n?", "", step["head"], flags=re.M)
                    fields = {"distilled": TODAY_STR}
                    if by := used_model(step):
                        fields["distilled_by"] = f'"{by}"'
                    if step.get("unsupported"):
                        fields["unsupported"] = str(step["unsupported"])
                    text = "---" + head_now + "\n---" + step["body"]
                    try:
                        _done, why = CT.try_write_card(path, with_meeting_mark(with_fields(text, fields)), op="body",
                                                       expect_sig=step.get("sig"))
                    except CARD_BUSY as e:
                        return changed_step(step, path, e)
            if why:
                refuse_step(step, why, path)
                park_card(cwd, path, refused=True, sig=step.get("sig"))
                if commit and commit_every:
                    written[0] -= 1
                say(f"    ✗ шаблон не принял тезис: {why[:140]}")
                return
            if checked:
                record_unsupported(cwd, path, step.get("claims"), step.get("unsupported", 0))
            if commit and commit_every and written[0] % commit_every == 0:
                commit_failed = commit(written[0]) is False

    def keep_going(step) -> bool:
        """Сбой за сбоем — признак мёртвого шлюза, а не плохих карточек."""
        nonlocal in_a_row
        in_a_row = in_a_row + 1 if dead_fail(step) else 0
        if in_a_row >= FAILS_IN_A_ROW:
            say(f"  {FAILS_IN_A_ROW} сбоя подряд — останавливаюсь: это шлюз, а не "
                f"карточки. Проверьте `agent:ping`")
            return False
        return time.time() <= budget

    jobs = list(enumerate(todo[:total]))
    if width == 1:
        # Почему в один поток — говорим сразу. Молча последовательный прогон выглядит
        # так же, как параллельный, только идёт в девять раз дольше, и человек ищет
        # причину в шлюзе, а она в его же настройке.
        say(threads_line(cfg, 1, "карточка одна" if total == 1 else ""))
        for job in jobs:
            path, step = one(job)
            done += 1
            finish(path, step)
            if commit_failed or not keep_going(step):
                break
    else:
        # В работе столько карточек, сколько слотов; ответ пишется, как только пришёл.
        # Прежний `ex.map` отдавал ответы по порядку — готовый тезис ждал записи, пока
        # допишется медленная соседка, — а остановка по «трём сбоям подряд» выходила из
        # `with`, который доигрывал ВСЮ партию в лежащий шлюз и выбрасывал ответы. Теперь
        # при остановке новых карточек не берём, а начатые дописываем: они уже оплачены.
        from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
        say(threads_line(cfg, width))
        queue = iter(jobs)
        stop = False
        with ThreadPoolExecutor(max_workers=width) as ex:
            flying = {ex.submit(one, job) for job in itertools.islice(queue, width)}
            while flying:
                ready, flying = wait(flying, return_when=FIRST_COMPLETED)
                for fut in ready:
                    path, step = fut.result()
                    done += 1
                    finish(path, step)
                    if commit_failed:
                        break
                    if not stop and not keep_going(step):
                        stop = True
                if commit_failed:
                    for fut in flying:
                        fut.cancel()
                    break
                if not stop:
                    flying |= {ex.submit(one, job)
                               for job in itertools.islice(queue, width - len(flying))}
    return {"steps": steps, "left": len(todo) - sum(1 for s_ in steps if s_["status"] != CHANGED), "unsupported": unsupported,
            "seconds": round(time.time() - started, 1), "tried": tried,
            "stopped": "commit_result" if commit_failed else "",
            # Предохранитель сработал — заходы до конца очереди встают, как у связывания:
            # следующий заход упёрся бы в тот же лежащий шлюз.
            "gateways_down": in_a_row >= FAILS_IN_A_ROW}


def recheck_unsupported(cfg: dict, cwd: str, apply: bool, limit: int = 0, call=None) -> dict:
    """Перепроверить карточки с пометкой `unsupported:` — только Момусом, тезис не трогаем.

    Пометка без самих утверждений человеку ничего не даёт: проверять нечего. Проход сверяет
    нынешний тезис с перенесённым текстом источника (и с исправлениями человека, если они
    есть) и записывает, что именно без опоры, в `meta/unsupported.md`. Опора нашлась
    всему — пометка снимается.
    """
    from concurrent.futures import ThreadPoolExecutor
    from aurora_common import (corrections_of, frontmatter, split_frontmatter, split_tail,
                               walk_md)
    call = call or AG.call_role
    todo = []
    for path in sorted(walk_md(os.path.join(cwd, "AuroraKnowledgeDB"), skip_service=True,
                               skip_archive=True)):
        text = open(path, encoding="utf-8", errors="ignore").read()
        if str(frontmatter(text).get("unsupported") or "0").strip() not in ("", "0"):
            todo.append(path)
    total = len(todo)
    if limit:
        todo = todo[:limit]
    say(f"Карточек с пометкой «без опоры»: {total} · в этот прогон: {len(todo)}")

    # Обрыв связи — не свойство карточки. Не останавливаем очередь после пяти отказов
    # (1.231.7): ждём восстановления и повторяем ТУ ЖЕ карточку. Пока связи нет, новые
    # вызовы не начинаются; пользователь подключает VPN, работа продолжается с этого места.
    # Молчание по сроку при живой связи — не обрыв: две попытки, потом честный «сбой»,
    # чтобы одна медленная карточка не держала всю очередь.

    def one(path: str) -> tuple:
        slow_tries = 0
        link_tries = 0
        while True:
            sig = _card_sig(path)
            text = open(path, encoding="utf-8", errors="ignore").read()
            head, body = split_frontmatter(text)
            body = body[4:] if (body or "").startswith("\n---") else (body or "")
            if QUOTES not in body:
                return path, {"status": "нет источника"}
            thesis, quotes = body.split(QUOTES, 1)
            quotes, footer = split_tail(quotes)
            human = corrections_of(footer)
            lead = HUMAN_LEAD.format(text=human) if human else ""
            title = (frontmatter(text).get("title") or os.path.basename(path)[:-3]).strip().strip('"')
            budget = AG.prompt_budget(cfg, reserve_chars=len(PROMPT_MOMUS) + len(thesis) + 400)
            # Источник мог не влезть в окно и быть нарезан: утверждение без опоры — то, чего нет ни в одном куске
            # (раньше смотрели только первый, и ложная пометка карточки из двух-трёх кусков не снималась никогда).
            packs = [lead + c for c in chunks(quotes.strip(), budget)] or [lead]
            pack = packs[0]
            mo = run_momus_chunks(cfg, packs, f"Тезис карточки «{title}»",
                                  plain_links(thesis.strip(), readable=True), call, MOMUS_PREFER)
            if mo.get("ok"):
                return path, {"status": "чисто" if mo.get("clean") else "без опоры", "sig": sig,
                              "count": mo.get("unsupported", 0), "claims": momus_claims(mo.get("text"))}
            step = fail_step({}, mo.get("why", "") or "проверка не состоялась",
                             mo.get("call"), subject=path,
                             extra_chars={"pack": len(pack), "thesis": len(thesis)})
            step["link"] = bool((mo.get("call") or {}).get("link"))
            if step["link"]:
                link_tries += 1
                say(f"  ⏸ {os.path.basename(path)[:-3]} · связи нет ({link_tries}-й раз) — "
                    "жду восстановления, карточка остаётся в работе")
                deadline = time.time() + (24 * 3600 if AG.persist_mode() else 2 * 3600)
                if not wait_for_link(deadline, link_tries):
                    time.sleep(OFFLINE_WAIT)
                continue
            if step.get("slow") and slow_tries < 2:
                slow_tries += 1
                say(f"  ⏳ {os.path.basename(path)[:-3]} · модель не уложилась в срок — "
                    f"повторю ({slow_tries}/2)")
                time.sleep(LINK_POLL)
                continue
            return path, step

    def safe_one(path: str) -> tuple:
        """`one` с границей исключений: нечитаемая карточка — шаг «сбой», а не конец прогона
        (в записи часть карточек к этому моменту уже переписана)."""
        try:
            return one(path)
        except BrokenPipeError:
            raise                   # труба панели закрыта: прогон брошен — это конец, а не сбой единицы
        except Exception as e:                              # noqa: BLE001 — граница единицы работы
            return path, crash_step(path, e)

    width = max(1, parallel_width(cfg, len(todo), "qa")[1]) if todo else 1
    steps = []
    from concurrent.futures import as_completed
    with ThreadPoolExecutor(max_workers=width) as pool:
        # По мере готовности, а не по порядку: большая первая карточка держала весь отчёт
        # о ходе, и 142 проверки PRJ-C семь минут выглядели зависшими.
        for i, fut in enumerate(as_completed([pool.submit(safe_one, p_) for p_ in todo]), 1):
            path, st = fut.result()
            st["card"] = os.path.basename(path)
            steps.append(st)
            say(f"  [{i}/{len(todo)}] {st['card'][:-3]} → {st['status']}"
                + (f" {st['count']}" if st.get("count") else "")
                + (f": {st['note'][:160]}" if st["status"] == "сбой" and st.get("note") else ""))
            if apply and st["status"] in ("чисто", "без опоры"):
                text = open(path, encoding="utf-8", errors="ignore").read()
                new = set_unsupported(text, st["count"])
                if new != text:
                    try:
                        _done, why = CT.try_write_card(path, new, op="header", expect_sig=st.get("sig"))
                    except CARD_BUSY:
                        st.update(status=CHANGED, note="карточка изменена во время проверки — пометка не тронута")
                        continue
                    if why:
                        refuse_step(st, why, path)
                        continue
                record_unsupported(cwd, path, st["claims"], st["count"])
    return {"steps": steps, "total": total,
            "clean": sum(1 for s in steps if s["status"] == "чисто"),
            "flagged": sum(1 for s in steps if s["status"] == "без опоры"),
            "claims": sum(len(s.get("claims") or []) for s in steps),
            "failed": sum(1 for s in steps if s["status"] == "сбой")}


def report_recheck(res: dict, apply: bool) -> str:
    L = [f"# Перепроверка утверждений без опоры — {utc_label()}", "",
         f"Режим: {'запись' if apply else 'предпросмотр'} · помеченных: {res['total']} · "
         f"проверено: {len(res['steps'])} · опора нашлась всему: {res['clean']} · "
         f"без опоры: {res['flagged']} (утверждений: {res['claims']}) · сбоев: {res['failed']}",
         "", f"Список для человека: `{UNSUPPORTED_MD}`" if apply else
         "(предпросмотр) Ничего не записано. Повторите с --apply."]
    bad = [s for s in res["steps"] if s["status"] == "сбой"]
    if bad:
        L += ["", "## Сбои проверки", ""] + [f"- {s['card']}: {s.get('note') or '—'}"
                                            for s in bad[:20]]
        if len(bad) > 20:
            L.append(f"- … ещё {len(bad) - 20}")
    return "\n".join(L)


def report_distill(res: dict, apply: bool) -> str:
    made = [s for s in res["steps"] if s["status"] == "переписана"]
    kept = [s for s in res["steps"] if s["status"] == "без изменений"]
    empty = [s for s in res["steps"] if s["status"] == "знания нет"]
    bad = [s for s in res["steps"] if s["status"] == "сбой"]
    long = [s for s in res["steps"] if s["status"] == "слишком длинная"]
    refused = [s for s in res["steps"] if s["status"] == REFUSED]
    changed = [s for s in res["steps"] if s["status"] == CHANGED]
    parted = [s for s in made if s.get("parts")]
    L = [f"# Агент · тезисы карточек — {utc_label()}", "",
         f"Режим: {'запись' if apply else 'предпросмотр'} · переписано: {len(made)} · "
         + (f"по сути без изменений (тезис оставлен): {len(kept)} · " if kept else "")
         + f"без знания: {len(empty)} · сбоев: {len(bad)} · "
         + (f"шаблон не принял: {len(refused)} · " if refused else "")
         + (f"изменены во время прогона (вернутся в очередь): {len(changed)} · " if changed else "")
         + f"осталось: {res['left']}", ""]
    if refused:
        L += ["## Шаблон типа не принял запись", "",
              "Тезис (или разрез) нарушает шаблон типа карточки; карточка осталась как была и отложена до "
              "изменения — повтор того же вызова дал бы то же. Причина записана в `failures.jsonl` прогона:", ""]
        L += [f"- {s['card']}: {s['note'][:160]}" for s in refused[:15]]
        L += [""]
    if parted:
        L += [f"Собрано из частей: {len(parted)} — источник не влез в окно модели за один "
              f"заход. Тезис сведён из выписок, каждую проверял Момус.", ""]
    if long:
        L += ["## Слишком длинные для окна модели", "",
              "Пересказ такого объёма вырождается в аннотацию: это документ, а не "
              "карточка. Разрежьте — `kb:split` сделает из заголовков атомарные карточки, "
              "а саму карточку превратит в карту документа.", ""]
        L += [f"- {s['card']}: {s['note']}" for s in long[:15]]
        L += [""]
    # Под предупреждением — только помеченные карточки. Раньше за ним сразу шёл список
    # всех переписанных, без своего заголовка, и человек шёл проверять не те: в прогоне
    # PRJ-B 24.09.2026 под «помечены 3» стояли 13 карточек.
    flagged = [s for s in made if s.get("unsupported")]
    if res["unsupported"]:
        L += [f"⚠️ Момус нашёл утверждений без опоры: {res['unsupported']}. Карточки "
              "помечены `unsupported:`, утверждения записаны в `meta/unsupported.md`; "
              "перепроверку делает `agent:distill --recheck`:", ""]
        L += [f"- {s['card']}: без опоры {s['unsupported']}" for s in flagged[:15]]
        if len(flagged) > 15:
            L.append(f"- … ещё {len(flagged) - 15}")
        L += [""]
    # Механический слой под Момусом (BL-KBA-05): что нашёл код, а не модель.
    refused_keep = [s for s in res["steps"] if s.get("kept_refused")]
    if refused_keep:
        L += ["## «Без изменений» не принято", "",
              "Модель ответила, что тезис верен, но числа, даты или коды разошлись с источником: тезис пересобран и "
              "прошёл проверку Момусом.", ""]
        L += [f"- {s['card']}: {'; '.join(s['kept_refused'])[:200]}" for s in refused_keep[:15]]
        L += [""]
    unbacked = [s for s in made if s.get("unbacked")]
    if unbacked:
        L += ["## Числа, даты и коды без опоры в источнике", "",
              "Перефраз и вёрстка дают ложные срабатывания, поэтому это подозрение, а не приговор: смотрите глазами.", ""]
        L += [f"- {s['card']}: {', '.join(s['unbacked'][:6])}" for s in unbacked[:15]]
        if len(unbacked) > 15:
            L.append(f"- … ещё {len(unbacked) - 15}")
        L += [""]
    if made:
        L += ["## Переписанные тезисы", ""]
        L += [f"- {s['card']}: {s['note']}" for s in made[:15]]
        if len(made) > 15:
            L.append(f"- … ещё {len(made) - 15}")
    if empty:
        L += ["", "## Знания в источнике нет", ""] + [f"- {s['card']}" for s in empty[:10]]
    return "\n".join(L)


# ------------------------------------------------------------------ прогон

def run_aliases(cfg: dict, cwd: str, apply: bool, use_critic: bool, limit: int,
                call=None) -> dict:
    started = time.time()
    budget = started + cfg["budget_min"] * 60
    before_conflicts, before_errors = lint_conflicts(cwd), lint_errors(cwd)
    conflicts = read_conflicts(cwd)
    if limit:
        conflicts = conflicts[:limit]

    steps, fails, stopped = [], {}, ""
    say(f"Конфликтов в работе: {len(conflicts)} · лимит шагов {cfg['max_steps']} · "
        + AG.budget_text(cfg))
    slots, width = parallel_width(cfg, len(conflicts))
    
    from concurrent.futures import ThreadPoolExecutor, as_completed
    progress_lock = threading.Lock()

    if width == 1:
        for alias, cards in conflicts:
            if time.time() > budget:
                stopped = f"бюджет {cfg['budget_min']} мин исчерпан"
                break
            if len(steps) >= cfg["max_steps"]:
                stopped = f"дошли до лимита шагов ({cfg['max_steps']})"
                break
            total = min(len(conflicts), cfg["max_steps"])
            if not steps:
                say(threads_line(cfg, 1, "разбор синонимов идёт по очереди: решение по "
                                         "одной паре меняет картину для следующих"))
            say(f"  {progress(len(steps), total, started)} · 1 поток · «{alias[:50]}» …")
            step = solve_conflict_safe(cfg, cwd, alias, cards, apply, use_critic, call=call,
                                       deadline=min(budget, time.time() + AG.call_budget(cfg, "worker")))
            steps.append(step)
            say(f"      → {step['status']}"
                + (f": {step['note'][:110]}" if step["note"] else "") + where(step))
            if step["status"] == "сбой":
                key = step["note"][:60]
                fails[key] = fails.get(key, 0) + 1
                if fails[key] >= SAME_FAIL_LIMIT:
                    steps.append({"alias": "—", "status": "стоп",
                                  "note": f"одна и та же ошибка {SAME_FAIL_LIMIT} раза подряд: {key}",
                                  "backends": [], "degraded": False})
                    break
                if cfg["debug"]:
                    steps.append({"alias": "—", "status": "стоп",
                                  "note": "отладка включена: стоп на первой ошибке",
                                  "backends": [], "degraded": False})
                    break
    else:
        total = min(len(conflicts), cfg["max_steps"])
        # Конфликты над общей карточкой — сериально: решение одного переписывает alias
        # в базе и меняет картину для следующего. Раскладываем на группы по пересечению
        # карточек — жадно O(N²): конфликт уходит в первую группу, с которой пересекается,
        # иначе заводит новую. Группы карточек не делят — идут параллельно, конфликты
        # внутри группы — строго один за другим.
        def cards_of(cards):
            if isinstance(cards, str):
                cards = [cards]
            return frozenset(str(c).strip() for c in (cards or []) if str(c).strip())

        # Сливаем ВСЕ пересёкшиеся группы, а не входим в первую. Конфликт-мост (общая
        # карточка с одной группой и общая с другой) обязан склеить их в одну: иначе две
        # группы разъедутся по потокам, продолжая делить карточку, и вернётся ровно та
        # гонка, ради которой группировка и заведена.
        groups = []                              # [[карточки, [(i, alias, cards)]]]
        for i, (alias, cards) in enumerate(conflicts[:total]):
            cs = cards_of(cards)
            hit = {k for k, g in enumerate(groups) if cs & g[0]}
            merged = [set(cs), [(i, alias, cards)]]
            for k in hit:
                merged[0] |= groups[k][0]
                merged[1] += groups[k][1]
            groups = [g for k, g in enumerate(groups) if k not in hit] + [merged]
        # Порядок восстанавливаем по исходному номеру: решение по одному синониму меняет
        # картину для следующего, и «следующий» — это следующий у человека, а не тот,
        # кого слияние случайно поставило первым.
        for g in groups:
            g[1].sort(key=lambda row: row[0])
        groups.sort(key=lambda g: g[1][0][0])
        groups = [[g[0], [(a, c) for _i, a, c in g[1]]] for g in groups]

        effective = min(len(slots), len(groups)) or 1
        # Говорим настоящее число, а не запрошенное: работа идёт группами, и групп может
        # быть меньше, чем слотов. Объявить N потоков и гонять в двух — то самое враньё
        # про параллельность, из-за которого ускорение «не чувствуется».
        say(threads_line(cfg, effective,
                         "" if effective >= width else
                         f"групп конфликтов {len(groups)}, а слотов {len(slots)}: "
                         f"конфликты над общей карточкой идут по одному"))
        stop = threading.Event()

        def process_group(items):
            nonlocal stopped
            for alias, cards in items:
                if stop.is_set() or time.time() > budget or len(steps) >= cfg["max_steps"]:
                    break
                step = solve_conflict_safe(cfg, cwd, alias, cards, apply, use_critic, call=call,
                                           deadline=min(budget, time.time() + AG.call_budget(cfg, "worker")))
                with progress_lock:
                    # Шаг уже сделан и, с `apply`, записан в базу: выбросить его из отчёта
                    # значит оставить правку, о которой прогон не знает. Лимиты проверяются
                    # до начала работы, а не после неё.
                    steps.append(step)
                    say(f"  {progress(len(steps) - 1, total, started)} · потоков "
                        f"{effective} · «{alias[:50]}» …")
                    say(f"      → {step['status']}"
                        + (f": {step['note'][:110]}" if step["note"] else "") + where(step))
                    if step["status"] == "сбой":
                        key = step["note"][:60]
                        fails[key] = fails.get(key, 0) + 1
                        if fails[key] >= SAME_FAIL_LIMIT:
                            stopped = f"одна и та же ошибка {SAME_FAIL_LIMIT} раза подряд: {key}"
                            stop.set()
                        elif cfg["debug"]:
                            stop.set()

        with ThreadPoolExecutor(max_workers=effective) as executor:
            futures = [executor.submit(process_group, g[1]) for g in groups]
            for f in as_completed(futures):
                # Результат читаем не ради значения, а ради исключения: не прочитанная
                # Future уносит падение воркера с собой, группа молча не обрабатывается,
                # и прогон отчитывается как успешный.
                f.result()

    after_conflicts = lint_conflicts(cwd) if apply else before_conflicts
    after_errors = lint_errors(cwd) if apply else before_errors
    return {"steps": steps, "seconds": round(time.time() - started, 1),
            "before": {"conflicts": before_conflicts, "errors": before_errors},
            "after": {"conflicts": after_conflicts, "errors": after_errors},
            "total_conflicts": len(conflicts), "limited": bool(limit),
            "stopped": stopped, "left": len(conflicts) - len(
                [s for s in steps if s["status"] != "стоп"])}


def verdict(res: dict, apply: bool) -> tuple:
    """Оракул прогона: разобран ли каждый конфликт и не выросли ли ошибки базы.

    Ноль конфликтов любой ценой — вредная цель: часть из них дубли, и агент, добиваясь
    нуля, начал бы выдумывать различия там, где карточки надо сливать. Поэтому успех —
    «каждый конфликт разобран»: уточнён или слит как дубль.
    """
    done = [s for s in res["steps"] if s["status"] in ("уточнено", "уточнил бы",
                                                      "слито", "слил бы")]
    bad = [s for s in res["steps"] if s["status"] in ("сбой", "отклонено критиком", "стоп",
                                                      "не начат")]
    grew = apply and res["before"]["errors"] >= 0 and res["after"]["errors"] > res["before"]["errors"]
    # Сколько конфликтов агенту вообще показали. Если меньше, чем видит линтер, — это не
    # успех, а слепое пятно: отчёт «каждый разобран» о неполном списке хуже, чем провал.
    blind = 0 if res.get("limited") else max(0, res["before"]["conflicts"] - res["total_conflicts"])
    left = res.get("left", 0)
    blind_after = oracle_blind(res, apply)
    ok = (not bad and not grew and not blind and not blind_after
          and len(done) == res["total_conflicts"] - left)
    why = []
    if blind_after:
        why.append("линтер не ответил (срок или запуск) — ошибки базы не сверены")
    if left and res.get("stopped"):
        why.append(f"разобрано {len(done)} из {res['total_conflicts']}, "
                   f"{res['stopped']}")
    if blind:
        why.append(f"агент увидел {res['total_conflicts']} конфликтов из "
                   f"{res['before']['conflicts']} по линтеру — список пришёл неполным")
    if bad:
        why.append(f"не разобрано: {len(bad)}")
    if grew:
        why.append(f"ошибок в базе стало больше: {res['before']['errors']} → "
                   f"{res['after']['errors']}")
    return ok, "; ".join(why) or "каждый конфликт разобран, ошибок не прибавилось"


def report_build(res: dict, cp: dict, apply: bool, use_critic: bool, cfg: dict) -> str:
    ok, why = verdict_build(res, apply)
    L = [f"# Агент · сборка базы — {utc_label()}", "",
         f"Режим: {'запись' if apply else 'предпросмотр'} · критик: "
         f"{'да' if use_critic else 'нет'} · адаптер: {cfg['adapter']}",
         (f"Партия {res['partition']}" if res["partition"] else "По плану подряд")
         + f" · источников в работе: {res['total']} · время: {res['seconds']} с"
         + (f" (~{res['seconds'] / len(res['steps']):.0f} с на источник)"
            if res["steps"] else ""), ""]
    L += checkpoint_lines(cp)
    L += ["| Источник | Итог |", "|---|---|"]
    for s in res["steps"]:
        L.append(f"| {s['alias'][:70]} | {s['status']} |")

    made = [s for s in res["steps"] if s["status"] in BUILT]
    if made:
        L += ["", "## Какие карточки собраны", ""]
        L += [f"- {s['alias']}: {s['note']}" for s in made]
    empty = [s for s in res["steps"] if s["status"] in ("пусто — отмечено", "отметил бы пустым")]
    if empty:
        L += ["", "## Источники без знания", "",
              "Отмечены пустыми с причиной — они больше не будут возвращаться в план.", ""]
        L += [f"- {s['alias']}: {s['note']}" for s in empty]
    rej = [s for s in res["steps"] if s["status"] in ("отклонено критиком",
                                                      "отклонено проверкой")]
    if rej:
        L += ["", "## Не записано: разбор не прошёл проверку", "",
              "Эти источники остались неразобранными. «Отклонено проверкой» — арифметика "
              "движка (секции пересекаются или их нет), «отклонено критиком» — вторая "
              "модель. Повторный прогон возьмётся за них заново.", ""]
        L += [f"- {s['alias']} — {s['status']}: {s['note']}" for s in rej]
    fail = [s for s in res["steps"] if s["status"] == "сбой"]
    if fail:
        L += ["", "## Сбои", ""]
        L += [f"- {s['alias']}: {s['note']}" for s in fail]
    human = [s for s in res["steps"] if s["status"] == "без секций — человеку"]
    # Источник с секциями, чьё «пусто» не подтвердилось, — штатный исход: он отложен
    # человеку и снят с плана. «Пробел движка» — только раскадровка, которой нет вовсе.
    parked = [s for s in human if s.get("sectioned")]
    human = [s for s in human if not s.get("sectioned")]
    # Без раскадровки, но уже отложенные (`defer`): с плана они сняты, «останется в плане»
    # про них было бы неправдой.
    shelved = [s for s in human if s.get("deferred")]
    human = [s for s in human if not s.get("deferred")]
    if parked:
        L += ["", "## Отложено человеку — «пусто» не подтверждено", "",
              "Модель сочла эти источники пустыми, но движок или второе мнение с этим не "
              "согласны: данные в тексте, мнения разошлись или критик видел лишь часть. "
              "Отметка «ОТЛОЖЕНО ЧЕЛОВЕКУ» с причиной снимает их с плана; вернутся они в план "
              "при правке файла источника.", ""]
        L += [f"- {s['alias']}: {str(s.get('note', ''))[:160]}" for s in parked]
    if shelved:
        L += ["", "## Без раскадровки — отложено человеку", "",
              "Раскадровки нет, разобрать по абзацам не вышло. Отметка «ОТЛОЖЕНО ЧЕЛОВЕКУ» "
              "снимает источники с плана; вернутся они при правке файла.", ""]
        L += [f"- {s['alias']}: {str(s.get('note', ''))[:160]}" for s in shelved]
    if human:
        L += ["", "## Без раскадровки — пробел движка", "",
              "Раскадровка пуста: длинный текст движок режет по абзацам, короткий — одна "
              "секция. Источник сюда попадать не должен; он останется в плане.", ""]
        L += [f"- {s['alias']}" for s in human]

    L += ["", f"**Оракул:** {'✅ ' if ok else '✗ '}{why}",
          f"Источников в плане: {shown_errors(res['before']['left'])} → "
          f"{shown_errors(res['after']['left'])} · "
          f"ошибок базы: {shown_errors(res['before']['errors'])} → "
          f"{shown_errors(res['after']['errors'])}"]
    if made:
        # Граница работы разбора: он выбирает границы тем и имена, тело переносит движок
        # дословно. Тезис напишет `agent:distill`, связи — `agent:relink`: оба идут в том же
        # маршруте следом. Прежний раздел «Что осталось человеку» звал к доводке и к
        # `kb:verify`, которых нет с тех пор, как тезисы пишет модель.
        L += ["", "## Что дальше", "",
              "Карточки собраны: границы тем и имена выбрал агент, текст источника перенесён "
              "дословно. Тезис напишет `agent:distill`, связи — `agent:relink`; оба идут в "
              "маршруте «Обновить базу» следом."]
    L += adapter_lines(cfg, res)
    if res.get("left"):
        L += ["", f"## Осталось в партии: {res['left']}", "",
              f"Прогон остановился — {res['stopped']}. Запустите `agent:build` ещё раз — "
              "он продолжит со следующих источников плана."]
    if not apply:
        L += ["", "(предпросмотр) В базу ничего не записано. Повторите с `--apply`."]
    return "\n".join(L)


def checkpoint_lines(cp: dict) -> list:
    if cp.get("sha"):
        return [f"Чекпойнт: `{cp['sha'][:8]}` — {cp['why']}"
                + (f", зафиксировано файлов: {cp['committed']}" if cp.get("committed") else ""),
                f"Откат всей работы агента: `git reset --hard {cp['sha'][:8]}`",
                "Работа агента ложится отдельным коммитом поверх чекпойнта — откат снимает "
                "её целиком, вместе с новыми карточками.", ""]
    return [f"⚠️ Чекпойнта нет: {cp.get('why', 'причина неизвестна')}", ""]


def adapter_lines(cfg: dict, res: dict) -> list:
    L = []
    if AG.ADAPTER.get("fallback_why"):
        # Лекарство называет сама причина (она из таблицы `agent_core.CAUSES`); общая подсказка
        # про venv — только неназванной ошибке адаптера.
        cause = AG.cause_of(AG.ADAPTER["fallback_why"])
        L += ["", f"⚠️ Адаптер `{cfg['adapter']}` не сработал ({cause}) — работали на "
              "stdlib-транспорте." + (" Проверьте venv: «Настройка» → «Агент»."
                                      if cause.plain and cause.kind == "adapter_error" else "")]
    if AG.USAGE.get("link_retried"):
        # Обрыв связи — не поломка адаптера: вызовы дождались связи и были повторены, и только.
        L += ["", f"ℹ️ Обрыв связи: {AG.USAGE['link_retried']} вызовов не дошли до шлюза "
              f"({AG.CAUSES.get(AG.USAGE.get('link_retried_kind') or 'other', {}).get('label', '')}) "
              "и были повторены — это не поломка Pydantic AI."]
    degraded = [s for s in res["steps"] if s.get("degraded")]
    if degraded:
        L += ["", f"⚠️ **Частично на резервных моделях**: шагов {len(degraded)}. "
              "Их результат стоит перепроверить глазами — качество резервной модели ниже.",
              *[f"  - {s['alias']}: " + ", ".join(f"№{n} {m}" for n, m in s["backends"])
                for s in degraded]]
    return L


def report(res: dict, cp: dict, apply: bool, use_critic: bool, cfg: dict) -> str:
    ok, why = verdict(res, apply)
    L = [f"# Агент · синонимы — {utc_label()}", "",
         f"Режим: {'запись' if apply else 'предпросмотр'} · критик: "
         f"{'да' if use_critic else 'нет'} · адаптер: {cfg['adapter']}",
         f"Конфликтов в работе: {res['total_conflicts']} · время: {res['seconds']} с"
         + (f" (~{res['seconds'] / len(res['steps']):.0f} с на конфликт)"
            if res["steps"] else ""), ""]
    L += checkpoint_lines(cp)

    L += ["| Синоним | Итог |", "|---|---|"]
    for s in res["steps"]:
        L.append(f"| {s['alias'][:60]} | {s['status']} |")

    clarified = [s for s in res["steps"] if s["status"] in ("уточнено", "уточнил бы")]
    if clarified:
        # Дословно и без обрезки: именно эти формулировки человек и проверяет — по ним
        # видно, разобралась модель в карточках или замаскировала конфликт названием папки.
        L += ["", "## Что предложено — дословно", ""]
        L += [f"- «{s['alias']}» → {s['note']}" for s in clarified]

    L += ["", f"**Оракул:** {'✅ ' if ok else '✗ '}{why}",
          f"Конфликтов по линтеру: {shown_errors(res['before']['conflicts'])} → "
          f"{shown_errors(res['after']['conflicts'])} · "
          f"ошибок базы: {shown_errors(res['before']['errors'])} → "
          f"{shown_errors(res['after']['errors'])}"]
    L += adapter_lines(cfg, res)
    # Эти два раздела жили в `verdict()` — функции, которая возвращает пару «успех,
    # почему» и никакого `L` не имеет. Ветки срабатывают на любом непустом прогоне живой
    # базы (критик что-то отклонил или осталась работа), и прогон падал
    # `UnboundLocalError` уже ПОСЛЕ того, как всё записал в базу: работа сделана, команда
    # объявлена неуспешной, маршрут считает шаг провалившимся.
    rej = [s for s in res["steps"] if s["status"] == "отклонено критиком"]
    if rej:
        L += ["", "## Не записано: критик не согласился", "",
              "Критик проверяет предложение ДО записи — эти конфликты остались как были. "
              "Повторный прогон возьмётся за них заново; если критик отклоняет их и дальше, "
              "разбирайтесь глазами: обычно это дубль, который worker не признал.", ""]
        L += [f"- «{s['alias']}»: {s['note']}" for s in rej]
    if res.get("left"):
        L += ["", f"## Осталось на следующий прогон: {res['left']}", "",
              f"Прогон остановился — {res.get('stopped') or 'дошёл до лимита'}. Это не "
              "ошибка: конфликты независимы, и агент разбирает их по одному. Запустите "
              "`agent:aliases` ещё раз — он продолжит с оставшихся."]
    dup = [s for s in res["steps"] if s["status"] in ("слито", "слил бы")]
    if dup:
        L += ["", "## Слиты как дубли", "",
              "Синоним спорили карточки об одном и том же. Слияние — `kb:dedupe --merge`: "
              "тело проигравшей в разделе «Слияние», синонимы и ссылки перенесены.", ""]
        L += [f"- «{s['alias']}»: {s['note']}" for s in dup]
    if not apply:
        L += ["", "(предпросмотр) В базу ничего не записано. Повторите с `--apply`."]
    return "\n".join(L)


def main() -> int:
    ap = argparse.ArgumentParser(description="Агентский цикл: задача, оракул, журнал")
    ap.add_argument("--task", default="aliases",
                    choices=["aliases", "build", "ask", "distill", "extract",
                             "twins", "tasks", "clashes", "relink", "translit", "make",
                             "golden", "conform", "decide"],
                    help="aliases — разобрать конфликты синонимов; "
                         "build — разобрать партию источников на карточки; "
                         "make — произвести артефакт: обогащение, план с вопросами, "
                         "воркер, критик, Момус; "
                         "tasks — вернуть предмету знание задач Jira, осевших "
                         "отдельными карточками; "
                         "conform — разложить собственную часть машинной карточки по разделам "
                         "шаблона дословным переносом строк; "
                         "ask — ответить на вопрос по базе (ничего не пишет)")
    ap.add_argument("--question", metavar="ТЕКСТ", default="",
                    help="вопрос к базе своими словами (для --task ask)")
    ap.add_argument("--mode", default="generate",
                    choices=["generate", "ask", "evaluate", "review", "meetings",
                             "trusted_meetings"],
                    help="какие карточки брать в контекст (для --task ask)")
    ap.add_argument("--kind", metavar="ТИП", default="",
                    help="тип артефакта из aurora.config.yaml (для --task make)")
    ap.add_argument("--idea", metavar="ТЕКСТ", default="",
                    help="задача своими словами: под что делаем документ")
    ap.add_argument("--session", metavar="ID", default="",
                    help="продолжить производство: сессия в Workspaces/")
    ap.add_argument("--answers", metavar="ТЕКСТ", default="",
                    help="ответы на вопросы планировщика")
    ap.add_argument("--enough", action="store_true",
                    help="хватит расспросов: строить план по тому, что известно")
    ap.add_argument("--context", metavar="ПУТЬ", action="append", default=[],
                    help="файл или папка проекта в контекст задачи (для --task make); "
                         "повторяется. Вложения панель кладёт в .aurora/context/")
    ap.add_argument("--task-field", dest="task_fields", metavar="ПОЛЕ=ЗНАЧЕНИЕ", action="append", default=[],
                    help="свойство задачи нового документа (для --task make), в блок task: шапки: project, type, "
                         "assignee, labels, components, epic; повторяется")
    ap.add_argument("--doc", metavar="ИМЯ", default="",
                    help="имя поставляемого документа (для --deliverable)")
    ap.add_argument("--version", metavar="ВЕРСИЯ", default="",
                    help="версия поставляемого документа (для --deliverable)")
    ap.add_argument("--deliverable", action="store_true",
                    help="собрать поставляемый документ в Deliverables/work/<doc>_v<version>.md")
    ap.add_argument("--source", metavar="ФАЙЛ|Q-NNN", default="",
                    help="источник решения (для --task decide): файл проекта или вопрос Q-NNN")
    ap.add_argument("--topic", metavar="ТЕКСТ", default="",
                    help="тема решения своими словами (для --task decide; необязательно)")
    ap.add_argument("--owner", metavar="@ИМЯ", default="",
                    help="кто ведёт запись о решении (для --task decide; человек, по умолчанию git user.name)")
    ap.add_argument("--affects", metavar="КАРТОЧКА", action="append", default=[],
                    help="карточка базы, которой касается решение (для --task decide; повторяется)")
    ap.add_argument("--from", dest="from_ids", metavar="ID", action="append", default=[],
                    help="с чем связан артефакт (для --task make), в шапку паспорта: REQ-042 — реализует, "
                         "AC-… — покрывает, SPEC-012 / US-… / ART-… — родитель; повторяется")
    ap.add_argument("--thread", metavar="ID", default="",
                    help="продолжить разговор: уточняющий вопрос с контекстом прошлых "
                         "ответов (id — имя файла в meta/ask/ без .md)")
    ap.add_argument("--threads", action="store_true",
                    help="перечислить разговоры проекта и выйти")
    ap.add_argument("--no-journal", action="store_true",
                    help="не записывать вопрос и ответ в журнал разговоров")
    ap.add_argument("--backend", type=int, default=0, metavar="N",
                    help="спросить конкретный бэкенд из списка (для --task ask): "
                         "1 — основной, дальше по порядку настройки")
    ap.add_argument("--role", default="", metavar="РОЛЬ",
                    help="ответить ролью из раздела «Модели» (для --task ask; по умолчанию worker)")
    ap.add_argument("--model", default="", metavar="ПРОВАЙДЕР/МОДЕЛЬ",
                    help="ответить ровно этой моделью провайдера, без запасных (для --task ask)")
    ap.add_argument("--pipeline", action="store_true",
                    help="Спросить через план, делегирование, роли и манифест (для --task ask)")
    ap.add_argument("--resume", action="store_true",
                    help="продолжить прерванный пайплайн по plan.json и manifest.json "
                         "(для --task ask --pipeline; передайте сохранённый id в --thread)")
    ap.add_argument("--emit-events", action="store_true",
                    help="печатать ASK_EVENT/MAKE_EVENT JSON-строки для панели "
                         "(для --task ask --pipeline и --task make)")
    ap.add_argument("--keep-questions", type=int, default=0, metavar="N",
                    help="сколько вопросов пайплайна хранить (по умолчанию 50)")
    ap.add_argument("--no-semantic", action="store_true",
                    help="не обогащать вопрос семантическим индексом проекта: "
                         "гибридный поиск заменить только словами (для --task ask)")
    rerank = ap.add_mutually_exclusive_group()
    rerank.add_argument("--rerank", action="store_true",
                        help="переставить верх поиска реранкером на этот вопрос "
                             "(смешивание 70/30, для --task ask)")
    rerank.add_argument("--no-rerank", action="store_true",
                        help="не звать реранкер на этот вопрос, даже если он включён "
                             "в настройке моделей (для --task ask)")
    ap.add_argument("--raptor", action="store_true",
                    help="для общего вопроса добавить обзор базы (дерево RAPTOR) "
                         "к обычному поиску (для --task ask)")
    ap.add_argument("--defer-refresh", action="store_true",
                    help="тезисы: дописанные карточки с прежним тезисом ждут конца цикла "
                         "маршрута — внутри цикла пишутся только новые")
    ap.add_argument("--recheck", action="store_true",
                    help="тезисы: перепроверить Момусом карточки с пометкой unsupported и "
                         "записать, какие утверждения без опоры (meta/unsupported.md); "
                         "тезис не переписывается")
    ap.add_argument("--no-momus", action="store_true",
                    help="не проверять ответ второй моделью (быстрее, но никем не сверено)")
    ap.add_argument("--apply", action="store_true", help="записывать в базу (иначе предпросмотр)")
    ap.add_argument("--critic", action="store_true",
                    help="проверять решение второй моделью до записи (для прода — обязательно)")
    ap.add_argument("--critic-new", action="store_true",
                    help="проверять второй моделью только НОВЫЕ карточки: дописывание в "
                         "существующую карточку проверяет арифметика. Обновление зрелой "
                         "базы не платит вторым вызовом на каждый источник")
    ap.add_argument("--limit", type=int, default=0, metavar="N",
                    help="взять только первые N конфликтов/источников (для пробы)")
    ap.add_argument("--partition", type=int, default=0, metavar="N",
                    help="разбирать только партию N (по умолчанию — по плану подряд)")
    ap.add_argument("--until-done", action="store_true",
                    help="работать заходами, пока работа не кончится: для build — пока "
                         "не кончатся источники (первичная сборка: часы, можно на ночь), "
                         "для relink — пока не свяжутся все тезисы, для distill — пока "
                         "у всех карточек не будет тезиса, для extract — осмотреть всю "
                         "очередь в окне --hours, а не в бюджете шага, для conform — пока "
                         "не будет разобрана вся очередь раскладки")
    ap.add_argument("--hours", type=float, default=12.0, metavar="Ч",
                    help="потолок времени для --until-done (по умолчанию 12)")
    ap.add_argument("--no-checkpoint", action="store_true",
                    help="не делать git-коммит перед прогоном (откат станет ручным)")
    a = ap.parse_args()
    # Имя прогона — тревоге «мимо Pydantic AI» и журналу сбоев: где именно это случилось.
    AG.RUN_TASK["name"] = f"agent:{a.task}" + (" --recheck" if getattr(a, "recheck", False) else "")

    cwd = os.getcwd()
    if not os.path.isdir(os.path.join(cwd, "AuroraKnowledgeDB")):
        print("agent_runner: нет AuroraKnowledgeDB/ — запускайте из корня проекта",
              file=sys.stderr)
        return 1
    # Имя и версия поставляемого документа проверяются до любого вызова модели: ошибка в них — отказ
    # вызова, а не половина сессии в Workspaces. Продолжение берёт их из сессии.
    make_doc, make_version = "", ""
    if a.task == "make":
        make_doc, make_version, why = deliverable_args(a, cwd)
        if why:
            print(f"agent_runner: {why}", file=sys.stderr)
            return 1
    # Два пишущих прогона в одну базу — это потерянные отметки «разобрано» и двойники
    # карточек. Замок только на запись: читающие задачи (`ask`, списки) не мешают никому.
    if a.apply:
        got, busy = writing_lock(cwd, a.task)
        if not got:
            print(f"agent_runner: {busy}.\n"
                  "   Два пишущих прогона в одну базу теряют отметки «разобрано» и заводят\n"
                  "   двойники. Дождитесь конца или остановите тот прогон.", file=sys.stderr)
            return 2
    # Список разговоров — чтение файлов проекта: ни модели, ни настроенного агента для
    # него не нужно, и требовать их значило бы прятать историю за настройкой шлюза.
    if a.threads:
        print(f"# Разговоры с базой — {local_now():%Y-%m-%d}\n")
        rows = threads(cwd)
        if not rows:
            print("Разговоров пока нет. Первый появится после `agent:ask`.")
            return 0
        print("| Разговор | Вопросов | Последний | Файл |")
        print("|---|---|---|---|")
        for t in rows:
            print(f"| {t['title']} | {t['turns']} | {t['last']} | `{t['path']}` |")
        return 0

    cfg = AG.config()
    if not cfg["backends"]:
        print("agent_runner: агент не настроен — панель «Настройка» → «Агент», "
              "проверка: agent:ping", file=sys.stderr)
        return 1

    if a.apply and a.task in CARD_WRITING_TASKS:
        broken = registry_gate(cwd)
        if broken:
            print(f"agent_runner: {broken}", file=sys.stderr)
            return 2

    if a.task == "make":
        if not a.session and not (a.kind and a.idea):
            print("agent_runner: нужен --kind ТИП и --idea «задача», либо --session ID",
                  file=sys.stderr)
            return 1
        links, bad = parse_from(a.from_ids)
        if bad:
            print(f"agent_runner: {bad}", file=sys.stderr)
            return 1
        task, bad = parse_task_fields(a.task_fields)
        if bad:
            print(f"agent_runner: {bad}", file=sys.stderr)
            return 1
        res = run_make(cfg, cwd, a.kind, a.idea, a.session, a.answers, a.enough,
                       momus=not a.no_momus, context=a.context, links=links,
                       emit=(lambda ev: print("MAKE_EVENT " + json.dumps(
                           ev, ensure_ascii=False), flush=True)) if a.emit_events else None,
                       task=task, doc=make_doc, version=make_version,
                       deliverable=bool(a.deliverable))
        if not res["ok"]:
            if res.get("path") or res.get("state"):
                print(report_make(res))
            else:
                print(f"# Артефакт не сделан\n\n{res.get('why', '')}")
            return 2
        print(report_make(res))
        return 0

    if a.task == "decide":
        # Черновик решения: одна новая карточка со статусом proposed (с --apply), без чекпойнта и оракула —
        # правок существующих карточек нет, отказ шаблона не оставляет следов, кроме пропущенного номера.
        res = run_decide(cfg, cwd, a.source, a.topic, a.owner, a.affects, a.apply)
        print(report_decide(res, a.apply))
        return 0 if res["ok"] else 2

    if a.task == "ask":
        # Вопрос не правит базу: ни чекпойнта, ни коммита, ни правки карточек. Пишется
        # только журнал разговоров — он и есть общая память команды.
        if not a.question:
            print("agent_runner: нужен --question «текст вопроса»", file=sys.stderr)
            return 1
        if a.resume and not (a.pipeline and a.thread):
            print("agent_runner: для --resume нужны --pipeline и --thread с id сохранённого вопроса",
                  file=sys.stderr)
            return 1
        path = thread_path(cwd, a.thread or f"{utc_slug('%Y-%m-%d_%H%M')}-{slug(a.question)}")
        history = read_thread(path) if a.thread else []
        if a.thread and not history and not a.resume:
            print(f"agent_runner: разговора «{a.thread}» нет — уточнять нечего. "
                  "Список: --task ask --threads", file=sys.stderr)
            return 1
        role = a.role or "worker"
        try:
            cfg = ask_cfg(cfg, role, a.backend, a.model, explicit_role=bool(a.role))
        except ValueError as e:
            print(f"agent_runner: {e}", file=sys.stderr)
            return 1
        # Выбор в форме «Спросить» сильнее настройки кита: человек решает
        # качество/скорость на один вопрос, не меняя файл моделей.
        if a.rerank or a.no_rerank:
            cfg = {**cfg, "rerank": {**(cfg.get("rerank") or {}),
                                     "enabled": bool(a.rerank),
                                     "blend": 0.3 if a.rerank else 0.0}}
        if a.pipeline:
            import ask_pipeline as AP
            import ask_state as AS
            state_id = a.thread or path.stem
            state = AS.AskState(cwd, state_id, a.question,
                                keep=a.keep_questions or 0)
            if a.resume and a.thread != state.id:
                print("agent_runner: --thread должен точно совпадать с id сохранённого вопроса",
                      file=sys.stderr)
                return 1
            journal = thread_path(cwd, state.id)
            pipeline_history = read_thread(journal) if a.thread else []

            def emit(event):
                if a.emit_events:
                    print("ASK_EVENT " + json.dumps(event, ensure_ascii=False), flush=True)

            res = AP.run(cfg, cwd, a.question, call=AG.call_role,
                         mode=a.mode, max_cards=a.limit or 40,
                         history=turns_as_messages(pipeline_history), thread_id=state.id,
                         keep=a.keep_questions or 0, momus=not a.no_momus,
                         emit=emit, resume=a.resume, state=state,
                         enrich=not a.no_semantic, raptor=a.raptor)
            print(report_pipeline(res, a.question))
            if res.get("ok") and not a.no_journal:
                metrics = res.get("metrics") or {}
                note = (f"пайплайн · шагов {len(res.get('steps') or [])} · "
                        f"{metrics.get('total_seconds', res.get('seconds', 0))} с")
                p = append_turn(journal, a.question, res.get("answer") or "",
                                note, res.get("mode", a.mode))
                print(f"\nРазговор: `{p.relative_to(cwd)}` "
                      f"(вопросов в нём: {len(pipeline_history) + 1})")
            return 0 if res.get("ok") else 1
        res = run_ask(cfg, cwd, a.question, a.mode, a.limit or 40, history=history,
                      momus=not a.no_momus, role=role, raptor=a.raptor)
        text = report_ask(res, a.question, cfg)
        print(text)
        if res["ok"] and not a.no_journal:
            mo = res.get("momus") or {}
            # Не `verdict`: так зовётся функция-оракул этого же модуля, и присваивание
            # здесь делало имя локальным на ВСЮ main() — вызов оракула в её конце падал
            # `UnboundLocalError` уже после того, как прогон записал результат в базу.
            momus_note = ("" if not mo else
                          " · Момус: чисто" if mo.get("clean") else
                          f" · Момус: без опоры {mo['unsupported']}" if mo.get("ok") else
                          " · Момус не проверил")
            note = (f"модель {res['model']} · карточек в контексте "
                    f"{res.get('total') or len(res['cards'])} · {res['seconds']} с{momus_note}")
            p = append_turn(path, a.question, res["answer"], note, a.mode)
            print(f"\nРазговор: `{p.relative_to(cwd)}` (вопросов в нём: {len(history) + 1})")
            print("Уточнить, не теряя контекст: `agent:ask --thread " + p.stem + "`")
        return 0 if res["ok"] else 1

    t_start = time.time()
    AG.TIMING.reset()
    if a.task == "build" and not a.partition and build_left(cwd)[0] == 0:
        # Пустой план — холостой шаг: ни чекпойнта, ни оракула (линтер всей базы до и
        # после), ни журнала с коммитом. Раньше такой разбор стоил ~100 с и два коммита
        # на КАЖДЫЙ оборот маршрута (PRJ-A 22.09.2026). Строку плана печатаем: по ней цикл
        # маршрута считает, сколько источников осталось.
        print("Источников в плане: 0 → 0 · разбирать нечего")
        return 0
    if a.task == "aliases" and not read_conflicts(cwd):
        # Разводить нечего — шаг холостой, как разбор с пустым планом: ни чекпойнта, ни
        # оракула. Оракул дважды гоняет линтер всей базы, и холостые синонимы стоили
        # маршруту 40 с на каждом прогоне (PRJ-B 24.09.2026) — при проверке конфликтов
        # за секунду.
        print("Конфликтов синонимов: 0 · разводить нечего")
        return 0
    cp = checkpoint(cwd, f"agent:{a.task}", a.apply and not a.no_checkpoint)
    before = tree_fingerprint(cwd)
    import run_summary as RS
    head0 = RS.git_head(cwd)       # изменения базы за прогон считаются от этой точки
    steps_all: list = []           # шаги всех партий: у петель res — только последняя
    if a.apply and not a.no_checkpoint and (not cp["ok"] or cp.get("index_warning")):
        # Отказ git (замок, хук) — той же строкой и записью в журнал сбоев, что в циклах: подсказки про индекс и флаги
        # иначе не доходят до первой остановки.
        why = checkpoint_stop_line(cwd, cp) if cp.get("kind") else cp["why"]
        print(f"agent_runner: {why}. Записывать без отката нельзя — "
              "закоммитьте работу или запустите без --apply.", file=sys.stderr)
        return 1
    if a.apply:
        arm_stop(cwd, a.task, not a.no_checkpoint)

    cp_stopped = False            # цикл остановил отказ чекпойнта: Cron и боты видят это по коду возврата
    relink_loop = (0, 0)          # заходов и связей за прогон: пусто — петли не было
    conform_loop = (0, 0)         # заходов и разложенных карточек за прогон: пусто — петли не было
    distill_loop = 0              # заходов переосмысления: 0 — петли не было
    if a.task == "build" and a.until_done:
        # Первичная сборка: три года проекта — это полторы тысячи источников, а партия
        # агента ограничена нарочно (обозримый прогон, обозримый откат). Девяносто
        # нажатий кнопки — не работа человека, поэтому здесь партии идут подряд сами.
        # Каждая по-прежнему со своим чекпойнтом и своим коммитом: откатывается любая.
        deadline = time.time() + a.hours * 3600
        batch, texts, waits = 0, [], 0
        while True:
            batch += 1
            left_before, done_before = build_left(cwd)
            say(f"\n=== партия {batch} · осталось источников: {left_before} · "
                f"до конца окна {human_time(max(0, deadline - time.time()))}")
            res = run_build(cfg, cwd, a.apply, a.critic or a.critic_new, a.limit,
                            a.partition, critic_new=a.critic_new)
            steps_all += res.get("steps", [])
            texts.append(report_build(res, cp, a.apply, a.critic or a.critic_new, cfg))
            if a.apply and not _publish_result(cwd, "agent:build",
                                               f"партия {batch}: " + verdict_build(res, True)[1][:100],
                                               not a.no_checkpoint):
                return 1
            left_after, done_after = build_left(cwd)
            if not left_after:
                say(f"\n=== план разобран целиком: партий {batch}")
                break
            # Мерить прогресс по «осталось» нельзя: источник без структуры агент
            # откладывает человеку, счётчик не двигается — и ночной прогон вставал на
            # первой же такой пачке, разобрав четырнадцать карточек из тысячи трёхсот.
            # Двигаемся мы или нет, показывает число ПРОЙДЕННЫХ источников: пока агент
            # берёт следующие, работа идёт, даже если часть уходит человеку.
            if done_after <= done_before:
                # Связь отвалилась — ждём и продолжаем с того же места, как докачка файла.
                # Останавливать ночной прогон из-за VPN значит терять ночь целиком.
                if looks_offline(res) and (waits < OFFLINE_TRIES or AG.persist_mode()) \
                    and time.time() < deadline:
                    waits += 1
                    say(f"\n=== связь потеряна (попытка {waits}"
                    + ("" if AG.persist_mode() else f" из {OFFLINE_TRIES}") + "): "
                        f"жду {OFFLINE_WAIT // 60} мин и продолжаю с того же источника. "
                        f"Разобрано к этому моменту: {done_after}")
                    if not wait_for_link(deadline, waits):
                        time.sleep(OFFLINE_WAIT)
                    continue
                say(f"\n=== партия {batch} не прошла ни одного источника "
                    f"(пройдено {done_after})"
                    + (f", связь не вернулась за {waits * OFFLINE_WAIT // 60} мин"
                       if waits else "") + ": останавливаюсь, разбираться человеку")
                break
            waits = 0            # партия прошла — счётчик ожиданий обнуляется
            if time.time() > deadline:
                say(f"\n=== окно {a.hours} ч закрылось: партий {batch}, "
                    f"осталось источников {left_after}")
                break
            if a.apply and not a.no_checkpoint:
                cp = checkpoint(cwd, "agent:build", True)
                if not cp["ok"] or cp.get("index_warning"):
                    say("\n=== " + checkpoint_stop_line(cwd, cp))
                    cp_stopped = True
                    break
        text = "\n\n---\n\n".join(texts[-3:])      # в журнал — последние партии
    elif a.task == "distill" and a.recheck:
        res = recheck_unsupported(cfg, cwd, a.apply, a.limit)
        text = report_recheck(res, a.apply)
        print(text)
        # Итог — тем же составителем, что у остальных задач: без него сбои перепроверки
        # не доходили до итога маршрута, и «Починить» выглядела чистой.
        ended = time.time()
        timing = timing_summary(t_start, ended)
        summ = RS.from_agent(res["steps"], AG.USAGE, ended - t_start, None, timing=timing)
        print("\n" + "\n".join(RS.render(summ, "Итог прогона agent:distill --recheck")
                               + fails_line(cwd)))
        print(RS.emit(summ))
        run_id = run_id_for("distill --recheck")
        log_usage(cwd, "distill --recheck", summ, t_start, ended - t_start, run_id=run_id)
        log_timing(cwd, "distill --recheck", run_id, timing,
                   timing.get("services"))
        if a.apply and not _publish_result(cwd, "agent:distill", f"перепроверка без опоры: чисто {res['clean']}, "
                                           f"без опоры {res['flagged']}", not a.no_checkpoint, report=True):
            return 1
        return 1 if res["failed"] else 0
    elif a.task == "distill" and a.until_done and a.apply:
        # Очередь тезисов — заходами до конца, а не по пятнадцать карточек за оборот
        # маршрута. Живой случай, PRJ-A 21.09.2026: 576 карточек без тезиса, по
        # пятнадцать за оборот в семнадцать минут — десять часов «Обновить базу».
        tried: set = set()
        end = time.time() + a.hours * 3600
        every = distill_every(cfg)

        def distill_step():
            # Заход — вся оставшаяся очередь в оставшемся окне; следующий заход бывает
            # только после обрыва связи. Фиксация — по ходу, каждые `every` тезисов.
            r = run_distill(cfg, cwd, True, a.limit, momus=not a.no_momus, skip=tried,
                            defer_refresh=a.defer_refresh,
                            window_s=max(60.0, end - time.time()),
                            commit=lambda n: _publish_result(
                                cwd, "agent:distill", f"тезисов по ходу прохода: {n}",
                                not a.no_checkpoint),
                            commit_every=every)
            # Не вышедшее по содержанию в этом прогоне больше не берём; упавшее по
            # связи — берём снова, когда связь вернётся.
            for path, st in zip(r["tried"], r["steps"]):
                if not (st["status"] == "сбой" and looks_offline({"steps": [st]})):
                    tried.add(path)
            return r

        loop = until_done(cwd, a, "distill", distill_step,
                          lambda r: report_distill(r, True),
                          lambda r: "тезисов: " + str(sum(1 for s in r["steps"]
                                                          if s["status"] == "переписана"))
                          + "".join(f" · оставлено без изменений: {k}" for k in
                                    [sum(1 for s in r["steps"] if s["status"] == "без изменений")]
                                    if k),
                          lambda r: sum(1 for s in r["steps"] if s["status"] != "сбой"),
                          remaining=lambda: len(distill_queue(cfg, cwd, a.defer_refresh)))
        if loop["stopped"] == "commit_result":
            return 1
        steps_all += [s for r in loop["results"] for s in r["steps"]]
        # Отчёт — за весь прогон, остаток — настоящий: не вышедшие карточки остались
        # в очереди, и маршрут должен о них знать.
        res = {"steps": list(steps_all),
               "unsupported": sum(r["unsupported"] for r in loop["results"]),
               # Внутри цикла отложенные карточки остатком не считаются: их перепишет шаг
               # после цикла, а цикл маршрута по «осталось» решает, есть ли у него работа.
               "left": len(distill_queue(cfg, cwd, a.defer_refresh)),
               "seconds": round(sum(r["seconds"] for r in loop["results"]), 1)}
        distill_loop = loop["batches"]
        cp_stopped = bool(loop["stopped"])
        text = report_distill(res, True)
    elif a.task == "distill":
        if a.until_done and not a.apply:
            print("agent_runner: --until-done без --apply зациклится: предпросмотр не "
                  "пишет тезисов, и очередь не убывает. Делаю один заход.",
                  file=sys.stderr)
        res = run_distill(cfg, cwd, a.apply, a.limit, momus=not a.no_momus,
                          defer_refresh=a.defer_refresh)
        text = report_distill(res, a.apply)
    elif a.task == "translit":
        res = run_translit(cfg, cwd, a.apply, a.limit)
        text = report_translit(res, a.apply)
    elif a.task == "extract":
        res = run_extract(cfg, cwd, a.apply, a.limit,
                          window_min=a.hours * 60 if a.until_done else 0)
        text = report_extract(res, a.apply)
    elif a.task == "twins":
        res = run_twins(cfg, cwd, a.apply, a.limit)
        text = report_twins(res, a.apply)
    elif a.task == "golden":
        res = run_golden(cfg, cwd, a.apply, a.limit)
        text = report_golden(res, a.apply)
    elif a.task == "tasks":
        res = run_tasks(cfg, cwd, a.apply, a.limit)
        text = report_tasks(res, a.apply)
    elif a.task == "clashes":
        res = run_clashes(cfg, cwd, a.limit)
        text = report_clashes(res)
    elif a.task == "relink" and a.until_done and a.apply:
        # Связывание идёт заходами по бюджету: четыреста карточек за двадцать минут не
        # обойти. Заходы обязан гонять движок. Внешняя петля в шелле, написанная для
        # живого прогона, спрашивала остаток отдельным запуском без --apply — и каждый
        # такой запуск честно гонял модель по всей очереди двадцать минут впустую,
        # ничего не записывая. Половина ночи ушла в мусор. Очередь же считается обходом
        # файлов и стоит даром — поэтому здесь она пересчитывается сама, между заходами.
        rejected: set = set()

        def relink_step():
            # Отброшенную в этом прогоне следующий заход не берёт: второй отказ подряд на
            # той же модели почти гарантирован, а вызов с рассуждением стоит минуты.
            r = run_relink(cfg, cwd, True, a.limit, skip=rejected)
            rejected.update(r["rejected"])
            return r

        loop = until_done(cwd, a, "relink", relink_step,
                          lambda r: report_relink(r, True),
                          lambda r: f"связей поставлено: {r['added']}",
                          lambda r: r["cards"] - r["left"])
        if loop["stopped"] == "commit_result":
            return 1
        res = loop["res"]
        steps_all += [s for r in loop["results"] for s in r.get("steps", [])]
        relink_loop = (loop["batches"], sum(r["added"] for r in loop["results"]))
        cp_stopped = bool(loop["stopped"])
        text = "\n\n---\n\n".join(loop["texts"][-3:])
    elif a.task == "relink":
        if a.until_done and not a.apply:
            print("agent_runner: --until-done без --apply зациклится: предпросмотр не "
                  "ставит отметок, и очередь не убывает. Делаю один заход.",
                  file=sys.stderr)
        res = run_relink(cfg, cwd, a.apply, a.limit)
        text = report_relink(res, a.apply)
    elif a.task == "conform" and a.until_done and a.apply:
        # Очередь раскладки идёт заходами до конца окна, как связывание: отброшенную в этом прогоне карточку следующий
        # заход не берёт (её память — `conform_parked.json`), сбой шлюза карточку в очереди оставляет.
        conform_rejected: set = set()

        def conform_step():
            r = run_conform(cfg, cwd, True, a.limit, skip=conform_rejected)
            conform_rejected.update(r["rejected"])
            return r

        loop = until_done(cwd, a, "conform", conform_step,
                          lambda r: report_conform(r, True),
                          lambda r: f"карточек разложено: {r['made']}",
                          lambda r: r["cards"] - r["left"],
                          remaining=lambda: len(conform_queue(cwd)))
        if loop["stopped"] == "commit_result":
            return 1
        res = loop["res"]
        steps_all += [s for r in loop["results"] for s in r.get("steps", [])]
        conform_loop = (loop["batches"], sum(r["made"] for r in loop["results"]))
        cp_stopped = bool(loop["stopped"])
        text = "\n\n---\n\n".join(loop["texts"][-3:])
    elif a.task == "conform":
        if a.until_done and not a.apply:
            print("agent_runner: --until-done без --apply зациклится: предпросмотр ничего не записывает, и очередь не "
                  "убывает. Делаю один заход.", file=sys.stderr)
        res = run_conform(cfg, cwd, a.apply, a.limit)
        text = report_conform(res, a.apply)
    elif a.task == "build":
        res = run_build(cfg, cwd, a.apply, a.critic or a.critic_new, a.limit,
                        a.partition, critic_new=a.critic_new)
        text = report_build(res, cp, a.apply, a.critic or a.critic_new, cfg)
    else:
        res = run_aliases(cfg, cwd, a.apply, a.critic, a.limit)
        text = report(res, cp, a.apply, a.critic, cfg)
    print(text)

    # Итог прогона — один составитель на движок (`run_summary`): тот же складывает итог
    # маршрута в панели. Машинную строку панель читает и человеку не показывает.
    ended = time.time()
    timing = timing_summary(t_start, ended)
    summ = RS.from_agent(steps_all or res.get("steps", []), AG.USAGE, ended - t_start,
                         RS.kb_delta(cwd, head0) if a.apply else None, timing=timing)
    summary_lines = RS.render(summ, f"Итог прогона agent:{a.task}") + fails_line(cwd)
    print("\n" + "\n".join(summary_lines))
    print(RS.emit(summ))
    run_id = run_id_for(a.task)
    log_usage(cwd, a.task, summ, t_start, ended - t_start, run_id=run_id)
    log_timing(cwd, a.task, run_id, timing, timing.get("services"))
    text += "\n\n" + "\n".join(summary_lines)

    runs = Path(cwd) / RUNS_DIR
    runs.mkdir(parents=True, exist_ok=True)
    stamp = utc_slug("%Y-%m-%d_%H%M")
    # Предпросмотр журнал получает всегда: ради него его и запускают. Молчим только о
    # прогоне в записи, который ничего не изменил, — рассказывать о нём нечего.
    if a.apply and tree_fingerprint(cwd) == before:
        empty_log = note_empty_run(runs, stamp, a.task, cwd)
        print(f"\nРаботы не нашлось — отмечено в {empty_log.relative_to(cwd).as_posix()}")
    else:
        journal = write_run_journal(cwd, runs, stamp, a.task, text)
        print(f"\nЖурнал прогона: {journal.relative_to(cwd).as_posix()}")
        if dropped := prune_runs(runs, a.task):
            print(f"Журналов старше последних {KEEP_RUNS} удалено: {dropped}")

    if a.task == "relink":
        # Заходы петли коммитятся по одному, поэтому здесь остаётся только журнал. Брать
        # для него заголовок последнего захода — врать: в коммите нет ни одной из тех
        # связей, он про весь прогон. Одиночный прогон говорит о себе как раньше.
        head = (f"журнал прогона: заходов {relink_loop[0]}, "
                f"связей поставлено: {relink_loop[1]}" if relink_loop[0]
                else f"связей поставлено: {res['added']}")
        if (a.apply and (relink_loop[0] or res["added"])
                and not _publish_result(cwd, "agent:relink", head, not a.no_checkpoint, report=True)):
            return 1
        return 1 if cp_stopped else 0
    if a.task == "conform":
        # Отброшенные карточки — не провал прогона: они в остатке `kb:conform`. Код 1 — только если остановил чекпойнт
        # или легли шлюзы (очередь не пройдена).
        made = conform_loop[1] if conform_loop[0] else res["made"]
        head = (f"журнал прогона: заходов {conform_loop[0]}, карточек разложено: {made}" if conform_loop[0]
                else f"карточек разложено: {made}")
        if a.apply and made and not _publish_result(cwd, "agent:conform", head, not a.no_checkpoint, report=True):
            return 1
        return 1 if cp_stopped or res.get("gateways_down") else 0
    if a.task == "clashes":
        return 0          # находки — не провал: их разбирает человек
    if a.task == "tasks":
        if (a.apply and (res["moved"] or res["renamed"])
                and not _publish_result(cwd, "agent:tasks", f"знание задач возвращено предмету: {res['moved']}, "
                                        f"переименовано: {res['renamed']}", not a.no_checkpoint, report=True)):
            return 1
        return 0
    if a.task == "golden":
        if (a.apply and (res["moved"] or res["remapped"])
                and not _publish_result(cwd, "agent:golden", f"эталон: по имени {res['moved']}, моделью {res['remapped']}",
                                        not a.no_checkpoint, report=True)):
            return 1
        return 0 if not res.get("failed") else 2
    if a.task == "twins":
        if (a.apply and res["merged"]
                and not _publish_result(cwd, "agent:twins", f"слито групп: {res['merged']}",
                                        not a.no_checkpoint, report=True)):
            return 1
        return 0
    if a.task == "extract":
        # Ничего не вынести — не провал: большинство карточек говорят ровно о своём
        # объекте, и пустой прогон здесь нормален.
        if (a.apply and res["made"]
                and not _publish_result(cwd, "agent:extract", f"вынесено определений: {res['made']}",
                                        not a.no_checkpoint, report=True)):
            return 1
        return 0
    if a.task == "translit":
        # Свой вердикт: общий оракул считает разобранные КОНФЛИКТЫ, а здесь работа —
        # переводы имён. Ноль переводов не провал: латинских имён может не остаться или
        # все они окажутся английскими словами, которые переводить нечего.
        if (a.apply and res["translated"]
                and not _publish_result(cwd, "agent:translit", f"имён переведено: {res['translated']}",
                                        not a.no_checkpoint, report=True)):
            return 1
        broken = sum(1 for s in res["steps"] if s["status"] == "сбой")
        return 1 if broken else 0
    if a.task == "distill":
        # Свой вердикт: успех — переписанные карточки, находка — утверждения без опоры.
        made = sum(1 for s in res["steps"] if s["status"] == "переписана")
        if a.apply:
            head = (f"журнал прогона: заходов {distill_loop}, тезисов: {made}, "
                    f"без опоры: {res['unsupported']}" if distill_loop
                    else f"тезисов: {made}, без опоры: {res['unsupported']}")
            if not _publish_result(cwd, "agent:distill", head, not a.no_checkpoint, report=True):
                return 1
        # Код 1 — только сбой. «Работы не нашлось» — успех, а утверждения без опоры записаны
        # в `meta/unsupported.md` и перепроверяются `--recheck`: до 1.146.0 и то и другое
        # давало код 1, и каждый оборот маршрута PRJ-C красил шаг упавшим (4 из 4).
        failed = sum(1 for s in res["steps"] if s["status"] == "сбой")
        return 1 if failed or cp_stopped else 0
    # Сборка со своей петлёй коммитит каждую партию сама — итоговый коммит был бы вторым.
    self_looped = a.until_done and a.task == "build"
    if a.apply and not self_looped:
        ok, why = (verdict_build if a.task == "build" else verdict)(res, True)
        if not _publish_result(cwd, f"agent:{a.task}", why[:120], not a.no_checkpoint, report=True):
            return 1
    ok = (verdict_build if a.task == "build" else verdict)(res, a.apply)[0]
    return 0 if ok and not cp_stopped else 1


def _net_exit(rc: int) -> int:
    """Шаг кончился, а последний вызов модели отказал из-за недоступной связи (`AG.NET_BLOCKED`): последней строкой — метка
    `AURORA-NET`, по которой маршрут и расписание применят политику прогона, и код не ноль (очередь не доделана)."""
    row = AG.NET_BLOCKED.get("row")
    if not row:
        return rc
    try:
        import conn_gate
        sys.stdout.write(conn_gate.net_marker([row]) + "\n")       # одна запись: строки потоков не перемешиваются
        sys.stdout.flush()
    except Exception:                                          # noqa: BLE001 — метка — подсказка: выход не должен упасть
        return rc
    return rc or 2


def guarded_main(entry=None) -> int:
    """`main()` с последним рубежом: исключение, не пойманное на единице работы, не должно
    оставлять сделанное без коммита агента (иначе следующий чекпойнт запишет его на человека),
    а замок базы снимается всегда."""
    try:
        return _net_exit((entry or main)())
    except CommandDead as e:
        # Команда-читатель не отработала (срок, запуск): говорим причину прямо — без трассировки,
        # она не про дефект кода, — и фиксируем сделанное. Код 1: «пусто» о таком прогоне не скажешь.
        _say_safe(f"agent_runner: {e}", sys.stderr)
        AG.record_failure(AG.RUN_TASK.get("name") or "agent_runner", str(e)[:300], stage="команда")
        try:
            done = commit_partial("команда не отработала: " + str(e)[:80])
            _say_safe("Результат агента: " + str(done.get("why"))
                      + (f" ({done['sha'][:8]})" if done.get("sha") else ""))
        except Exception:                                   # noqa: BLE001
            pass
        return 1
    except Exception as e:                                  # noqa: BLE001 — последний рубеж
        import traceback
        _say_safe(traceback.format_exc(), sys.stderr)
        AG.record_failure(AG.RUN_TASK.get("name") or "agent_runner",
                          f"{type(e).__name__}: {e}"[:300], stage="исключение",
                          traceback=traceback.format_exc()[-4000:])
        try:
            done = commit_partial(f"оборвано исключением {type(e).__name__}")
            _say_safe("Результат агента: " + str(done.get("why"))
                      + (f" ({done['sha'][:8]})" if done.get("sha") else ""))
        except Exception:                                   # noqa: BLE001
            pass
        return 1
    finally:
        # Замок снимаем всегда: прогон, упавший на отчёте, не должен запирать базу.
        release_lock(os.getcwd())


if __name__ == "__main__":
    install_stop_handlers()
    sys.exit(guarded_main())

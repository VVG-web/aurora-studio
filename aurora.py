#!/usr/bin/env python3
"""aurora.py — единая точка входа фреймворка Aurora.

Развёртывание и обновление (из клона этого репозитория):

  python3 aurora.py new <target>      развернуть Aurora в новый/существующий проект
                                      (scaffold + интерактивная настройка)
  python3 aurora.py setup <target>    только (пере)настройка проекта
  python3 aurora.py cockpit           панель управления в браузере (все проекты машины)
  python3 aurora.py route <target> <маршрут>  маршрут панели из терминала (update, fix, …;
                                      без --apply — как «Посмотреть»)
  python3 aurora.py update <target>   обновить движок в проекте до версии kit
                                      (dry-run; запись — с --apply)

Обслуживание проекта (то же самое можно запускать изнутри проекта из .aurora/scripts/):

  python3 aurora.py list <target>     справочник команд: что есть, чем исполняется
  python3 aurora.py doctor <target>   готовность проекта + сверка структуры папок
  python3 aurora.py stats <target>    дашборд здоровья базы знаний
  python3 aurora.py lint <target>     механические ошибки базы
  python3 aurora.py fix <target>      ремонт: ссылки, гомоглифы, frontmatter (dry-run)
  python3 aurora.py queue <target>    очередь верификации по реальной ценности карточек
  python3 aurora.py remap <target>    перенацелить source: карточек после переезда зеркала
  python3 aurora.py classify <target> артефакты, попавшие в знания; типы карточек
  python3 aurora.py build-plan <target>  план извлечения: партии и возобновление
  python3 aurora.py spec-pack <target> SPEC-NNN  бандл спеки для внешней разработки
  python3 aurora.py index <target>      регенерация _index.md разделов базы
  python3 aurora.py scrub <target>     персональные данные: найти и закрыть маркерами
  python3 aurora.py schema <target>    версия схемы карточек и миграция между версиями
  python3 aurora.py publish <target> <артефакт>  артефакт → generated-страница Confluence
  python3 aurora.py context <target> <тема>   собрать context pack по правилам ретрива
  python3 aurora.py verify <target> <раздел> --owner @x   пакетная верификация
  python3 aurora.py supersede <target> <стар> <нов>       замена знания с историей
  python3 aurora.py impact <target> <карточка>            что зависит от карточки
  python3 aurora.py audit <target>    целостность зеркал Sources/
  python3 aurora.py diff <target>     дрейф: источники против проверенных карточек
  python3 aurora.py release <target> <документ>  заморозить переданную версию
  python3 aurora.py hooks <target>    поставить git pre-commit с линтером
  python3 aurora.py ingest-office <target>  docx/pdf/xlsx из Raw/ → markdown-транскрипты
  python3 aurora.py export <target> <файл>  поставляемый документ → docx/pdf
  python3 aurora.py sync-confluence <target>  детерминированное зеркало Confluence
  python3 aurora.py sync-jira <target>        детерминированное зеркало Jira
  python3 aurora.py jira-status <target>      статусы задач → кандидаты в требованиях

Флаги после команды передаются скрипту как есть:
  python3 aurora.py fix . --all --apply

`new` вызывает install_aurora.py (раскладка файлов), затем aurora_setup.py
(интерактивные вопросы: Confluence base/space/страницы, Jira key/JQL и прочее).
Настройку можно перезапустить когда угодно из самого проекта:
  cd <target> && python3 .aurora/scripts/aurora_setup.py
"""
from __future__ import annotations
import subprocess, sys
if sys.version_info < (3, 10):
    # Защита версии (BL-DEC-01). Порог тот же, что scripts/aurora_common.PYTHON_MIN_HARD
    # (число повторено здесь на случай, если сам aurora_common на этом Python не разберётся;
    # тест их сверяет). Этот блок и весь файл — только синтаксис, понятный старому Python:
    # иначе человек увидит SyntaxError вместо объяснения. Работает на 3.7-3.9: на 3.6 и ниже
    # файл не разбирается уже из-за `from __future__ import annotations` выше.
    try:
        import os as _os
        sys.path.insert(0, _os.path.join(_os.path.dirname(_os.path.abspath(__file__)), "scripts"))
        import aurora_common  # noqa: F401 — при импорте сам печатает текст и выходит с кодом 2
    except Exception:  # noqa: BLE001 — SystemExit проходит мимо: это и есть остановка
        pass
    sys.stderr.write("aurora: Python %d.%d слишком старый для Авроры. Нужен Python 3.11 или новее "
                     "(лучше 3.14): https://www.python.org/downloads/\n" % sys.version_info[:2])
    raise SystemExit(2)
for _s in (sys.stdin, sys.stdout, sys.stderr):
    # Windows: консоль и труба в cp1251/cp866 падают на эмодзи и «—» (UnicodeEncodeError)
    # и портят протокол MCP; движок говорит по-русски и пишет UTF-8 везде.
    try:
        _s.reconfigure(encoding="utf-8", errors="replace")
    except (AttributeError, ValueError, OSError):
        pass
from pathlib import Path

KIT = Path(__file__).resolve().parent
SCRIPTS = KIT / "scripts"


def _python() -> str:
    """Интерпретатор подкоманд: тот же, что выбрала конфигурация runtime.

    Запуск с PATH-питона (`python3 aurora.py …`) не должен уводить подкоманды на другой
    интерпретатор: `aurora_common.python_executable()` читает `~/.aurora/config.json`
    и возвращает `runtime.effective_python`, а до первого выбора — текущий процесс.
    """
    try:
        from aurora_common import python_executable
        return python_executable()
    except Exception:  # noqa: BLE001 — движок ещё не разложен: работаем своим
        return sys.executable


def sh(args: list[str]) -> int:
    return subprocess.call([_python(), *args])


def cmd_new(target: str, extra: list[str]) -> int:
    tgt = Path(target).expanduser()
    # Диалог настройки требует терминала. Когда его нет — запуск из скрипта, из панели,
    # из ассистента — вопросы задавать некому, и раньше команда падала на первом же
    # `input()` с EOFError, оставляя развёрнутую, но ненастроенную папку.
    sys.path.insert(0, str(SCRIPTS))
    from aurora_common import stdin_is_terminal
    quiet = "--non-interactive" in extra or not stdin_is_terminal()
    extra = [x for x in extra if x != "--non-interactive"]

    print(f"→ Разворачиваю Aurora в {tgt}\n", flush=True)
    # 1. scaffold (флаги --name/--jira-key/--confluence-space опциональны — setup их уточнит)
    rc = sh([str(SCRIPTS / "install_aurora.py"), "--target", str(tgt),
             "--name", _guess_name(tgt), *extra])
    if rc != 0 or "--dry-run" in extra:
        return rc
    # 2. настройка проекта
    print("\n→ Настройка проекта" + (" (без вопросов: нет терминала)" if quiet else "")
          + "\n", flush=True)
    rc = sh([str(SCRIPTS / "aurora_setup.py"), "--target", str(tgt)]
            + (["--non-interactive"] if quiet else []))
    if rc != 0:
        return rc
    # 3. привести AGENTS.md / тела sync-скиллов к финальному конфигу + проставить версию
    print("\n→ Приведение движка к настройкам\n", flush=True)
    rc = sh([str(SCRIPTS / "aurora_update.py"), str(tgt), "--apply"])
    # Скиллы кладутся в общий каталог агента: пока копии там нет, `/aurora-vault` не
    # находится ни в одном диалоге — а проект без скилла это папки без инструкции.
    if rc == 0:
        print("\n→ Скиллы в общий каталог агента\n", flush=True)
        sh([str(SCRIPTS / "install_skills.py"), "--apply"])
    if rc == 0 and quiet:
        print(f"\nНастройка пропущена — вопросы задавать было некому. Заполните конфиг "
              f"позже: python3 aurora.py setup {tgt}")
    return rc


def cmd_setup(target: str, extra: list[str]) -> int:
    tgt = Path(target).expanduser().resolve()
    setup = tgt / ".aurora/scripts/aurora_setup.py"
    if not setup.is_file():
        setup = SCRIPTS / "aurora_setup.py"
    return sh([str(setup), "--target", str(tgt), *extra])


# Команды обслуживания: имя → скрипт. Запускаются в корне проекта (скрипты
# работают с относительными путями), предпочитая копию движка внутри проекта.
TOOLS = {
    "doctor": "aurora_doctor.py",
    "stats": "aurora_stats.py",
    "lint": "kb_lint.py",
    "fix": "kb_fix.py",
    "queue": "aurora_stats.py --queue",
    "structure": "aurora_doctor.py --structure",
    "remap": "kb_remap.py",
    "build-plan": "build_plan.py",
    "spec-pack": "spec_pack.py",
    "index": "kb_index.py",
    "scrub": "kb_scrub.py",
    "schema": "kb_schema.py",
    "publish": "publish_doc.py",
    "supersede": "kb_supersede.py",
    "impact": "kb_trace.py --impact",
    "context": "ctx_pack.py",
    "audit": "sync_audit.py",
    "diff": "sync_audit.py --drift",
    "release": "ship_doc.py --release",
    "hooks": "aurora_hooks.py",
    "ingest-office": "office_ingest.py",
    "export": "ship_doc.py --export docx",
    "sync-confluence": "confluence_export.py",
    "sync-jira": "jira_export.py",
    "jira-status": "jira_status.py",
    "trace": "kb_trace.py --requirements",
    "list": "kit_commands.py",
    "skills": "install_skills.py",
}


def cmd_tool(name: str, target: str, extra: list[str]) -> int:
    tgt = Path(target).expanduser().resolve()
    # В реестре у команды может стоять фиксированный флаг («queue» — это
    # `aurora_stats.py --queue`): один скрипт, несколько именованных входов.
    file, *fixed = TOOLS[name].split()
    script = tgt / ".aurora/scripts" / file
    if not script.is_file():
        script = SCRIPTS / file
    return subprocess.call([_python(), str(script), *fixed, *extra], cwd=str(tgt))


def cmd_update(target: str, extra: list[str]) -> int:
    tgt = Path(target).expanduser()
    rc = sh([str(SCRIPTS / "aurora_update.py"), str(tgt), *extra])
    # Скиллы обновляются вместе с движком и только при записи: без `--apply` обновление
    # ничего не меняет, и трогать домашний каталог было бы неожиданностью.
    if rc == 0 and "--apply" in extra and not {"--engine-only", "--structure-only", "--rollback"}.intersection(extra):
        print("\n→ Скиллы в общем каталоге агента\n", flush=True)
        sh([str(SCRIPTS / "install_skills.py"), "--apply"])
    return rc


def _guess_name(tgt: Path) -> str:
    return tgt.name.replace("-", " ").replace("_", " ").strip() or "Project"


def main() -> int:
    if len(sys.argv) < 2 or sys.argv[1] in ("-h", "--help", "help"):
        print(__doc__)
        return 0
    cmd = sys.argv[1]
    rest = sys.argv[2:]
    if cmd == "new":
        if not rest:
            print("Укажите путь: python3 aurora.py new <target>", file=sys.stderr)
            return 1
        return cmd_new(rest[0], rest[1:])
    if cmd == "cockpit":
        return sh([str(KIT / "cockpit" / "aurora_cockpit.py"), *rest])
    if cmd == "route":
        return sh([str(KIT / "cockpit" / "route_runner.py"), *rest])
    if cmd == "setup":
        return cmd_setup(rest[0] if rest else ".", rest[1:])
    if cmd == "update":
        return cmd_update(rest[0] if rest else ".", rest[1:])
    if cmd in TOOLS:
        # первый аргумент — путь к проекту, если это не флаг
        if rest and not rest[0].startswith("-"):
            return cmd_tool(cmd, rest[0], rest[1:])
        return cmd_tool(cmd, ".", rest)
    print(f"Неизвестная команда: {cmd}\n{__doc__}", file=sys.stderr)
    return 1


if __name__ == "__main__":
    sys.exit(main())

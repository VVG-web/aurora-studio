---
status: accepted
accepted: 2026-12-02
date: 2026-12-02
decision-makers: владелец продукта
related-rfc: 0019 v11
---

# ADR-070. Вид зеркала `site` и иерархическая раскладка web-страницы

## Контекст и проблема

Сейчас web-источник описан как `kind: board`: страницы лежат плоскими `*.md` в
`Sources/Web`, вложения - в одном корневом `_files`, имя страницы берётся из
заголовка. У плоской записи нет `id`, `content_sha256` и `manifest.json`, а
`update_log.md` одновременно считают состоянием. Из-за этого повторный обход не
может надёжно отличить свою страницу от чужой, вложение от страницы, а прежнюю
версию от текущей. `--prune` не видит FOREIGN-файлы и может удалить нужное.
Дерево ссылок, глубина и ширина не выражены в раскладке. Полный URL с
query-секретом попадает в git, отчёты и stdout.

RFC 0019 v11 задаёт вид зеркала `site`, иерархическую раскладку, идентичность
страницы и транзакционную запись. Настоящая запись фиксирует этот выбор.

## Факторы решения

* Читатели `build_plan`, `kb_trust`, `sync_audit` и `kit:paths` должны находить
  страницу по `index.md`, а не угадывать плоский файл.
* Повторный обход должен быть идемпотентным: тот же URL даёт тот же `id` и тот же
  путь, а 304 не скрывает смену шапки или манифеста.
* Раскладка обязана быть безопасной на Windows и POSIX: длина, зарезервированные
  имена, регистр, Unicode и запрет выхода за `realpath` зеркала.
* Секреты URL не должны попадать в git, отчёты, stdout и ответы API. Полный URL
  допустим только в локальном кэше.
* Локальное состояние и кэш отделены от общих данных по ADR-069. Новых
  зависимостей и базы данных нет, ADR-060 остаётся критерием.
* Границы изменения файлов заданы §7.3 RFC. На общий файл действует правило
  одного писателя.

## Рассмотренные варианты

1. **Оставить `board` и плоские файлы.** Привычно, но нет `page/_files`, нет
   идентичности и статуса, а prune и audit остаются эвристиками. Отклонён.
2. **Взять `wiki` с `page_id`.** Даёт страницы, но требует отдельного состояния
   и не выражает URL-дерево. Для web-зеркала это лишняя сущность. Отклонён.
3. **Ввести `site` с папкой страницы, `index.md`, `_files` и вложенными
   папками.** Выбранный вариант.
4. **Оставить `board` и хранить дерево во внешнем каталоге.** Дублирует
   источник истины, ломает audit, path budget и правило одного писателя.
   Отклонён.

## Решение

Выбран вариант 3. Вид зеркала `site` действует для каждого web-источника.

1. **Раскладка.** Корень один: `Sources/Web`. Второй корень и `pages/` не
   вводятся. Страница - это папка со своим `index.md` и `_files`; дочерняя
   страница лежит в папке родителя.
   ```text
   Sources/Web/
     update_log.md
     <slug>/
       index.md
       _files/
         manifest.json
         <asset>-<hash8>.<ext>
       <slug-ребёнка>/
         index.md
         _files/
     _files/                              # shared после миграции
     <document>-<hash8>.md                # promoted web-document
   ```
   `page/_files` хранит вложения страницы, `manifest.json` описывает
   `stored: link|copy|shared`, `owner_page` и `sha256`. Корневой `_files`
   остаётся только для общих вложений после миграции, audit не считает его
   сиротой, prune его не трогает.
2. **Slug.** Slug берётся из нормализованного конечного URL, а не из заголовка:
   последний непустой сегмент пути, иначе host без хвостовой точки. Расширения
   страниц `.html`, `.htm`, `.xhtml`, `.php`, `.asp`, `.aspx`, `.jsp`, `.cgi`
   убираются. Применяются percent-decode UTF-8, NFC, удаление Unicode Cf, bidi,
   zero-width и isolates, замена пробелов и управляющих на `-`, `portable_name`
   с байтовым пределом 80. Пустой slug становится `page`. Первый `.` или `_`
   получает префикс `p-`. `WIN_RESERVED` включает `CON`, `PRN`, `AUX`, `NUL`,
   `COM1...`, `LPT1...`, `CONIN$`, `CONOUT$`. Коллизия проверяется по всему
   набору кандидатов родителя за прогон, без учёта регистра и с NFC: все
   коллидирующие получают `-<id[:8]>`, при повторе 12 или 16 hex, итог не длиннее
   80. При повторном sync существующий slug сохраняется по `id`; занятое имя
   `_files`, `index.md`, файл или чужая папка считаются коллизией. Slug в шапке
   не хранится, идентичность задаёт `id`.
3. **`index.md`.** Обязательные поля: `title`, `url` (только
   `scheme://host/path`), `id`, `id_scheme`, `status`, `parent_id`, `seed`
   (редактированный), `trusted`, `source_kind: web`, `content_sha256`.
   Необязательные: `requested_url`, `query_sha256`, `requested_query_sha256`,
   `seed_query_sha256`, `feed`, `superseded_by`. `id` новых страниц - sha256
   полного нормализованного конечного URL, 64 hex. `id_scheme` равен `1` или
   `legacy`. `content_sha256` считается по телу Markdown и разделу вложений, у
   legacy в плане стоит `pending`. `parent_id` связывает дочернюю страницу с
   родителем. `trusted` относится к странице, `feed` вне домена seed равен
   `false`. `superseded_by` не переносит trust с другого домена.
4. **URL и секреты.** В `index.md`, `requested_url`, `manifest.json`,
   `update_log.md`, отчёте и stdout остаётся только `scheme://host/path`.
   Query отбрасывается целиком, вместо неё пишется HMAC-SHA256
   `query_sha256`, `requested_query_sha256` или `seed_query_sha256`. То же
   правило применяется к `href`, `src` и `srcset` в сохранённом теле страницы.
   Userinfo запрещён на seed, ссылке, `Location`, вложении и robots. Секретный
   сегмент пути не маскируется: это остаток R-35, AC-14 не утверждает его
   отсутствие. Полный URL с query хранится только в `.aurora/cache`.
   `web_seeds.json` использует ключ `редактированный URL#query_sha256`, без
   query - `URL#-`. Sync проверяет, что полный URL соответствует
   редактированному seed; если записи нет, источник получает
   `seed-secret-missing`, и sync не угадывает URL. HMAC-ключ
   `.aurora/state/web_query.key` содержит 32 случайных байта, пишется
   атомарно, не попадает в git, API и UI. На POSIX файл имеет `0600`, каталог
   `0700`; на Windows DACL текущего пользователя ставится до записи, ошибка
   DACL означает fail-closed и `seed-secret-missing`. Потеря ключа делает
   старые `query_sha256` нечитаемыми.
5. **Статус страницы.** `status` принимает `incomplete` или `complete`.
   `incomplete` означает, что страница и вложения ещё не завершены;
   `build_plan`, `kb_trust` и `sync_audit` такую страницу не читают.
   `complete` ставится после атомарной записи вложений, шапки и манифеста.
   `update_log.md` ведёт свой `Status` и не является локальным состоянием.
6. **Вложения и дедупликация.** Действует единый allowlist расширений и
   media-type из §3.5 RFC. Разрешены `pdf`, `docx`, `xlsx`, `pptx`, `txt`,
   `csv`, `doc`, `xls`, `ppt`, `odt`, `ods`, `odp`, `rtf`, `zip`, `png`,
   `jpg`, `jpeg`, `gif`, `webp`, `mp4`, `webm`, `mp3`. Запрещены `docm`,
   `dotm`, `xlsm`, `xltm`, `pptm`, `potm`, `ppam`, `sldm`, `svg`, `html`,
   `xhtml`, `xml`, `hta`, `jar`, `msi`, `scr`, `vbs`, `wsf`, `lnk`, `url`,
   `reg`, `ps1`, `py`, `js`, `css`, `woff`, `woff2`, `ttf`, `otf`, `eot` и
   соответствующие media-type, включая macro-enabled OOXML. CSS, JS и шрифты
   не запрашиваются. `doc`, `xls`, `ppt`, `odt`, `ods`, `odp`, `rtf`, `zip` и
   `csv` сохраняются attachment-only без исполнения и расшифровки. PDF
   pre-scan выполняется в том же killable subprocess, что и конвертация:
   любой словарь действия `/A` или `/AA` даёт `pdf-unverified`, известные
   маркеры и активные object streams дают `pdf-active-content`; ошибка разбора,
   таймаут или неразрешённый object stream дают `pdf-unverified`. Все эти
   случаи attachment-only, без транскрипта и promotion. Один документ скачивается
   один раз за прогон. Файл лежит в `_files` первого владельца, остальные
   получают жёсткую ссылку, при недоступности - копию. При смене `sha256`
   владельца все страницы со `stored: link` перелинковываются и обновляют
   manifest. Вложения, общие для двух и более страниц или не принадлежащие
   ни одной, остаются в корневом `_files` с `stored: shared` и
   `owner_page: null`; ссылка задаётся через `relpath`. `max_assets` считает
   уникальные скачивания.
7. **Транзакция и безопасность записи.** Страница пишется первой с
   `status: incomplete`. Затем вложения проходят temp и `os.replace`, после
   чего шапка и `manifest.json` атомарно переводятся в `status: complete`.
   При ошибке вложения страница остаётся `incomplete` и не читается базой.
   Прежняя завершённая копия сохраняется отдельно через rename или hardlink,
   восстанавливается при повторе и очищается после успеха. Ctrl+C и переполнение
   диска дают коды 130 и 2, частичных файлов под конечным именем не остаётся.
   Все записи, включая transcript, promoted document, `page.md`,
   `manifest.json` и `update_log.md`, идут через temp и `os.replace`;
   `real_inside(mirror.out, rel)` проверяется перед create, replace, move и
   delete. `_files` - реальная папка. Migration, rollback и prune не идут по
   ссылкам. Read-пути `build_plan`, `kb_trace`, `sync_audit`, `kb_trust` и
   `web_export` проверяют `real_inside` перед чтением. FOREIGN и неучтённые
   файлы не перезаписываются: `--prune` отказывает и перечисляет их, `keep`
   сохраняет страницы с такими файлами.
8. **Лимиты и конвертация.** `max_total_mb` - жёсткий сетевой предел всего
   прогона: тела страниц, вложения, robots, редиректы, повторы и converted
   bytes, дубли считаются один раз. `max_disk_mb` считает локальные
   байты зеркала: тела страниц, вложения и прежние завершённые копии, hardlink
   один раз; run и source default равны 16384, превышение даёт `disk-budget`.
   `max_requests`, `max_minutes`, `max_pages`, `max_assets` и курсор seed
   ограничивают прогон. Конвертация идёт только из `manifest.json` по
   `content_sha256`, один файл не дольше 120 с, распаковка не больше 200 МБ.
   `max_memory_mb` 512 - предел одного процесса конвертера, не группы. На
   Linux `RLIMIT_AS` 512 и на Windows Job Object `PROCESS_MEMORY` и
   `JOB_MEMORY` 512 дают отказ выделения памяти, а не автоматическое убийство.
   На macOS жёсткого предела нет, остаётся только сторож, это остаток R-32.
   Групповой сторож останавливает группу при сумме RSS больше 576 МБ
   (`os.killpg` на POSIX, `TerminateJobObject` на Windows) с причиной
   `convert-memory`, но общим жёстким пределом группы не является: kill
   заявляется только для сторожа. При ошибке Job Object или DACL конвертация
   не начинается и пропускается с причиной `convert-memory` или
   `convert-skipped`.
9. **Миграция старого плоского зеркала.** Старый layout не меняется без
   `--migrate-layout`; sync видит его и завершается кодом 2, ничего не удаляя.
   Полный URL в старом flat остаётся документированным остатком R-37 до явной
   миграции. Legacy adapter задаёт `id = legacy:` + sha256
   (`redacted_url#query_sha256`), без query - sha256(`redacted_url#-`). План
   потоково читает `## Вложения` до 64 КБ и пишет `content_sha256: pending`.
   Apply вычисляет hash, пишет manifest и ставит `status: complete`. Журнал
   append-only JSONL, `fsync` пакетом перед удалением пакета. Карта миграции -
   JSONL+gzip, потоковая запись и чтение без полного словаря в памяти,
   чекпоинт каждые 1000 записей, атомарная замена в конце. `max_rss_kb` не
   больше 262144 КБ, сжатая карта не больше 120 МБ на 100 000 страниц и
   500 000 вложений. Старый `*.md` удаляется последним. Rollback сверяет
   manifest, размер и mtime, `--deep` пересчитывает содержимое по требованию,
   работает на одной машине и не использует Git+map. `--prune` несовместим с
   миграцией. После Stop prune разрешён только при `seed_cycle_complete`.
10. **Интеграция.** `sources_registry.KINDS` принимает `site`.
    `sync_audit.audit_site` даёт `ORPHAN`, `MISSING`, `MOVED`, `COLLISION`,
    `CASE`, `FOREIGN` и нарушение `parent`; shared `_files` и promoted не
    считаются сиротами. `path_budget` использует модель `site`, N+1 папок,
    `MIN_TAIL` 19 и per-page depth. `build_plan.is_source_file` читает web
    `index.md` только до 4 КБ и только в `Sources/Web/**`; Confluence
    `index.md` пропускается. `kb_fix` использует `is_source_file` вместо
    `BP.SKIP`. `kb_trace_table` не считает `site` узлом `collect`,
    `art_links` и `trace.json`. `kb_trust` пропускает `incomplete` и читает
    `index.md` через `real_inside`. `convert_documents` и `promote_documents`
    обходят `page/_files` и `manifest.json`, а не только корневой `_files`.
11. **Границы.** `update_log.md` - общий журнал и отчёт, не локальное
    состояние. Локальные lock, map и seed лежат в `.aurora/state`, кэш - в
    `.aurora/cache`, как требует ADR-069. Не вводятся `wiki`, `board`, база
    данных, второй корень и `pages/`. Изменения вне §7.3 RFC не входят.
    P-13...P-18 и P-20 остаются отложенными, P-19 streaming отложен.

## Последствия

- DO: новые страницы писать только в раскладку `site`, вычисляя slug и `id` из
  URL, а не из заголовка.
- DO: при записи держать порядок `status: incomplete`, вложения через
  temp+`os.replace`, затем атомарный `complete`; проверять `real_inside` и не
  следовать симлинкам.
- DO: старый плоский layout переводить только `--migrate-layout` с журналом,
  картой и откатом; читателям пропускать `incomplete`, не считать
  `page/_files` страницами и не трогать FOREIGN.
- DO NOT: класть полный URL с query в git, `index.md`, manifest,
  `update_log`, stdout или API; маскировать query по denylist вместо
  отбрасывания.
- DO NOT: писать в `Sources/Web` вручную, удалять старый плоский файл до
  журнала и карты, запускать prune при FOREIGN, вместе с миграцией или после
  Stop без `seed_cycle_complete`.
- DO NOT: считать `update_log` локальным состоянием, заявлять отсутствие
  path-секрета или общий жёсткий предел группы конвертера.
- Trade-off: старый движок не читает новую раскладку, поэтому нужна миграция и
  предупреждение о совместимости.
- Trade-off: `max_disk_mb` 16384 на прогон и источник ограничивает большие
  зеркала; превышение останавливает прогон.
- Trade-off: R-35 оставляет секретный сегмент пути в `scheme://host/path`, а
  R-37 оставляет полный seed в старом YAML и flat до первого сохранения формы
  или явной миграции. Это документированные остатки, а не отсутствие.
- Trade-off: потеря HMAC-ключа делает старые `query_sha256` нечитаемыми и
  требует повторного ввода. macOS не имеет жёсткого предела памяти
  конвертера, macOS CI не пропускается.

## Проверка

Нарушение после реализации ловят приёмочные проверки RFC 0019 v11: AC-4,
AC-5, AC-6, AC-11, AC-13, AC-14, AC-16 и AC-18. Им соответствуют тесты
`test_web_tree_layout`,
`test_web_idempotent_tree`, `test_web_slug_names`,
`test_web_migrate_flat_layout`, `test_web_site_contracts`,
`test_web_trust_and_redaction`, `test_web_legacy_adapter` и
`test_web_foreign_and_read_paths`. Полный прогон web-проверок:
`python3 tests/run_tests.py --only web`.

## Дополнительно

Решение принято владельцем продукта, решение 2A от 2026-12-01. Источник:
RFC 0019, редакция v11, §8.3. Связанные записи:
[ADR-069](ADR-069-local-and-shared-storage.md) о локальном состоянии и общих
данных, [ADR-060](ADR-060-dependency-policy.md) о зависимостях,
[ADR-026](ADR-026-executable-content-trust.md) о доверии к исполняемому
содержимому, [ADR-071](ADR-071-web-domain-boundary.md) о границе домена и
[ADR-072](ADR-072-robots-policy.md) о `robots.txt`. Новых решений запись не
вводит; домен, robots и общие лимиты описаны отдельными ADR.

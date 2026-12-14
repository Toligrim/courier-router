# COD-95 — обезличенный регрессионный набор

База исходников: `a61f2ece85021da2db320816a7b93daa57e796d0` (integration/v2). Код V1 не меняется.
Новые карточки и координаты **полностью искусственные**, не сохранённые
ответы Яндекса и не реконструкция исходного инцидента COD-91. Реальные
названия региона/города и одна публичная улица нужны для правил парсера.
Телефоны не используются, кроме намеренно недействительного нулевого
номера для обязательного поля OCR. Не добавлять сюда клиентские выгрузки.

## Матрица адресов

Машиночитаемые случаи: [cod95_yandex.json](../tests/fixtures/cod95_yandex.json).
`expected` — контракт V2: статус resolver, решение о координате и смысл
причины; V1 не имеет полного контракта структурированных причин (COD-96/101).
`known_v1` — конкретное расхождение V1, подтверждённое offline baseline
04.12.2026 (Linear COD-95, отчёт d48a290a). Все cases проверяют реальный
resolver и CLI с mock YResult, исходную строку, удаление квартиры из query,
координаты, флаги review и отсутствие принятой cache-записи для отказов.
При блокировке координаты из stub не считаются разрешёнными для маршрута.

| ID | Ожидаемый статус V2 | Решение V2 | Причина | Измеренный V1 статус / решение / тест |
|---|---|---|---|---|
| house-exact | verified | accepted | Подтверждены регион, город, улица, дом и корпус | verified / accepted / PASS |
| micro-full | verified | accepted | Полный микрорайон и остальные компоненты совпадают | verified / accepted / PASS |
| micro-omitted | review | review | Отсутствие микрорайона при совпадении основных компонентов — сверка, не запрет | strong_mismatch / blocked_mismatch / XFAIL (COD-101) |
| micro-conflict | strong_mismatch | blocked_mismatch | Явно другой микрорайон | strong_mismatch / blocked_mismatch / PASS |
| territory-full | verified | accepted | Территория и дом подтверждены | verified / accepted / PASS |
| territory-omitted | review | review | Отсутствует территория, основные компоненты совпадают | review / review / PASS |
| territory-conflict | strong_mismatch | blocked_mismatch | Явное противоречие территории | review / review / XFAIL (COD-101) |
| snt-full | verified | accepted | СНТ явно совпадает | verified / accepted / PASS |
| snt-conflict | strong_mismatch | blocked_mismatch | Одноимённая улица в другом СНТ | strong_mismatch / blocked_mismatch / PASS |
| city-after-street | verified | accepted | Явный город после улицы совпадает | verified / accepted / PASS |
| city-after-conflict | strong_mismatch | blocked_mismatch | Город после улицы не должен игнорироваться | strong_mismatch / blocked_mismatch / PASS |
| numbered-settlement-conflict | strong_mismatch | blocked_mismatch | Номер посёлка является частью его имени | verified / accepted / XFAIL (COD-99/COD-101) |
| wrong-region | strong_mismatch | blocked_mismatch | Явно другой регион | review / review / XFAIL (COD-101) |
| wrong-city-same-street | strong_mismatch | blocked_mismatch | Одноимённая улица и дом другого города | strong_mismatch / blocked_mismatch / PASS |
| wrong-street | strong_mismatch | blocked_mismatch | Другая улица при совпадении номера дома | strong_mismatch / blocked_mismatch / PASS |
| wrong-house | strong_mismatch | blocked_mismatch | Другой номер дома | strong_mismatch / blocked_mismatch / PASS |
| block-omitted | review | review | Корпус не подтверждён | review / review / PASS |
| block-conflict | strong_mismatch | blocked_mismatch | Явно другой корпус | strong_mismatch / blocked_mismatch / PASS |
| structure-exact | verified | accepted | Строение совпадает | verified / accepted / PASS |
| structure-omitted | review | review | Строение отсутствует в карточке | review / review / PASS |
| structure-conflict | strong_mismatch | blocked_mismatch | Явно другое строение | strong_mismatch / blocked_mismatch / PASS |
| litera-omitted | review | review | Литера не подтверждена | review / review / PASS |
| litera-conflict | strong_mismatch | blocked_mismatch | Явно другая литера | strong_mismatch / blocked_mismatch / PASS |
| fraction-exact | verified | accepted | Дробь дома совпадает | verified / accepted / PASS |
| fraction-conflict | strong_mismatch | blocked_mismatch | Другая дробь дома | strong_mismatch / blocked_mismatch / PASS |
| range-exact | verified | accepted | Составной номер сохранён | verified / accepted / PASS |
| range-partial | strong_mismatch | blocked_mismatch | Один конец диапазона не равен составному номеру | strong_mismatch / blocked_mismatch / PASS |
| misplaced-flat-marker | verified | accepted | Лишний маркер квартиры не удаляет дом и корпус | verified / accepted / PASS |
| known-typo | verified | accepted | Известная опечатка нормализуется, исходный ввод сохраняется | verified / accepted / PASS |
| coarse-street | review | review | Карточка улицы не подтверждает дом | review / review / PASS |
| out-of-area | verified | blocked_outside | Текстовое совпадение не разрешает координаты вне региона | verified / blocked_outside / PASS |

## Покрытие остальных этапов

Новые тесты: [test_cod95_regressions.py](../tests/test_cod95_regressions.py).

| Сценарий | Новая или существующая проверка |
|---|---|
| Точный alias, приоритет над cache, другой район/адрес, точечное удаление | `test_exact_alias_priority_and_targeted_delete` |
| Синтетический CSV/XLSX, исходный адрес, номер заказа, пустой телефон | `test_synthetic_import_preserves_delivery_address` (обычный CSV — COD-113; CSV с кавычками — контроль; XLSX) |
| OCR: З вместо 3, перенос квартиры, сохранение строки через XLSX | `test_synthetic_ocr_to_xlsx` |
| Реальный web edit + SQLite (не mock Storage), успешное закрепление | `test_web_manual_coordinate_real_sqlite`, известный дефект COD-104 |
| Ошибка после ручной правки не должна сохранять alias | `test_failed_manual_recompute_is_atomic`, известный дефект COD-105 |
| Полный offline pipeline, итоговый отчёт, согласованный dictionary | [test_pipeline_offline.py](../tests/test_pipeline_offline.py) |
| Нормализация и контекст ГАР, опечатка, одноимённые улицы | [test_address_dictionary.py](../tests/test_address_dictionary.py), [test_address_input_regressions.py](../tests/test_address_input_regressions.py) |
| Версии сырого/финального cache, конкурентная SQLite миграция | [test_yandex_cache_migration.py](../tests/test_yandex_cache_migration.py) |
| Ручной порядок, удаление точки, отметки, reset | [test_manual_edit.py](../tests/test_manual_edit.py) |
| Web ownership, ручные операции, PDF import/mock | [test_web.py](../tests/test_web.py), [test_route_sheet_import.py](../tests/test_route_sheet_import.py) |
| OCR конвертация, ориентация, тайм-ауты | [test_pdf_converter.py](../tests/test_pdf_converter.py) |
| Временные окна, оплата, номера и операции | [test_parsing.py](../tests/test_parsing.py), [test_optimizer.py](../tests/test_optimizer.py) |

Не дублировать все уже существующие тесты. Новые fixtures не используют
содержимое старых маршрутных листов. Старые fixtures не являются доказанно
обезличенными; не использовать их как источник новых данных.

## Baseline и запуск

### Измеренный baseline 04.12.2026

Проверенные исходники: base `a61f2ece85021da2db320816a7b93daa57e796d0`, candidate
`42f59368e71eb7ae46ca836b26548fb5e675a11a`. На base новый набор запускался из byte-identical
overlay candidate; продуктовый код одинаков. Среда: Ubuntu ARM64, CPython
3.13.14, pytest 9.2.0, OR-Tools 9.15.6755, pinned ARM64 dependencies, pip check PASS.
Bubblewrap --unshare-net, Chromium offline isolation подтверждена агентом.

| Запуск | PASS | FAIL | XFAIL | XPASS | Deselected | Exit |
|---|---:|---:|---:|---:|---:|---:|
| Новый набор (base+overlay) | 31 | 1 | 6 | 0 | 0 | 1 |
| Новый набор (candidate) | 31 | 1 | 6 | 0 | 0 | 1 |
| Допустимый набор base | 466 | 0 | 0 | 0 | 17 | 0 |
| Допустимый набор candidate | 497 | 1 | 6 | 0 | 17 | 1 |

Исторический результат 483 passed (COD-93/94) не является текущим полным
прогоном. 17 legacy OCR items (14 функций) исключены из-за неподтверждённой
обезличенности; одинаковый фильтр применён к base и candidate. Это ограничение
покрытия, а не PASS. Не переносить старые данные в новые fixtures.

Четыре адресных XFAIL перечислены в матрице выше. Ещё два подтверждённых:
- COD-104: web coordinate edit → HTTP 400, sqlite3.ProgrammingError (другая нить).
- COD-105: при ошибке пересчёта новый alias остаётся в SQLite.

Дополнительно воспроизведён неожиданный FAIL CSV (COD-113): корректная
однострочная запись с разделителем `;`, содержащая запятые в адресе,
записана стандартным csv.writer (QUOTE_MINIMAL). csv.Sniffer ошибочно
выбирает запятую, операция отклоняется в первой колонке. Это дефект
определения разделителя, не повреждённый вход.

В follow-up сохраняется исходный CSV regression, седьмой узкий strict
xfail только на подтверждённое расхождение (неизвестный тип операции
из-за выбранной запятой), плюс отдельный контрольный CSV с QUOTE_ALL.
### Подтверждённый повторный прогон 04.12.2026

Проверенный HEAD: `84f2edb985f8389b85c579402d59978bdac43752`.
Отчёт Linear COD-95: f37c39e5. Та же изолированная ARM64 среда,
pinned-зависимости, pip check PASS, Bubblewrap --unshare-net. Base
повторно не запускался; использован предыдущий измеренный baseline.

| Запуск | PASS | FAIL | XFAIL | XPASS | Deselected | Exit |
|---|---:|---:|---:|---:|---:|---:|
| Новый набор (39 случаев) | 32 | 0 | 7 | 0 | 0 | 0 |
| Допустимый полный набор | 498 | 0 | 7 | 0 | 17 | 0 |

Все семь XFAIL подтверждены: четыре адресных случая из матрицы,
COD-104, COD-105 и COD-113. CSV с QUOTE_ALL и XLSX проходят.
Неожиданных ошибок нет; прежнее предупреждение Starlette/httpx.
17 исключённых legacy OCR items остаются непроверенными.
Последующий commit документации не меняет тесты, fixtures или продуктовый код;
результаты относятся именно к указанному проверенному SHA.
Перед полной приёмкой V2 необходимо обезличить legacy fixtures и
восстановить покрытие исключённых тестов.
Строгий xfail разрешён только для KnownV1Gap с проверенным конкретным симптомом;
исправление дефекта даёт XPASS до удаления mark. Не маскировать иные ошибки.

Запускать на точном candidate SHA в отдельном чистом checkout и отдельном
venv с [проверенными ARM64 pins](../requirements/arm64-py313.snapshot.txt),
без production env, DB, keys, browser cache и реальных данных.
Отключить сеть для **всей** suite (включая Chromium/subprocess) через ранее
проверенный bubblewrap network namespace по
[BUILD_REPRODUCIBILITY.md](BUILD_REPRODUCIBILITY.md). Python guard новых
тестов — дополнительная защита, не замена OS network isolation.

```bash
# Внутри offline namespace и выделенного test venv:
python -m pytest -q -rxX -o junit_family=xunit1 tests/test_cod95_regressions.py --junitxml=cod95-baseline.xml
python -m pytest -q -rxX
```

Сохранить exact HEAD, версии, exit codes, passed/failed/xfail/xpass и
фактические resolver_status/route_outcome каждого case (JUnit properties),
список конкретных xfail. При дальнейшем изменении тестов или кода повторить
прогон на exact HEAD. Первоначальный FAIL сохранён как evidence. Каждый новый дефект получает synthetic regression до изменения
логики; после исправления снять именно его xfail и сохранить остальные.

## COD-104 — владение SQLite при ручной правке

Исторические результаты COD-95 выше сохранены. В исправлении COD-104 HTTP
обработчик проверяет пользователя, владельца маршрута и данные правки до
вызова worker. Storage открывается, используется и закрывается внутри
одного синхронного worker (обычный SQLite thread guard остаётся включён).
При исключении откатывается незавершённая транзакция, соединение закрывается
в finally; при ошибке инициализации схемы Storage сам закрывает соединение.
Сохраняются штатные SQLite busy timeout и безопасный HTTP 400 при сбое;
повторная попытка после освобождения блокировки допустима.

В `tests/test_cod95_regressions.py` прежний строгий COD-104 XFAIL заменён
обязательным regression с двумя реальными HTTP POST, реальным recompute_route
и SQLite. Дополнительные сценарии: ORS HTTP 503 через MockTransport и retry,
реальная блокировка SQLite и retry, откат незавершённой записи через SQL
trigger, ошибка инициализации и проверка владельца до открытия базы.
Наблюдаем фактическое закрытие каждого соединения в создавшем его потоке.
Внешние провайдеры и рендер карты заменены offline stubs.

Это не делает ручную правку атомарной: ранее явно закоммиченные alias
не откатываются при сбое ORS/рендера. COD-105 и его strict XFAIL сохраняются.
Не меняются политика адресного допуска, runtime V2, schema и модель кэша.
Результаты COD-104 фиксируются отдельно на exact candidate SHA после
изолированного прогона; исторические цифры не являются его приёмкой.


## COD-105 — атомарные ручные правки и области закрепления

Исторические результаты COD-95/COD-104 выше остаются результатами своих
exact SHA. В новом candidate прежний strict XFAIL COD-105 становится
обязательным regression с реальным Storage и явным global pin: при ошибке
матрицы прежний маршрут и существующие alias должны остаться неизменными.
Тесты COD-104 сохраняют реальные SQLite/HTTP/thread assertions; для них
global pin выбирается явно тестовым администратором. По умолчанию ручная
правка не обращается к SQLite.

Новые synthetic cases в `test_cod95_regressions.py`, `test_manual_edit.py`
и `test_web.py` проверяют route-only default, личное закрепление с
приоритетом над глобальным, два отдельных аккаунта, сохранность общего
provider cache, явную server-side авторизацию global pin, строгую проверку
ID и дубликатов, stale version (HTTP 409), reset без потери done в том числе
у удалённой точки, конкурентные edit/done и два edit одной версии, rollback
при сбое матрицы/геометрии/render/SQLite write/commit/публикации, сбой reset.
При оставшихся recovery preimages доступ и мутации блокируются (503).
Retryable geometry fallback остаётся разрешённым прежним поведением
построителя: успешный результат с предупреждением и дорожной матрицей.
Неожиданная ошибка геометрии отменяет правку.

Изолированная приёмка должна повторить исходный strict XFAIL на base,
целевые тесты, регрессии COD-104/95, policy/diagnostics и весь разрешённый
suite на exact candidate. Сохранить матрицу 31/31, reason-code/schema parity
148/148, JUnit, команды/exits, refs и хеши изменённых исходников и pins.
Те же 17 legacy OCR deselected; никаких новых исключений/XFAIL. Не считать
описание тестов доказательством PASS до получения проверенного прогона.
V2 activation, migration/backup/restore на реальных данных и внезапное
прерывание процесса между файлами и SQLite не проверяются этим offline suite.


## COD-106 — сохраняемые черновики

Opt-in `WEB_DRAFTS_ENABLED=1`, V1 по умолчанию неизменна. Новые
synthetic HTTP/SQLite/policy/solver regressions в
`tests/test_cod106_drafts.py` используют реальные XLSX/CSV, заглушку
PDF-конвертера, legacy provider stubs и отдельный случай настоящего
YandexMapsGeocoder с offline lookup_batch. Все шесть исходных строк
сохраняются при одиночном конфликте, нескольких review/rejected/
not_found/technical_error и частичном сетевом сбое. Проверяются
checkpoint и reload, повторы/конкурентные submit/upload, повтор
только неуспешных поисков, invalid coordinates, stale policy/dictionary,
неизменяемость исходных строк, idempotent finalization и запрет матрицы
для недопущенных строк. При сбое matrix/geometry/render/solver/publish
нет частичного готового маршрута; routing retry не повторяет geocode.
TTL, новые identity после expiry, quota, size/parse, PDF source retention,
cross-user isolation, server-only admission и orphan fail-closed.
Default flag остаётся off. Никаких новых xfail/deselection.

Это не приёмка structured top-K backend, подтверждений COD-107/108,
живой сети или crash recovery между файловыми операциями; соответствующие
gates COD-110 и COD-116 сохраняются. Новые тесты не заменяют прежний
offline набор COD-95–105 и policy/diagnostic contracts. Проверить exact
candidate в pinned ARM64 Bubblewrap окружении, сохранить JUnit всех
групп, matrix 31/31, reason-code/schema parity 148/148, SHA256 всех
изменённых исходников, refs и dependency manifest. Те же 17
legacy OCR exclusions; никаких новых исключений. Исторические результаты
выше относятся к ранее проверенным SHA.


## COD-107 — мобильный экран проверки адресов

`tests/test_cod107_review.py` — синтетические HTTP/HTML и map regressions
на настоящих draft/owner endpoints с fixture COD-106: все шесть заказов,
разные статусы и причины, реальные сохранённые legacy candidates без
выдуманных координат, локальная карта или честный fallback, не сохраняющий
предпросмотр адреса/точки/варианта, invalid/outside coordinates и unsafe
address, отсутствие внешних запросов, no-store/CSP/XSS escaping,
owner/expiry/revision, запрет confirmation/pin/delete через preview,
явное удаление всего актуального черновика и защита готового маршрута
от stale delete. Retry сохраняет уже допущенные/конфликтные строки.
Ошибка маршрутизации не требует повторного геокодирования.
Default V1 path и старые тесты остаются обязательными.

Отдельный browser script `scripts/check_cod107_review_browser.py`
проверяет реальные HTTP-страницы на 320/390/430/1280 px, touch/keyboard,
layout, preview/reload и отсутствие внешних запросов, используя
заранее установленный Chromium (WebKit при наличии). Прогонять внутри
Bubblewrap; сохранить JSON, версию браузера и синтетические screenshots
по всем ширинам. Не запускать GitHub Actions, не скачивать браузеры
или тайлы, не использовать реальные данные. Не выдавать desktop/mobile
emulation за physical iPhone acceptance. Полное подтверждение и
продолжение маршрута — COD-108, реальная карта и iPhone — gate COD-115.
Никаких новых xfail/deselection; прежние 17 OCR exclusions только
в полном разрешённом suite. Исторические результаты относятся к
ранее проверенным SHA.


## COD-108 — отдельное сохранение исправлений текущего run

`tests/test_cod108_review_decisions.py` добавляет synthetic HTTP/SQLite/
policy/solver regressions: подписанный preview без мутации, явный save
manual/address, исходные строки и evidence, actor/time/revision/scope,
immutable XLSX, сохранение каждого заказа, повтор поиска только для
исправленной строки, блокировка review/rejected результата, отсутствие
pin/cache side effects у manual, запрет подмены формы и legacy candidate,
owner/run/row/expiry, stale policy/dictionary, replay и параллельный save,
повреждение audit/geo, повтор ORS после временной ошибки без geocode.
Матрица только после допуска всех строк. Не отключать старые COD-106/107
и policy tests; те же 17 legacy OCR exclusions, никаких новых исключений.

`scripts/check_cod108_review_browser.py` — отдельный реальный браузер
(320/390/430/1280 px) с независимым synthetic run на каждую ширину:
preview address/manual, save, reload, ready, сохранность source,
отсутствие внешних запросов и page errors. Полная цепочка XLSX→review→route
и retry ORS проверяется HTTP тестом, а не браузерной эмуляцией готовой карты.
WebKit дополнительно повторить не менее трёх раз; physical iPhone и реальные
тайлы — COD-115. Structured candidate confirmation и identity gate
COD-110, а также реальные provider/DEV и crash recovery COD-116 не закрыты.
Не активировать V2, не менять окружения и не запускать GitHub Actions.

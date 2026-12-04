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
`known_v1` — конкретное предполагаемое расхождение, выявленное по исходникам,
до запуска не считать измеренным результатом. Все cases проверяют реальный
resolver и CLI с mock YResult, исходную строку, удаление квартиры из query,
координаты, флаги review и отсутствие принятой cache-записи для отказов.
При блокировке координаты из stub не считаются разрешёнными для маршрута.

| ID | Ожидаемый статус V2 | Решение V2 | Причина | Ожидаемое расхождение V1 |
|---|---|---|---|---|
| house-exact | verified | accepted | Подтверждены регион, город, улица, дом и корпус | — |
| micro-full | verified | accepted | Полный микрорайон и остальные компоненты совпадают | — |
| micro-omitted | review | review | Отсутствие микрорайона при совпадении основных компонентов — сверка, не запрет | strong_mismatch/blocked_mismatch (COD-101) |
| micro-conflict | strong_mismatch | blocked_mismatch | Явно другой микрорайон | — |
| territory-full | verified | accepted | Территория и дом подтверждены | — |
| territory-omitted | review | review | Отсутствует территория, основные компоненты совпадают | — |
| territory-conflict | strong_mismatch | blocked_mismatch | Явное противоречие территории | review/review (COD-101) |
| snt-full | verified | accepted | СНТ явно совпадает | — |
| snt-conflict | strong_mismatch | blocked_mismatch | Одноимённая улица в другом СНТ | — |
| city-after-street | verified | accepted | Явный город после улицы совпадает | — |
| city-after-conflict | strong_mismatch | blocked_mismatch | Город после улицы не должен игнорироваться | — |
| numbered-settlement-conflict | strong_mismatch | blocked_mismatch | Номер посёлка является частью его имени | verified/accepted (COD-99/COD-101) |
| wrong-region | strong_mismatch | blocked_mismatch | Явно другой регион | review/review (COD-101) |
| wrong-city-same-street | strong_mismatch | blocked_mismatch | Одноимённая улица и дом другого города | — |
| wrong-street | strong_mismatch | blocked_mismatch | Другая улица при совпадении номера дома | — |
| wrong-house | strong_mismatch | blocked_mismatch | Другой номер дома | — |
| block-omitted | review | review | Корпус не подтверждён | — |
| block-conflict | strong_mismatch | blocked_mismatch | Явно другой корпус | — |
| structure-exact | verified | accepted | Строение совпадает | — |
| structure-omitted | review | review | Строение отсутствует в карточке | — |
| structure-conflict | strong_mismatch | blocked_mismatch | Явно другое строение | — |
| litera-omitted | review | review | Литера не подтверждена | — |
| litera-conflict | strong_mismatch | blocked_mismatch | Явно другая литера | — |
| fraction-exact | verified | accepted | Дробь дома совпадает | — |
| fraction-conflict | strong_mismatch | blocked_mismatch | Другая дробь дома | — |
| range-exact | verified | accepted | Составной номер сохранён | — |
| range-partial | strong_mismatch | blocked_mismatch | Один конец диапазона не равен составному номеру | — |
| misplaced-flat-marker | verified | accepted | Лишний маркер квартиры не удаляет дом и корпус | — |
| known-typo | verified | accepted | Известная опечатка нормализуется, исходный ввод сохраняется | — |
| coarse-street | review | review | Карточка улицы не подтверждает дом | — |
| out-of-area | verified | blocked_outside | Текстовое совпадение не разрешает координаты вне региона | — |

## Покрытие остальных этапов

Новые тесты: [test_cod95_regressions.py](../tests/test_cod95_regressions.py).

| Сценарий | Новая или существующая проверка |
|---|---|
| Точный alias, приоритет над cache, другой район/адрес, точечное удаление | `test_exact_alias_priority_and_targeted_delete` |
| Синтетический CSV/XLSX, исходный адрес, номер заказа, пустой телефон | `test_synthetic_import_preserves_delivery_address` |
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

Исторический V1 baseline: 483 passed на Pi / CPython 3.13.14 (COD-93/94),
до добавления этой матрицы. Это не результат текущего candidate.
Для нового набора прогноз по анализу кода: 38 тестовых случаев, включая
31 адресный, 4 предполагаемых адресных расхождения и два дефекта edit/alias.
Ожидается 32 passed + 6 xfail для нового набора, но это только прогноз. Фактический результат **ещё не измерен**. Любое
непредусмотренное расхождение — FAIL, не превращать его автоматически в xfail.
Strict xfail разрешён только для KnownV1Gap с проверенным конкретным симптомом;
исправление дефекта даёт XPASS (ошибка suite до удаления соответствующего mark).
Ошибки настройки, новые падения и unexpected status не маскируются.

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
список конкретных xfail. Перед merge внести измеренный baseline в документ
и Linear. Каждый новый дефект получает synthetic regression до изменения
логики; после исправления снять именно его xfail и сохранить остальные.

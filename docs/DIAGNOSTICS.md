# Диагностика Courier Router

JSON Lines, schema_version=1. Логи содержат структурированные события без
текста адресов, кандидатов, URL, телефонов, заказов, исходников и сообщений
исключений. Traceback содержит только классы исключений, имена функций и
номера строк. Это схема событий приложения, не сторонних access/debug logs.
Не включайте debug/HTTP wire logging. Не публикуйте журналы: старые файлы могут
содержать прежние данные. На production путь /var/log/courier-router/application.jsonl,
локально data/logs/application.jsonl; COURIER_LOG_FILE переопределяет путь.
DEV и production используют отдельные журналы. Файлы 0600, каталог 0750.
Не менять production без согласования.

## Найти инцидент

Номер ошибки в friendly UI и X-Request-ID — серверный request_id. run_id
связывает события попытки с каталогом маршрута; source_row — номер строки
исходной таблицы, не номер заказа. Для CLI используются отдельные ID.

```bash
sudo rg -F 'НОМЕР_ОШИБКИ' /var/log/courier-router/application.jsonl*
```

Используйте фактический путь среды. При отсутствии rg — grep -F. release —
метка окружения, не доказательство SHA. Время UTC. События stage.failed
содержат stage_code (parse_error, geocode_error, matrix_error, solver_error,
geometry_error, render_error, diagnostics_error) и reason (например timeout,
http_error, transport_error, not_found, internal_error). Solver infeasible
и допустимый fallback geometry отмечаются отдельно. Сетевой сбой не равен
пустому поиску. Поддерживаемые коды и allowlist полей определяет diagnostics.py.

## Отчёты и строки

Перед матрицей/оптимизацией сохраняются:
- geocoding-report.json — совместимый приватный V1 отчёт с данными маршрута;
  не публиковать, не использовать как журнал; атомарная запись 0600. Сохраняется после успешного
  геокодирования остановок, даже если depot/ORS/solver/render затем ошибутся.
- geocoding-diagnostics.json — безопасный структурированный JSON,
  атомарная замена, 0600, schema_version=1, request_id, run_id, complete,
  stops. Каждая строка имеет source_row, outcome, reason_codes; при
  наличии evidence — source, provider, resolver_status, resolver_version,
  normalizer_version, dictionary_version, extractor_version (текущая
  политика raw cache), normalization_status, candidate_count, score,
  confidence и precision. Не содержит точных координат и текстов.
  См. [JSON Schema](geocoding-diagnostics.schema.json).

При fail-fast отчёт содержит все распознанные строки: обработанные,
rejected/not_found/technical_error и not_attempted. complete=false —
геокодирование не завершено; это НЕ готовый черновик, не признак того,
что все адреса проверены. COD-106 реализует продолжение обработки всех
точек и черновик. При ошибке парсинга stops пустой. На PDF failure
удаляются приватные файлы, безопасный отчёт сохраняется, если был создан.
Если запись отчёта после успеха не удалась, ORS не вызывается; при
ошибке записи на аварийном пути исходное исключение не подменяется.
not_attempted означает, что финальная проверка строки не выполнена:
batch-prefetch V1 мог уже запросить кандидатов для последующих строк.

reason_codes описывают реально применённые V1 проверки: street_conflict,
house_mismatch, block_missing, structure_mismatch,
administrative_tokens_missing, locality_tokens_missing и другие.
Отсутствующее слово locality НЕ доказывает явный конфликт (COD-101).
Старый cache без evidence — legacy_evidence_unavailable; не пересчитывать
его только ради логов. alias_hit/final_cache_hit/cache_refresh/provider_result/provider_attempt
показывают источник; отдельные batch события raw_cache_hit/miss/stale/retry
не привязаны к одной строке. candidate_count — число сохранённых кандидатов,
не количество всех результатов Яндекса. Никаких изменений правил доверия,
score, retry или общего override в COD-96.

## Хранение

Ротация 5 MiB, пять архивов (примерно 30 MiB), срок зависит от объёма.
Текущий однопроцессный uvicorn; несколько writers требуют отдельного
решения. При недоступном файле остаётся stderr/journal, при ошибке
записи safe report после геокодирования маршрут блокируется.
Отчёты хранятся в приватном каталоге run, подчиняются его retention;
DEV dry-run 14 суток не удаляет файлы автоматически. Старые журналы
не переписываются; оценить их очистку отдельно. Обновление/rollback
по [ops/README.md](../ops/README.md).

Для диагностики запуска используйте `journalctl -u courier-router-web.service`
или соответствующий DEV unit. Настройка логов VPS —
[ops/courier-router-diagnostics.conf](../ops/courier-router-diagnostics.conf).
При согласованном изменении drop-in проверить effective unit, daemon-reload,
перезапустить только целевой сервис, проверить /health, logging.ready и права.
Не направлять несколько CLI-процессов в один production JSON-файл.


## COD-101 — причины структурированного verdict V2

В offline-адаптере resolver v8 (см. [ADDRESS_COMPONENTS.md](ADDRESS_COMPONENTS.md))
`v2_<component>_missing_request`, `v2_<component>_missing_candidate`,
`v2_<component>_conflict`, `v2_<component>_ambiguous` различают
неполноту и явное несовпадение по каждой роли. Дополнительные enum:
v2_supported_street_correction, v2_request_unresolved,
v2_candidate_unresolved, v2_dictionary_uncertain, v2_components_match.
Компоненты ограничены region, district_admin, settlement, street, house,
block, building, litera, parent_localities, microdistrict, territory,
snt, areas. Полный список в REASON_CODES и JSON Schema; оба расширены
additive, schema_version=1 сохраняется. resolver_status также допускает
rejected и technical_error; legacy strong_mismatch не удалён.
В диагностике разрешены только коды/статус/версии/уже согласованные поля,
не ComponentComparison/evidence, title/subtitle, исходный адрес,
координаты, квартира, provider_ref или exception message.
Тест schema/allowlist parity и redaction добавлен в COD-101.
Работающий V1 resolver v7 не переключён; наличие enum не означает
реального V2 события или разрешения маршрута.

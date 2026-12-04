# COD-97 — baseline производительности и контракт качества

Статус: **offline baseline измерен и проверен; критерии V2 согласованы
владельцем 04.12.2026; live route не измерен и перенесён на COD-115**.
Источник V1 с диагностикой COD-96: `682e3ed4f091687811a21d04a23c8c8f5d681b6e` (integration/v2).
Сравниваем именно проверенную ветку, а не фактический DEV V1 release.
Product code не меняется. Результат 04.12.2026 COD-96: 510 PASS,
7 XFAIL, 17 deselected. Это результат тестирования, не замер производительности.

## Offline: повторяемый стенд на Raspberry Pi 5

[benchmark_offline.py](../scripts/benchmark_offline.py) выполняет настоящий
parser → Yandex resolver → SQLite cache → ORS adapter → OR-Tools → отчёты →
PNG renderer. Карточки Yandex, ответы ORS и PNG tiles синтетические;
реальных запросов нет. Справочник отключён, LLM отключён, возврат на базу,
10 минут обслуживания, solver limit 8 секунд. 6/10/15 уникальных заказов,
без временных окон. По уточнению владельца 04.12.2026 исторический максимум
реального маршрута — 15 остановок. Это рабочий диапазон benchmark, а не
новое ограничение приложения. Протокол 2 заменяет прежний план 6/20/50. Это benchmark обычного успешного сценария,
не модель всех возможных входных данных и не измерение провайдеров.

Для каждого размера 3 независимые пары cold/warm: cold — новая SQLite,
warm — та же SQLite после успешного cold. Каждый запуск — новый Python
процесс, свежие результаты маршрута, без очистки OS page cache.
18 запусков по умолчанию. Время wall и CPU относится к cmd_plan,
включая запись артефактов, renderer и закрытие mock clients, но без запуска Python, импортов и
генерации XLSX. RSS — максимальная резидентная память всего процесса
(включая imports); Linux KiB. Не выдавать её за cgroup memory или RAM хоста.
Сохраняются raw samples, медиана и максимум (не p95 при n=3),
время каждого stage, synthetic provider calls, source/outcome counts,
route summary, сохранность order_no/source_row/raw address в маршруте и приватном отчёте.
Happy-path quality flag показывает, приняты ли все синтетические адреса.
Матрица/геометрия и tile requests считаются по MockTransport;
Yandex — число batch и отдельных query, не реальных HTTP запросов браузера.
Нулевой live_external_requests относится к изолированному benchmark.
Не сравнивать его напрямую с живыми сетевыми замерами.

Запускать с проверенными [ARM64 pins](../requirements/arm64-py313.snapshot.txt)
в отдельном чистом checkout и прежнем изолированном venv.
Не запускать в действующем release. Подготовить новый каталог вне repo.
Из чистого окружения по [BUILD_REPRODUCIBILITY.md](BUILD_REPRODUCIBILITY.md)
внутри Bubblewrap --unshare-net, включая subprocess:

```bash
python -m pytest -q -rxX -o junit_family=xunit1 \
  tests/test_cod95_regressions.py::test_yandex_contract \
  --junitxml="$WORK/cod97-quality.xml"
python scripts/benchmark_offline.py --expected-sha "$(git rev-parse HEAD)" \
  --quality-junit "$WORK/cod97-quality.xml" --output "$WORK/cod97-offline"
```

$WORK — уже созданный приватный временный каталог вне checkout;
cod97-offline не должен существовать до запуска. Сверить exact SHA
с согласованным, не подставлять произвольный HEAD. Не использовать .env
сервисов, реальную БД, персональные данные или ключи API. Python socket guard
дополняет OS network namespace. Сохранить baseline.json и manifest
версий, фактического SHA, platform, host RAM/CPU/temperature/load/throttling
до/после; если Pi занят — отметить фоновые нагрузки, не выключать чужие сервисы.
Сравнивать только одинаковый protocol, fixture SHA, параметры, число повторов,
платформу и сопоставимую нагрузку. При изменении harness/protocol
перемерить обе версии. Проверить raw samples, а не только медиану.
Если любой запуск завершился ошибкой, отметить незавершённый benchmark,
не исключать неудобные samples и не подменять цифры. Защитный timeout
120 секунд на worker — не SLA и не критерий производительности.

## Контракт качества V2 (согласован 04.12.2026)

Из JUnit фактические case_id/resolver_status/route_outcome
сопоставляются с [регрессионным корпусом COD-95](REGRESSION_CORPUS.md).
Пропущенные или дублированные наблюдения — ошибка измерения.
На ранее измеренной матрице из 31 случая: 15 отрицательных (должны
блокироваться), 1 false accept (numbered-settlement-conflict),
2 unsafe review (territory-conflict, wrong-region); 4 общих расхождения
контракта, включая micro-omitted. Эти четыре расхождения подтверждены новым фактическим JUnit COD-97
(см. результаты ниже).

| Метрика | Согласованный критерий релиза |
|---|---|
| Автоматически принятые отрицательные cases | 0 из 15 (и 0 новых) |
| Отрицательные cases ошибочно допущены к review | 0 |
| Расхождения статуса/outcome с корпусом | 0; strict XFAIL сняты после исправления |
| Сохранность заказов | 100%, без потерь/дубликатов, исходные поля сохранены |
| Необработанные критичные точки | Не отправлять в ORS (COD-103/106) |
| Регрессии | 0 неожиданных FAIL/XPASS, восстановить 17 legacy OCR tests (COD-113) |
| Offline median wall, по каждому размеру/cache | Не более +20% к измеренной V1 при тех же параметрах |
| Offline maximum peak RSS | Не более +25% к измеренной V1; отдельно проверить cgroup memory относительно лимита DEV |
| Warm cache | Не повторять поиск стабильных verified адресов без причины |
| Деградация | Сетевой сбой ≠ not_found; не терять отчёт; геометрия fallback явно обозначена |

Проценты — согласованный владельцем допустимый регрессионный бюджет
при сопоставимых условиях, **не измеренная скорость V2 и не SLA**.
Проверить соблюдение каждого порога на приёмке COD-115.
Сетевую задержку и время UI оценивать отдельно; p95/SLA без достаточной
выборки не объявлять. Отдельно измерять качество и CPU, потому что solver
имеет time budget, а не фиксированное число итераций.

## Live smoke: ограниченный сценарий на приёмке COD-115

Проверено 04.12.2026 по публичной документации ORS:
https://openrouteservice.org/restrictions/ — 3500 пар origin × destination
для обычной матрицы и максимум 50 waypoints для directions. Текущий код
матрицы использует (N+1)^2, геометрия — N+1 open или N+2 с возвратом.
Для рабочего максимума 15 остановок матрица содержит 256 пар,
геометрия — 16/17 waypoint. Это ниже указанных публичных пределов;
доступность запросов по конкретному ключу отдельно не доказана.
Это опубликованные ограничения, не подтверждение доступной квоты ключа;
актуальный API hostname в коде api.heigit.org, документация
https://playground.heigit.org/. Не проверять предел ошибочными запросами
на общем ключе. Обработка крупных маршрутов — COD-111/114.

На DEV при приёмке V2 в COD-115 (сверить фактически deployed SHA
с согласованным кандидатом; deployment отдельно согласовать) — максимум
одна пара cold/warm из шести публичных объектов (адреса проверены владельцем
или по открытым картам), без квартир, телефонов, персональных данных.
Сохранять отдельный результат с фактическим deployed SHA, условиями,
wall time, stage timings если поддерживаются, лог-корреляцией, счётчиками
реально измеримых запросов (Matrix/Directions HTTP попытки, Yandex lookup
attempts, tiles если видны; неизвестные = null, не 0). Не утверждать
cold, если адреса уже были в cache: использовать ранее не встречавшиеся
публичные объекты либо пометить cache state unknown. Не очищать действующую
DEV SQLite. Проверить все шесть заказов, UI и map, отсутствие неожиданных
review/reject; фактические проблемы не скрывать. Production приоритетен,
общая ORS quota. Обычный ожидаемый расход 2 Matrix + 2 Directions HTTP
запроса за пару; с предусмотренными V1 retries максимум 12 ORS HTTP попыток.
Если доступен read-only остаток квоты, сверить перед запуском. Не повторять failed smoke,
остановить на 401/403/429 или иных provider errors. Не выполнять live
10/15 в рамках этого smoke, нагрузочный тест и не менять лимиты/ключи/сервисы. Если нельзя
безопасно выполнить или доступная квота недостаточна — указать блокер,
сохранить прежнее COD-94 evidence как отдельное историческое измерение,
не называть новый live smoke пройденным.

## Результаты

### Измеренный baseline 04.12.2026

Tested source SHA: `c004d32960f55397f0c2df82c69f3cd5a74763a3`.
Base integration/v2: `682e3ed4f091687811a21d04a23c8c8f5d681b6e`.
[Linear COD-97](https://linear.app/codexteam/issue/COD-97/016-bazovye-metriki-i-kontrakt-kachestva-v2),
отчёт 8de0d2c6-67e7-4ed2-b1ae-ddbe5af5f1f3 и четыре файла в Resources.
Независимо проверены содержимое всех четырёх вложений, SHA-256 baseline,
derived summary и JUnit относительно manifest, хеши трёх generated fixtures,
39 сторонних pins, все 18 samples и пересчитанные агрегаты, 31 JUnit
наблюдение относительно корпуса и baseline. Повторный запуск на хосте
ChatGPT не выполнял.

Raspberry Pi ARM64, Linux 6.8.0-1068-raspi, CPython 3.13.14,
OR-Tools 9.15.6755, pytest 9.2.0, httpx 0.28.1, Pillow 12.3.0,
openpyxl 3.1.5, Bubblewrap 0.9.0 --unshare-net. pip check PASS.
39 сторонних pins совпали; distribution courier-router не установлен
в тестовом venv, импорт непосредственно из candidate source.
Сторонние сервисы работали: доступная RAM 10.73→10.71 GB,
температура 57.1→60.9°C, throttled=0x0 до/после, load average
1.65/1.64/1.48→2.18/1.97/1.65.

| Проверка | Результат |
|---|---|
| compileall | PASS, exit 0 |
| Benchmark unit tests | 5 PASS |
| COD-95 address JUnit | 27 PASS, 4 XFAIL |
| Полный допустимый набор | 515 PASS, 7 XFAIL, 17 deselected |
| Неожиданные FAIL/XPASS финального прогона | 0 |

Первый full-suite в read-only checkout: 508 PASS, 4 FAIL, 7 XFAIL,
20 deselected (запрещена запись синтетических файлов и слишком широкий
фильтр). Промежуточный writable run: 512 PASS, 7 XFAIL, 20 deselected.
Канонический итог получен в disposable writable checkout того же SHA
с точным фильтром 17 legacy items, exit 0, без правок кода.
17 исключённых тестов остаются непроверенными.

Protocol 2, 18 successful runs, 3 samples на группу.
Числа ниже: median / max. Wall и CPU в секундах, RSS в KiB.

| Stops/cache | Wall | CPU total | Peak RSS |
|---|---:|---:|---:|
| 6 cold | 8.447 / 8.542 | 8.346 / 8.369 | 103368 / 103468 |
| 6 warm | 8.305 / 8.321 | 8.267 / 8.269 | 101084 / 103344 |
| 10 cold | 8.512 / 8.668 | 8.319 / 8.483 | 101376 / 103520 |
| 10 warm | 8.376 / 8.411 | 8.316 / 8.397 | 101072 / 103336 |
| 15 cold | 8.542 / 8.577 | 8.306 / 8.408 | 103324 / 103392 |
| 15 warm | 8.366 / 8.371 | 8.342 / 8.360 | 103000 / 103328 |

Stage timing median / max, milliseconds:

| Stops/cache | Parse | Geocode | Diagnostics | Depot | Matrix | Optimization | Geometry | Render |
|---|---:|---:|---:|---:|---:|---:|---:|---:|
| 6 cold | 9.6/10.8 | 122.7/135.0 | 2.1/2.3 | 0.2/0.2 | 127.6/204.2 | 8011.3/8012.1 | 1.1/1.2 | 166.4/168.2 |
| 6 warm | 8.6/9.7 | 6.0/6.2 | 1.7/1.9 | 0.2/0.2 | 117.5/131.9 | 8010.8/8011.5 | 1.1/1.2 | 153.9/155.4 |
| 10 cold | 10.0/16.5 | 164.0/201.1 | 2.9/3.5 | 0.3/0.4 | 167.5/236.3 | 8014.1/8029.2 | 1.1/1.2 | 159.9/166.5 |
| 10 warm | 10.2/12.0 | 12.5/12.8 | 2.7/2.8 | 0.4/0.4 | 156.2/184.6 | 8014.8/8019.7 | 1.2/1.2 | 170.1/173.9 |
| 15 cold | 12.0/12.8 | 201.7/209.9 | 3.7/3.8 | 0.3/0.3 | 156.7/164.3 | 8012.3/8012.8 | 1.2/1.6 | 157.1/159.7 |
| 15 warm | 12.6/12.7 | 14.1/17.1 | 3.1/3.1 | 0.2/0.2 | 138.2/143.6 | 8011.5/8013.6 | 1.2/1.6 | 176.1/184.0 |

Parse измерен; импорт Python/старт процесса и генерация входного XLSX
не входят в замер. Отдельное время пользовательской загрузки не измерено.
Все 18 запусков сохранили заказы, исходные поля, отчёты и PNG.
Cold: 9 mock Yandex batches, 93 queries суммарно; warm: 0 batches/queries,
N/N из SQLite. Всего 18 matrix, 18 directions, 720 mock tiles.
Live external requests = 0. Warm сокращает geocode на 92–95%,
wall на 1.6–2.1%. Optimization ~8.01 s во всех группах из-за 8-секундного
solver budget; это доминирующий этап данного offline сценария.
В COD-112/114 изучить сокращение бюджета и влияние на качество решения,
не менять лимит/целевую функцию только ради времени.
Пороги +20% wall/+25% RSS согласованы 04.12.2026, не SLA.

Фактические адресные outcomes: 11 accepted, 7 review, 12 blocked_mismatch,
1 blocked_outside. Из 15 ожидаемых блокировок: 12 корректных,
1 false accept (numbered-settlement-conflict), 2 unsafe review
(territory-conflict, wrong-region). Четвёртое расхождение — избыточная
блокировка micro-omitted. Quality gate=false; известные дефекты V1,
не результат успешной приёмки V2.

Артефакты Resources (SHA-256):
- baseline.json: `4480cb8ca03ff2e7cc9ef79a1e17894ff21491fd969de4fed3be794009205b26`
- derived-summary.json: `14865b5bfae30263aa78736c3cbae3014358f12b7b6a2da046af215e190908c5`
- COD95 JUnit: `24de757985a4454e9f5fb4fb28e20e46002877be4194dff294e9ff0cfd977dca`
- environment manifest: `4f9dcabf88df54abc9736859fb9afdc9bd7084be3ac3aa3e50a4f86de234b59e`

### Live DEV — отдельный результат, не выполнен

По read-only отчёту агента фактически развёрнут V1 SHA
`72a36c60dd53c9059935e97fe04fe660ff437223`, 22 source files
совпадают с ним; /health HTTP 200 (5.5 ms), DEV tunnel active.
Это другой SHA, не offline candidate. Live route не запускался:
остаток общей с production ORS-квоты нельзя подтвердить read-only.
Route latency, геокодирование, API-счётчики и карта = not measured (null).
Ключи, cache и сервисы не менялись. Не выдавать health за live route PASS.
Решение владельца 04.12.2026: перенести обязательный live smoke на
[COD-115](https://linear.app/codexteam/issue/COD-115/051-polnaya-regressiya-i-priyomka-v2-na-dev),
после согласования доступа/квоты, с фиксацией exact deployed SHA,
сохранности шести заказов, геокодирования, карты и времени холодного/тёплого
запусков. Фактический live PASS остаётся обязательным для COD-115;
перенос не является результатом теста и не разрешает deployment.
COD-97 принимает измеренный offline baseline и согласованный контракт;
закрытие после объединения PR #42 по отдельной команде владельца.

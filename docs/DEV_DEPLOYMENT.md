# DEV на Raspberry Pi 5 — проектная схема

Статус: **план, не инструкция о фактически работающем окружении** (03.12.2026).
Решения и evidence — COD-92; подготовка сборки — COD-93; развёртывание — COD-94.
Точные частные параметры и результаты проверок хранятся в Linear.
Production остаётся на VPS; его сервисы, конфигурацию и сетевые ресурсы не меняем.

## Архитектура

Браузер → HTTPS Cloudflare Access → выделенный Cloudflare Tunnel →
cloudflared на Raspberry Pi 5 (ARM64) → FastAPI/Uvicorn на loopback.

- Отдельный постоянный DEV hostname, remotely-managed named tunnel,
  connector/service и секрет. Существующие туннели и DNS-записи не переиспользуем.
- Access self-hosted application с allow только для согласованных пользователей,
  deny по умолчанию. Настроить Access **до публикации** маршрута; включить
  проверку Access JWT на стороне cloudflared для нужных teamName и AUD.
  Сохранить вход в самом Courier Router. Клиентский VPN/WARP не требуется.
- Начальный транспорт HTTP/2: при обследовании TCP 7844 и DNS доступны,
  UDP/QUIC не проверен. Не менять существующую маршрутизацию ради QUIC.
  Повторить проверку на Pi перед подключением.
- Origin слушает только loopback (предлагаемый порт 8101, проверить повторно).
  Внешний HTTPS, `WEB_HTTPS_ONLY=1`. Без входящего port forwarding и публичного
  FastAPI. Cache bypass для всего DEV hostname. Проверить тайм-ауты прокси
  при синхронном построении маршрута.
- Hostname, разрешённые identities и Cloudflare write permissions должны быть
  подтверждены отдельно перед созданием ресурсов.

## Релиз, зависимости и изоляция

Первый DEV release — точный коммит тега v0.3.0, а не текущий HEAD рабочего дерева.
Проверить тег, SHA и manifest перед сборкой по [процессу COD-93](BUILD_REPRODUCIBILITY.md). Отдельный каталог релиза, Python 3.13
venv, Playwright Chromium ARM64 cache, Poppler и Tesseract rus+eng.
Не разделять venv, browser cache или writable source с рабочим checkout.
Для production x86_64 нужна отдельная проверка зависимостей и сборки;
успешный тест ARM64 её не заменяет.

Предлагаемые независимые ресурсы (проверить наличие/права до установки):

| Ресурс | Назначение |
|---|---|
| `courier-router-dev.service` | отдельный systemd unit и Unix user/group |
| `/opt/courier-router-dev/releases/<sha>` | неизменяемый релиз и venv |
| `/etc/courier-router-dev/` | DEV-only env, секреты вне Git |
| `/var/lib/courier-router-dev/` | SQLite, пользователи, uploads, история, справочник |
| `/var/cache/courier-router-dev/` | Playwright cache |
| `/var/log/courier-router-dev/` | логи |
| `/var/backups/courier-router-dev/` | резервные копии DEV |
| выделенный cloudflared unit | отдельный principal, токен и маршрут |

Не использовать production DB, uploads, историю, cookie secret, credentials,
writable dictionary или учётные записи. Все пути конфигурации — явные абсолютные:
DB_PATH, WEB_USERS_PATH, WEB_RUNS_PATH, ADDRESS_DICTIONARY_DIR,
COURIER_LOG_FILE, PLAYWRIGHT_BROWSERS_PATH. Новый WEB_SESSION_SECRET.
Сервису — только необходимые права на запись, read-only release, UMask=0077,
ProtectSystem=strict, ProtectHome, PrivateTmp, NoNewPrivileges и ограничение
доступа к чужим данным. Проверить совместимость ограничений с Chromium и OCR.
Connector должен иметь доступ только к нужной конфигурации и loopback origin,
а не к DEV-данным и ключам приложения.

Предварительный бюджет приложения: CPUQuota=200%, MemoryHigh=3G,
MemoryMax=4G, MemorySwapMax=0, TasksMax=128, CPUWeight=20, IOWeight=20.
Это стартовые значения для проверки, не результаты нагрузочных тестов.
Общий DEV disk budget 20 GiB — операционный лимит, не hard quota.
Ограничить retention, размер uploads, логи и временные файлы; сохранять
резерв ресурсов для остальных сервисов. Перед запуском проверить свободный
диск, RAM, температуру, cgroup v2 и порт; при деградации остановить только DEV.
Полные тесты и профилирование проводить отдельно от обслуживания приложения.

## Порядок развёртывания (после разрешения)

1. COD-92: завершить review архитектуры; COD-93: воспроизводимая сборка и проверки.
   Согласовать hostname, Access identity, права создания ресурсов и отдельные
   credentials/квоты внешних API. Проверить отсутствие конфликтов.
2. Собрать pinned release, новый venv и browser cache; проверить зависимости,
   импорт исходников, pip check, pytest и синтетический offline pipeline.
   Не использовать GitHub Actions. Пакеты ОС менять только в согласованном scope.
3. Подготовить отдельные каталоги, env, пользователя и unit. Запустить origin
   только на loopback; проверить /health, login, ожидаемый release SHA и права.
4. Создать Access application/policy, отдельный tunnel/connector; только после
   этого опубликовать hostname с origin-side JWT validation и cache bypass.
   Секреты не помещать в аргументы/логи/публичную документацию; использовать
   защищённые файлы или поддерживаемый механизм systemd credentials.
5. Проверить HTTPS с iPhone при действующем VLESS и с мобильной сети:
   анонимный доступ блокируется, разрешённый пользователь проходит Access
   и login, cookie Secure; авторизованные данные не кешируются CDN.
6. Синтетический XLSX → маршрут → карта → ручное редактирование; проверить PDF/OCR,
   логи, ресурсы, изоляцию, сохранение данных и повторный запуск. V1 не имеет
   встроенного offline provider switch: тестовые заглушки работают в тестах,
   а не в обычном веб-сервисе. Live Yandex/ORS/tiles использовать ограниченно,
   только синтетические данные и отдельные согласованные ключи/квоты.
   Зафиксировать реальные проверки, SHA, состояния сервисов и ограничения.
   Сравнить production и остальные сервисы до/после; не перезапускать их.

## Остановка и откат

При ошибке остановить только выделенный DEV unit и его connector;
при необходимости отключить только DEV hostname route. Не менять общий DNS,
существующие туннели, firewall, VLESS или production. Откат — к предыдущему
проверенному DEV release с его окружением; восстановление DEV snapshot
только при подтверждённой необходимости и совместимости данных.
Проверка отката и реальная готовность фиксируются в COD-94. Никакие ресурсы
не считаются созданными на основании этого плана.

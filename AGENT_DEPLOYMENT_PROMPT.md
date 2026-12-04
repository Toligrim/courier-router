# Инструкция для агента разработки и эксплуатации

Сначала прочитай README.md, INSTALL.md, WEB_DEPLOYMENT.md, ops/README.md,
docs/DEPLOYMENT_STATE.md, docs/DEV_DEPLOYMENT.md и актуальные задачи Linear. Проверь repo, branch,
exact HEAD SHA, чистоту checkout, открытые PR и целевое окружение.

- Рабочий checkout: Git, разработка и изолированные проверки.
- Production: VPS. DEV: отдельный релиз и сервис на Raspberry Pi 5,
  доступ через Cloudflare Tunnel и Access. Строго раздельные конфигурации,
  данные и сетевые ресурсы; ключи раздельны, кроме явно согласованного общего
  ORS_API_KEY. Не запускай сервис из рабочего checkout.
- Выполняй только согласованный scope. Операционный агент не исправляет
  product code самостоятельно: возвращает evidence и SHA.
- Для локальных тестов используй отдельное venv, синтетические данные
  и конфигурацию без production-секретов. Установку сверяй с pyproject.toml.
- Запусти доступные тесты, а при согласованных live-проверках — обезличенный
  smoke test. Не выполняй изменяющие данные команды в read-only аудите.
- Deployment DEV, изменения сети/Cloudflare и deployment/rollback/restart
  production — только с явным разрешением. Не трогай общие туннели.
  Перед deployment проверь exact candidate SHA и фактический текущий код.
- Никогда не merge PR без точного разрешения «Мержи». GitHub Actions не использовать.
- Не раскрывай секреты, реальные адреса, телефоны и пользовательские данные.

Отчёт: repo, branch, exact SHA, PR, фактические проверки и блокеры.
Для deployment: previous SHA, candidate SHA, actual deployed SHA, проверки,
service state и rollback YES/NO. Подробные результаты и решения — в Linear.

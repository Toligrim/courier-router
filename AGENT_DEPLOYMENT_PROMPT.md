# Инструкция для агента разработки и эксплуатации

Сначала прочитай README.md, INSTALL.md, WEB_DEPLOYMENT.md, ops/README.md,
docs/DEPLOYMENT_STATE.md и актуальные задачи Linear. Проверь repo, branch,
exact HEAD SHA, чистоту checkout, открытые PR и целевое окружение.

- Рабочая машина: Git, разработка и изолированные проверки; не постоянный сервер.
- DEV/production: VPS, строго раздельные сервисы, конфигурации и данные.
- Выполняй только согласованный scope. Операционный агент не исправляет
  product code самостоятельно: возвращает evidence и SHA.
- Для локальных тестов используй отдельное venv, синтетические данные
  и конфигурацию без production-секретов. Установку сверяй с pyproject.toml.
- Запусти доступные тесты, а при согласованных live-проверках — обезличенный
  smoke test. Не выполняй изменяющие данные команды в read-only аудите.
- Deployment/rollback/restart production — только с явным разрешением.
  Перед deployment проверь exact candidate SHA и фактический текущий код.
- Никогда не merge PR без точного разрешения «Мержи». GitHub Actions не использовать.
- Не раскрывай секреты, реальные адреса, телефоны и пользовательские данные.

Отчёт: repo, branch, exact SHA, PR, фактические проверки и блокеры.
Для deployment: previous SHA, candidate SHA, actual deployed SHA, проверки,
service state и rollback YES/NO. Подробные результаты и решения — в Linear.

# Состояние окружений

Источник истины о коде — GitHub; требования, задачи, решения и evidence
инфраструктурных проверок — проект Courier Router v2 в Linear.
Фактическое состояние каждого окружения подтверждается на соответствующем хосте.

## Последняя известная картина (04.12.2026)

- Production: VPS, systemd, nginx, FastAPI на loopback. Точный deployed Git SHA
  остаётся UNKNOWN: при аудите обнаружено смешанное окружение кода и venv.
  Наличие проверенного релиза в GitHub не означает, что он развёрнут.
- Контрольная точка исходников V1: тег `v0.3.0`, commit
  `72a36c60dd53c9059935e97fe04fe660ff437223`. Патч apartment-marker
  перенесён в GitHub через PR #36. Регрессионные проверки кандидата
  подтверждены в COD-90; полный production redeployment не выполнялся.
- DEV: Raspberry Pi 5 (ARM64), отдельный `courier-router-dev.service`,
  loopback `127.0.0.1:8101`, выделенный Cloudflare Tunnel HTTP/2 и Access.
  Фактически развёрнут V1 `72a36c60dd53c9059935e97fe04fe660ff437223`,
  а не HEAD integration/v2. По отчётам COD-94: 483 pytest passed, отдельный
  offline subset 3 passed, Chromium/OCR/health/login, Secure/HttpOnly cookie,
  stop/start. После снятия ограничения egress пройден локальный synthetic
  XLSX → Yandex 3/3 → ORS Matrix/Directions → карта → edit/save/reload;
  ORS build/edit HTTP 200 без retries. Внешний вход с iPhone LTE+VLESS
  подтверждён владельцем до финального restart; анонимный внешний доступ
  блокируется Access. Cloudflare API readback подтверждает healthy tunnel,
  JWT validation и cache bypass. Полный авторизованный маршрут через домен
  после restart, остаток общей ORS-квоты и полный rollback не проверены.
  Обычный исходящий доступ Pi, общий ORS key по решению владельца; отдельные
  DEV данные, остальные секреты и лимиты. Retention 14 суток — dry-run,
  без автоматического удаления. См. [эксплуатацию DEV](DEV_DEPLOYMENT.md).
- Рабочий checkout и DEV release должны быть независимы. Не запускайте
  production или DEV из изменяемого рабочего дерева.
- Резервные копии production имеются по аудиту; проверенное восстановление и
  внешняя копия не подтверждены. Необходимо учитывать код, venv, systemd overrides
  и данные. Идентификация исходного alias перед миграцией остаётся отдельной
  задачей COD-121; она не препятствует DEV на синтетических данных.

Исторический аудит COD-88 выполнен на состоянии GitHub main
`b4b1666b0fc712ab61c99834bce0b94aeb1f8cd4`. Его выводы о старом
production-патче не следует трактовать как актуальное состояние исходников.
Точные параметры хостов, SSH, пути, доказательства аудитов и решения
хранятся в Linear (COD-88–91, DEV — COD-92/COD-94). Репозиторий публичный:
не помещайте сюда секреты и детальную инвентаризацию частной инфраструктуры.

После каждого разрешённого изменения обновляйте этот документ и
соответствующую задачу Linear, фиксируя дату, проверенный SHA или UNKNOWN,
проверки, состояние сервисов и rollback. Перед deployment повторяйте live-check.

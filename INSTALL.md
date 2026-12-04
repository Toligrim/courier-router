# Локальная установка и разработка

Рабочая машина используется для Git, разработки и изолированных проверок.
Production размещается на VPS. На Raspberry Pi 5 планируется отдельный DEV-сервис
с собственным релизом и данными; см. [ops/README.md](ops/README.md) и
[проектную схему DEV](docs/DEV_DEPLOYMENT.md).
Требования Python и пакетов определяет `pyproject.toml`. Для PDF нужны Poppler
и Tesseract с русским языком, для Яндекс Карт — Playwright Chromium.
Docker нужен только для необязательного локального OSRM.

## 1. Получить исходники

Выберите новый рабочий каталог. Не перезаписывайте существующий checkout.

```bash
git clone https://github.com/Toligrim/courier-router.git
cd courier-router
git remote -v
git branch --show-current
git rev-parse HEAD
git status --short
```

Перед работой сверьте ветку и полный SHA с GitHub.

## 2. Создать виртуальное окружение

Следующие команды — обычная локальная установка, не pinned release build.
Для DEV/release используйте [воспроизводимую сборку](docs/BUILD_REPRODUCIBILITY.md).

```bash
python3.13 -m venv .venv
source .venv/bin/activate
python -m pip install --upgrade pip setuptools wheel
pip install -e '.[dev]'
python -m playwright install --with-deps chromium
```

Проверка архитектуры и OR-Tools:

```bash
uname -m
python -c "import platform; print(platform.machine())"
python -c "from ortools.constraint_solver import pywrapcp; print('OR-Tools OK')"
```

Архитектура должна соответствовать рабочей машине; ожидается `OR-Tools OK`.

## 3. Настроить секреты

```bash
cp .env.example .env
nano .env
```

Для самого простого рабочего режима нужен:
- `ORS_API_KEY`

Оставить:
- `GEOCODER=yandex`
- `ROUTER=ors`
- `LLM_PROVIDER=none`

Геокодирование выполняют Яндекс Карты через Chromium. Ключи DaData не нужны,
обращения к DaData не выполняются. LLM можно включить после базовой проверки.

## 4. Инициализировать БД

```bash
courier-route doctor
```

Команда сама создаст SQLite-файл и таблицы. Запускайте только в изолированном локальном окружении; не используйте production-конфигурацию или данные.

## 5. Проверить фиксированный depot

```bash
courier-route geocode-depot
```

Команда покажет найденный адрес и координаты для:
`проспект Костюшко, 2, Санкт-Петербург`.

Проверьте координаты вручную. После проверки лучше записать их в `.env`:
`DEPOT_LAT=...`
`DEPOT_LON=...`

Тогда depot больше не зависит от внешнего геокодера.

## 6. Создать тестовый Excel

```bash
python scripts/make_sample_xlsx.py
```

Получится:
`data/input/sample.xlsx`

## 7. Построить маршрут

```bash
courier-route plan data/input/sample.xlsx \
  --date 2026-09-08 \
  --depart 10:00 \
  --end depot \
  --output data/output/sample
```

Проверить:
- `data/output/sample/itinerary.txt`
- `data/output/sample/route.json`
- `data/output/sample/route.png`
- `data/output/sample/geocoding-report.json`

## 8. Боевой Excel

Просто положить файл в `data/input/`:

```bash
courier-route plan data/input/route.xlsx \
  --date 2026-09-08 \
  --depart 10:00 \
  --end depot \
  --output data/output/2026-09-08
```

Если окно пустое, оно считается равным всей смене.
По умолчанию время обслуживания одной точки — 10 минут.

## 9. Локальный OSRM — второй этап

Сначала убедитесь, что cloud MVP полностью работает.

Затем:

```bash
bash docker/osrm/download-nwfd.sh
bash docker/osrm/preprocess.sh
docker compose -f docker/compose.osrm.yml up -d
```

Проверка:

```bash
curl http://127.0.0.1:5000/nearest/v1/driving/30.3,59.9
```

После этого изменить `.env`:

```text
ROUTER=osrm
OSRM_URL=http://127.0.0.1:5000
```

И повторить `courier-route plan`.

`download-nwfd.sh` загружает экстракт Северо-Западного ФО. Для постоянной
эксплуатации рекомендуется позже вырезать только Санкт-Петербург и Ленобласть через
osmium, чтобы уменьшить preprocessing и объём данных.

## 10. LLM-режим

Он нужен не всегда. Включать только после базового запуска.

OpenAI:

```text
LLM_PROVIDER=openai
OPENAI_API_KEY=...
OPENAI_MODEL=gpt-5.6-luna
```

Anthropic:

```text
LLM_PROVIDER=anthropic
ANTHROPIC_API_KEY=...
ANTHROPIC_MODEL=claude-sonnet-5
```

LLM вызывается только если основной геокодер не дал достаточно точного результата.
В LLM передаются район и адрес; телефон, номер оплаты и сумма не передаются.

## 11. Тесты

```bash
pytest -q
```

## 12. Веб-интерфейс

Для локального запуска см. [WEB_DEPLOYMENT.md](WEB_DEPLOYMENT.md). Постоянный
веб-сервис и его обновления описаны в [ops/README.md](ops/README.md).
Не устанавливайте production-службы на рабочую машину. DEV на Raspberry Pi
разворачивается отдельно от рабочего checkout по согласованному плану.

## Важные ограничения

1. ORS/OSRM ETA не содержит актуальные дорожные пробки.
2. Низкоточная геокодировка не должна молча приниматься как правильный дом.
3. Стандартные OSM tiles используются только как небольшой online basemap.
   Не делать массовый offline download с tile.openstreetmap.org.
4. Яндекс Карты/ORS/LLM требуют интернет; с локальным OSRM уже известные координаты можно
   оптимизировать без routing API.
5. Текущая версия считает `Забор` и `Отвоз` независимыми заданиями. Shipment-пары
   предусмотрены в модели, но автоматическое связывание по номеру заказа отключено,
   пока бизнес-семантика не подтверждена.

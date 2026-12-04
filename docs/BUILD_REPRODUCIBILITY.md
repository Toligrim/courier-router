# Воспроизводимая сборка и проверка V2

COD-93. Базовый релиз v0.3.0, commit
`72a36c60dd53c9059935e97fe04fe660ff437223`.
Ветка integration/v2 создана от этого коммита. Main и тег V1 не изменяем
при разработке V2. Каждый change — узкая feature/fix/docs/build ветка и PR
в integration/v2; merge только по явной команде владельца «Мержи».
GitHub Actions не используем.

## Проверенный базовый набор

03.12.2026 на Linux ARM64 / Ubuntu 24.04.4 / CPython 3.13.14:
483 pytest passed (один Starlette warning), pip check и offline pipeline,
Playwright Chromium, временный loopback /health и /login.
Pytest/Chromium smoke запускались в отдельном network namespace.
Внешние геокодинг/routing API не вызывались.

[Снимок окружения](../requirements/arm64-py313.snapshot.txt) — 40 строк
pip freeze --all из проверенного прогона, локальная ссылка на пакет заменена
на courier-router==0.3.0. SHA-256:
`32ff0ca633922aa6755c591df2b668b560d80bf7c22e322e69502152228a88ca`.
[Build pins](../requirements/build-py313.txt) фиксируют инструменты сборки.
Это точные версии для проверенного ARM64 baseline, не hash-locked mirror
индекса и не утверждение о совместимости x86_64 или Python 3.14.
Обновление pins — отдельный PR с повторной проверкой и evidence.
Для нового project version сравнивать его с метаданными candidate, а
не менять версию только ради совпадения со старым снимком.

Playwright dist 1.65.3, bundled CLI/driver 1.65.2, Chromium 159.0.8154.6
revision 1255 ARM64; Poppler 24.02.0; Tesseract 5.3.4, eng+rus.
Системные пакеты и браузер проверять фактически, а не только по pip.
Сборка x86_64 и её платформенный набор остаются обязательными перед
production-кандидатом; не переносить этот snapshot как проверенный x86_64 lock.

Обычные две сборки V1 дали разные wheel SHA-256. При фиксированных
build tools и SOURCE_DATE_EPOCH две свежие сборки через git archive совпали
(исторический SHA-256
`fbebc1de17dab6dac5d521752a781c85d0364cf008f5d5f140350e6f3e9ddbba`).
Этот хеш относится к тому прогону, не ко всем последующим сборкам.
Ниже — предлагаемый проверяемый процесс; точные результаты его выполнения
фиксируются отдельно для каждого candidate.

## Изолированная сборка

Выполнять на рабочей машине в отдельном чистом clone, **не в release
действующего сервиса**. Не использовать production env, HOME/cache/данные.
Перед запуском сверить remote, exact approved policy SHA и candidate SHA
с GitHub. Для первого DEV candidate — именно peeled tag v0.3.0; актуальные
build pins/инструкции читаются из проверенного integration/v2 checkout,
а не из более старого тега. Никаких грязных деревьев.

В Bash, из чистого checkout проверенного build policy commit:

```bash
set -euo pipefail
POLICY="$(git rev-parse HEAD)"
REPO="$(git rev-parse --show-toplevel)"
test -z "$(git status --porcelain --untracked-files=all)"
CANDIDATE=72a36c60dd53c9059935e97fe04fe660ff437223
test "$(git rev-parse "$CANDIDATE^{commit}")" = "$CANDIDATE"
test "$(git rev-parse 'v0.3.0^{commit}')" = "$CANDIDATE"
test "$(uname -m)" = aarch64
test "$(python3.13 -c 'import platform; print(platform.python_version())')" = 3.13.14
WORK="$(mktemp -d)"
git show "$POLICY:requirements/arm64-py313.snapshot.txt" > "$WORK/snapshot.txt"
git show "$POLICY:requirements/build-py313.txt" > "$WORK/build-pins.txt"
grep -v '^courier-router==' "$WORK/snapshot.txt" > "$WORK/dependencies.txt"
mkdir -p "$WORK"/{home,cache,browsers,src-a,src-b,wheel-a,wheel-b,smoke}
export HOME="$WORK/home" XDG_CACHE_HOME="$WORK/cache"
export PLAYWRIGHT_BROWSERS_PATH="$WORK/browsers"
export PYTHONNOUSERSITE=1
unset PYTHONPATH PYTHONHOME
export SOURCE_DATE_EPOCH="$(git show -s --format=%ct "$CANDIDATE")"
python3.13 -m venv "$WORK/build"
"$WORK/build/bin/python" -m pip install --no-cache-dir --no-deps -r "$WORK/build-pins.txt"
"$WORK/build/bin/python" -m pip check
for kind in a b; do
  git archive "$CANDIDATE" | tar -xf - -C "$WORK/src-$kind"
  "$WORK/build/bin/python" -m pip wheel --no-cache-dir --no-deps \
    --no-build-isolation --wheel-dir "$WORK/wheel-$kind" "$WORK/src-$kind"
done
wheels_a=("$WORK/wheel-a/"*.whl)
wheels_b=("$WORK/wheel-b/"*.whl)
test "${#wheels_a[@]}" -eq 1
test "${#wheels_b[@]}" -eq 1
test -f "${wheels_a[0]}"
test -f "${wheels_b[0]}"
cmp "${wheels_a[0]}" "${wheels_b[0]}"
sha256sum "${wheels_a[0]}" "${wheels_b[0]}"

python3.13 -m venv "$WORK/runtime"
PY="$WORK/runtime/bin/python"
"$PY" -m pip install --no-cache-dir --no-deps -r "$WORK/dependencies.txt"
"$PY" -m pip install --no-deps "${wheels_a[0]}"
"$PY" -m pip check
"$PY" -m playwright install chromium
```

Не продолжать при изменившихся SHA, отсутствующей версии пакета, различии
wheel, ошибке зависимостей или недостатке ресурсов. Не подбирать другие
версии автоматически. Системные зависимости Chromium/OCR устанавливать
только после согласования. PyPI/CDN нужны на этапе подготовки, не тестов.

## Проверка установленного окружения

Из временного каталога вне checkout и без PYTHONPATH:

```bash
cd "$WORK/smoke"
"$PY" - "$WORK/snapshot.txt" <<'PYCODE'
import importlib.metadata as md
import pathlib
import sys
from packaging.utils import canonicalize_name
import courier_router
from ortools.constraint_solver import pywrapcp

expected = dict(
    (canonicalize_name(name), version)
    for name, version in (line.strip().split("==", 1)
                          for line in pathlib.Path(sys.argv[1]).read_text().splitlines())
)
actual = {canonicalize_name(d.metadata["Name"]): d.version for d in md.distributions()}
assert actual == expected, "Dependency snapshot mismatch"
assert pathlib.Path(courier_router.__file__).resolve().is_relative_to(
    pathlib.Path(sys.prefix).resolve()
), "Unexpected import source"
print("Exact dependency versions and installed source: OK")
PYCODE
"$WORK/runtime/bin/courier-route" --help
"$WORK/runtime/bin/courier-web" --help
"$PY" -m playwright --version
pdftotext -v
tesseract --version
tesseract --list-langs
```

Для V1 проверяется весь snapshot, включая версию проекта. При смене candidate
version обновить согласованное ожидание; не игнорировать отличия зависимостей.

Тесты исходников запустить в отдельной чистой распаковке candidate
(не в уже собранном дереве с build/egg-info). Проверить чистую временную
конфигурацию, пустые API keys и LLM_PROVIDER=none. Пример с Bubblewrap
(проверить поддержку на Pi; при недоступности namespace остановиться и
согласовать иной способ, не переключаться молча на сетевые тесты):

```bash
mkdir "$WORK/tests-src"
git -C "$REPO" archive "$CANDIDATE" | tar -xf - -C "$WORK/tests-src"
cd "$WORK/tests-src"
env -i PATH="$WORK/runtime/bin:/usr/bin:/bin" HOME="$HOME" \
  XDG_CACHE_HOME="$XDG_CACHE_HOME" PLAYWRIGHT_BROWSERS_PATH="$PLAYWRIGHT_BROWSERS_PATH" \
  PYTHONNOUSERSITE=1 LLM_PROVIDER=none \
  bwrap --unshare-net --bind / / --dev-bind /dev /dev --proc /proc \
  -- "$PY" -m pytest -q
```

Network namespace ограничивает сеть,
не является файловой sandbox; использовать только доверенный reviewed source
и отдельные synthetic inputs. Pytest использует исходники согласно
pyproject.toml; проверка импорта выше относится к установленному wheel.
Отдельно выполнить offline pipeline и headless Chromium set_content в той же
сетевой изоляции. Для loopback smoke поднять только временный courier-web
с уникальными DEV-only WEB_SESSION_SECRET/DB_PATH/WEB_USERS_PATH/WEB_RUNS_PATH,
свободным loopback port и отдельным логом, проверить /health, /login,
закрытый / и завершить только свой PID. Не вызывать реальные API.
Не публиковать секреты и временные пути.

## Manifest и передача релиза

Записать вне исходников и рядом с артефактом manifest (JSON или текст):
- exact source SHA, tag (если применим), build policy SHA, clean checkout,
  SOURCE_DATE_EPOCH, platform/architecture/OS, Python;
- имена wheel, SHA-256 обоих build, совпадение, SHA-256 snapshot и build pins,
  фактические версии установленного окружения (нормализованные имена, без путей);
- версии/revision браузера, системных компонентов, pip check, pytest count,
  offline pipeline, import provenance, loopback smoke, ошибки и ограничения.

Хеши policy files можно получить `sha256sum "$WORK/snapshot.txt" "$WORK/build-pins.txt"`.
Сохранить отчёт/manifest и проверенный wheel в согласованном защищённом
месте, затем удалить только созданный временный WORK. Не включать в артефакт
.env, ключи, БД, маршруты и логи с пользовательскими данными. Для COD-94
собрать/проверить окружение заново по manifest, не перемещать готовый venv
с абсолютными shebang paths. Развёртывание — отдельное разрешение.
См. [проект DEV](DEV_DEPLOYMENT.md) и [эксплуатацию](../ops/README.md).

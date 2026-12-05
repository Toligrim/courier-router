# COD-98 — контракт структурированного адреса V2

Статус: спецификация версии 1, не реализация. База анализа:
`c63f399cb4da36ddede79449b1c3077091904979` (integration/v2).
Задача [COD-98](https://linear.app/codexteam/issue/COD-98/021-specifikaciya-edinogo-strukturirovannogo-adresa).
Рабочий диапазон маршрута 6/10/15 остановок по COD-97; модель адреса от
размера маршрута не зависит. В COD-98 нет изменений runtime, БД или provider
API. Все примеры искусственные, не реальные маршрутные листы.

## 1. Почему нужна единая модель

В текущем V1 несколько источников интерпретации одного адреса:
[geocode.py](../src/courier_router/geocode.py) (нормализация, номер дома,
проверки Yandex/DaData), [yandex_maps.py](../src/courier_router/yandex_maps.py)
(токены, locality, извлечение и ranking), [address_dictionary.py](../src/courier_router/address_dictionary.py)
(собственный street_part, street_key, GAR contexts). [parsing.py](../src/courier_router/parsing.py)
создаёт Stop.address_raw и Stop.district из таблицы; district — зона курьера.
[storage.py](../src/courier_router/storage.py) использует строковый legacy key
из district + address, нижний регистр, ё→е, collapse whitespace. GeoPoint
и Stop описаны в [domain.py](../src/courier_router/domain.py).
Текущий Yandex resolver_version=7, GAR normalizer_version=3. Это исторические
значения базы, не инструкция использовать их в новом коде.

Проблемы: split/token heuristics теряют часть контекста и числовые имена,
отсутствие слова бывает признано конфликтом, а явный конфликт региона —
неполнотой; зона может попасть в поисковый запрос. COD-95/97 измерили четыре
расхождения из 31 адресного случая: micro-omitted, territory-conflict,
numbered-settlement-conflict, wrong-region. См. [корпус](REGRESSION_CORPUS.md)
и [baseline](QUALITY_BASELINE.md). В V2 один тип компонентов используется
парсером, словарём, кандидатами, валидацией и cache, без повторного
угадывания адреса из плоской строки на каждом этапе.

## 2. Типы данных (нормативная модель, Python-подобные сигнатуры)

Это интерфейс для реализации COD-99+, а не готовый модуль. Имена полей
стабильны в пределах version=1; сериализация JSON использует строки enum,
null для отсутствующего value, массивы для последовательностей.
Поля original и evidence остаются приватными.

```python
Source = Literal["input", "gar", "provider", "manual", "legacy", "context"]
State = Literal["known", "missing", "ambiguous", "conflict", "absent"]
Confidence = Literal["explicit", "supported", "uncertain", "none"]

@dataclass(frozen=True)
class Evidence:
    source: Source
    ref: str | None           # internal GAR/provider ID, snapshot or rule ID
    span: tuple[int, int] | None  # [start, end), offsets in original text
    raw: str | None          # private source fragment
    rule: str | None         # stable rule identifier

@dataclass(frozen=True)
class Component[T]:
    value: T | None
    state: State
    confidence: Confidence
    evidence: tuple[Evidence, ...]
    alternatives: tuple[T, ...] = ()

@dataclass(frozen=True)
class NamedPlace:
    kind: str | None         # city, village, settlement, urban_settlement, ...
    name: str                # normalized comparison value, not display text

@dataclass(frozen=True)
class AddressComponents:
    schema_version: int
    original: str
    region: Component[NamedPlace]
    district_admin: Component[NamedPlace]
    settlement: Component[NamedPlace]
    parent_localities: tuple[Component[NamedPlace], ...]
    areas: tuple[Component[NamedPlace], ...]  # microdistrict, territory, snt, ...
    street: Component[NamedPlace]
    house: Component[str]
    block: Component[str]
    building: Component[str]  # строение
    litera: Component[str]
    flat: Component[str]      # кв/офис/помещение; flat_kind separately
    flat_kind: str | None
    entrance: Component[str]
    floor: Component[str]
    delivery_notes: tuple[str, ...]
    courier_zone: str
    unresolved: tuple[Evidence, ...]
    reason_codes: tuple[str, ...]
```

- original = неизменный Stop.address_raw, посимвольно после существующего
  импорта (не обещаем byte-for-byte исходного PDF/OCR/XLSX cell до импорта).
  Не менять raw при нормализации, выборе кандидата или кешировании. Поля
  телефона, номера заказа, оплаты, окна, access/comment остаются в Stop.
  Отображение сохраняет исходные данные для курьера.
- known: значение установлено в данном источнике; explicit означает
  написано, supported — подтверждено конкретным правилом/авторитетным
  контекстом, uncertain — предположение с evidence, не разрешение маршрута.
  Уверенность не вероятность и не provider score. Даже explicit в карточке
  не доказывает правильность карточки.
- missing: компонент не предоставлен/не распознан, value=null.
  absent: отсутствие компонента доказано источником с полным охватом
  (например проверенная идентичность здания без корпуса). Пропуск поля
  в поисковом сниппете, title или subtitle НЕ absent. Для missing/absent
  confidence=none/supported соответственно; absent требует evidence.
  Для known обязательны непустое value и evidence, confidence != none;
  uncertain не допускается как единственное доказательство совпадения.
  Для ambiguous/conflict нужны конкурирующие evidence/alternatives;
  confidence=uncertain. Неопределённый вид NamedPlace может иметь kind=null,
  но неизвестный различающий тип не считать совпавшим при построении ключа.
- ambiguous/conflict: value=null, альтернативы/исходные evidence не теряются.
  Одинаковые повторные компоненты объединяются, разные значения одного
  уровня не перезаписываются последним. unknown/неизвестное значение
  представлено missing + unresolved либо ambiguous; это не wildcard.
- Evidence span относится к original соответствующего источника; ссылки
  GAR/provider без offset допустимы только при явном provenance. Порядок
  evidence детерминирован; оригинальная подстрока не вычисляется из
  уже нормализованного текста. Для карточки original — её собственная
  строка (поля title/subtitle с сохранённой границей), не копия запроса.
- region — субъект, не произвольное слово «район»; district_admin —
  явно административный район, а courier_zone — неизменное поле district.
  settlement хранит тип+имя, parent_localities сохраняет явную вложенную
  географию в порядке от общего к частному. СПб как город федерального
  значения — отдельный субъект, не Ленинградская область; если указан
  вложенный населённый пункт, не заменить его на СПб. Для явного
  Санкт-Петербурга без вложенного поселения допустимы region и settlement
  с общей evidence; это специальное правило, не общее угадывание региона.
  Канонические kind: region — federal_city/oblast/republic/krai/autonomous_okrug/
  autonomous_oblast, district_admin — admin_district; settlement и parent_localities —
  city/village/settlement/urban_settlement/rural_locality либо null при неизвестном типе.
  areas: microdistrict/territory/snt/other (other сохраняет исходный тип в evidence,
  не является доказательством identity). street.kind — полное нормализованное
  русское название типа по STREET_TYPES и таблице синонимов. Имена в fixtures
  используют lowercase + ё→е; display сохраняется в evidence и original.
- areas — упорядоченная цепочка явно указанных мкр/территорий/СНТ и других
  локальных объектов. Сохранять различия kind и name, не сводить к одному
  множеству слов. Территория/СНТ может быть основным адресным контекстом
  без улицы; тогда не придумывать улицу. Без доказанной идентичности
  здания такой адрес не получает автоматический verified или building key.
- house, block, building, litera — разные строки, не числа. Слитная
  буква дома (12а) остаётся частью house, явное «литера А» — отдельное
  поле. Не считать их автоматически равными; сопоставить только по
  доказанной адресной идентичности. Номер «12/3» не разбирать как корпус;
  «12-14» не превращать в 12, 14 или интервал выбора.
- flat/entrance/floor и delivery_notes — детали доставки, не здания.
  flat_kind сохраняет apartment/office/premise; ничего не отправлять
  провайдеру и не использовать для building identity. Если несколько
  помещений указаны неоднозначно — сохранить alternatives/unresolved.
  Не терять номера в примечаниях, не считать их номерами дома.

## 3. Синтаксис и нормализация

Работаем с копией original, сохраняем spans до преобразований.
Unicode NFC (не бесконтрольный NFKC); trim/collapse whitespace и NBSP в
comparison/render copy; регистр и ё→е только в сравнении названий, не в
original. Замена ё/е сама по себе не доказательство уникальности:
при коллизии разных известных объектов неоднозначность сохраняется.
Нормализовать типографский дефис/тире внутри явно распознанного составного
номера (12–14 → 12-14); не удалять дефисы из всех имён. Не транслитерировать,
не смешивать латинские/кириллические похожие буквы, не удалять leading
zeros без доказанной эквивалентности. Unicode confusables, OCR исправления
требуют отдельного правила/evidence, неизвестные оставлять unresolved.

Разбор по ролям и границам, а не только по позиции или наличию цифр:
явные маркеры и составные номера, затем безопасно отделённые части,
затем ограниченные контекстные правила. Запятые/точки с запятой обычно
границы, но примечания могут их содержать. Никакого глобального удаления
токенов. «д» перед числовым номером — дом, перед именем в locality
контексте — деревня; если оба разбора возможны, ambiguous. «пл» — площадь
только в контексте улицы; после «литера» это значение литеры. «к» и «стр»
в компактном номере — отдельные роли только при полной грамматике.
Словарь синонимов должен быть ограниченным и версионированным:

| Роль | Примеры допустимых форм | Ограничение |
|---|---|---|
| Region | СПб, Санкт - Петербург; ЛО, Ленинградская обл | ЛО — целое слово; не префикс Ломоносова |
| Settlement | г/город, пос/посёлок, дер/деревня, с/село, пгт | сохранять тип и все части имени |
| Area | мкр/микрорайон, тер/территория, СНТ | разные типы не взаимозаменяемы |
| Street | ул/улица, пр-кт/пр-т/проспект, пер/переулок, пл/площадь, ш/шоссе, лн/линия | только улица, не литера или примечание |
| Building | д/дом, к/корп/корпус, стр/строение, лит/литера | не считать разные роли эквивалентными |
| Delivery | кв/квартира, оф/офис, пом/помещение, подъезд, этаж | исключаются из building query |

Сохранять числовые, порядковые и защищённые различители: 7-й/8-й посёлок,
15-я/16-я линия, Большая/Малая, Верхняя/Нижняя. Нормализация окончания
порядкового числа только в узком явно распознанном контексте и с
сохранением самого числа. Поддержать prefix/suffix street marker, город
до/после улицы и после дома. Не искать locality только до первого
цифрового токена. При отсутствии разделителя допускается разбор только
если есть единственная безопасная сегментация; bare house number —
только однозначный остаток после улицы в контексте; «7-й Учебный 12»
без маркеров/границ не гарантирует это.

Компактное «д12к2» → house=12, block=2; «д 12 стр 1 литера А» →
house=12, building=1, litera=а. «кв. д 12 к 2 кв 8» — только
misplaced label перед явным домом, сохранить его в original и reason,
последняя кв=8. Не удалять настоящую квартиру до дома: «кв 8, д 12».
Неразобранные остатки не исчезают; неизвестный возможный адресный
компонент блокирует автоматическую building identity. Отдельно
распознанные служебные детали доставки не отправляются в поиск.
Если остаток может содержать персональные данные — не передавать его
провайдеру; адрес считается неполным для проверки. Никаких LLM догадок,
исправлений чисел/букв, замены населённого пункта или расширения
«почти совпадающего» адреса без отдельного проверяемого правила.

Нормализация идемпотентна: повторно применённые правила к тому же
структурированному значению не меняют значения, evidence не дублируется.
Для безопасно распознанных частей parse(render_query(parts)) сохраняет
geographic projection; не требовать round-trip original через query
(квартира, notes, provenance намеренно исключены). Детерминированный
порядок query: region, parent_localities/district_admin, settlement,
areas, street, house, block, building, litera, без повторения субъекта
и одноимённого федерального города. Это поисковая строка, не ключ.

## 4. Интерфейсы и границы задач

```python
parse_address(original: str, courier_zone: str = "") -> AddressComponents
enrich_address(parts: AddressComponents, snapshot: GarSnapshot) -> Enrichment
build_queries(parts: AddressComponents, enrichment: Enrichment) -> tuple[SearchQuery, ...]
parse_candidate(card: ProviderCard) -> CandidateAddress
compare_address(request: AddressComponents, candidate: CandidateAddress,
                enrichment: Enrichment) -> ValidationResult
decide_route(result: ValidationResult, policy: RoutePolicy,
             confirmation: Confirmation | None) -> RouteDecision
building_key(result: ValidationResult, versions: Versions) -> BuildingKey | None
```

1. COD-99: pure parser, без сети, БД, Config или изменения Stop; рядом с
   legacy, сравнение offline. Parsed input не означает подтверждённое здание.
   Возвращать частичный результат при неоднозначности. Рендер поисковой
   строки отделён от разбора. Не вводить новое поведение production в COD-98.
2. COD-100: GarSnapshot на маршрут, read-only версия, Enrichment содержит
   original parsed, candidate corrections/evidence, effective geographic
   components и dictionary_version. GAR streets.object_id — ID улицы,
   не здания. Уточнять контекст только при доказанной единственности,
   сохранять неизвестные мкр/тер, проверять совпадение региона и locality.
   Коррекция опечатки только узкая/уникальная, с защищёнными признаками и
   evidence; существующий known-typo case не ослаблять. Новые названия
   объектов/aliases словаря — версионированные правила, не эвристика
   подмены explicit conflict. Без словаря не угадывать отсутствующий
   регион/город по первой карточке. Полный импорт зданий — отдельное решение.
3. COD-102: SearchQuery содержит безопасную строку, тип варианта (основной/
   fallback), evidence исключённого дополнительного контекста и версии.
   Не использовать courier_zone как административный компонент; в будущей
   миграции можно использовать отдельно согласованный поисковый hint,
   но не для доказательства совпадения. Fallback допускается лишь для
   дополнительного мкр/тер при сохранении обязательной географии,
   street и полного building number. Никогда не терять исходное условие
   в compare_address. Не удалять СНТ/территорию, если это основной
   адресный контекст. Bounded top-K и retry budget согласовать в COD-102.
   ProviderCard хранит сырые title/subtitle, structured fields (если есть),
   тип объекта, координаты, provider_ref. Не додумывать отсутствующие
   поля из request. Парсить обе части с provenance; конфликт между ними
   не скрывать. Координата организации/улицы не доказательство дома.
4. COD-101: ValidationResult содержит per-component relation
   (match, missing_request, missing_candidate, conflict, ambiguous,
   not_applicable), evidence, status, reason_codes, score/rank только
   как вспомогательные признаки. Сравнение имен по роли/иерархии, а не
   bag-of-words. Неполный кандидат нельзя автоматически подтвердить
   по высокому score. COD-96 safe diagnostics: публикуем только
   согласованные enum/reason codes/versions и source_row; не логируем
   original, candidate text, spans raw, координаты/примечания/ключи.
   Новые reason codes добавлять в allowlist и JSON Schema вместе с тестами
   в соответствующих задачах. Не ломать существующую схему молча.
5. COD-103/106/108: RouteDecision отдельна от ValidationResult. Текстовое
   verified не равно разрешённой координате. Gate для всех источников,
   включая depot/config, cache, alias и manual. Review требует явного
   разрешённого действия согласно новой политике; один общий override не
   превращает конфликт в verified. Подтверждение относится к конкретной
   строке, кандидату/координате и версии решения; отменяется при изменении
   адреса, кандидата или географического контекста. Подтверждение отсутствующей
   дополнительной детали не заменяет доказательство критичной географии/дома;
   для coarse/ambiguous необходим выбор допустимого здания или отдельное
   валидированное ручное решение, которое не становится auto-verified.
   Не отправлять в ORS
   неразрешённые критичные точки. Сбор всех проблем и черновик — COD-106.
   Не изменяем смысл текущих флагов в этой спецификации.
6. COD-109: cache интерфейс ниже. Не переиспользовать сырой provider
   response как validated building. Версии включают parser/schema,
   normalizer/dictionary, resolver, extractor/provider и policy.
   Exact policy/version changes требуют revalidation, не автоматический hit.

## 5. Decision table (семантика адреса отдельно от допуска)

Приоритет: technical error / отсутствие результата отдельно от
сравнения; затем конфликт → неоднозначность → неполнота → совпадение.
Указанная география/компоненты проверяются независимо. Отсутствие
обязательного компонента в request или candidate не означает match.
Если регион/город отсутствует в тексте, допустимо независимое,
однозначное авторитетное доказательство (GAR иерархия, явный context);
копирование поля из запроса в карточку таким доказательством не является.
Не считать регион по координатам или курьерской зоне подтверждённым.

| Условие | Address verdict | Действие новой политики |
|---|---|---|
| Регион, населённый пункт, улица, полный номер здания и явно заданные дополнительные части совпали, дом доказан, неоднозначности нет | verified | Допустить только при валидных координатах и region guard |
| Указанный мкр/тер отсутствует в карточке, основные компоненты совпали | review (missing_candidate) | Требуется подтверждение; не считать конфликтом |
| Явно другой мкр/тер/СНТ, регион, район, город, улица/тип, номер, корпус/строение/литера | rejected (conflict) | Блокировать кандидата независимо от общей галочки |
| Отсутствует указанный корпус/строение/литера; карточка не доказывает его отсутствие | review (missing_candidate) | Не автоматически verified и не общий building key |
| В запросе корпус не указан, у кандидата явно есть корпус, идентичность не доказана | review/ambiguous (missing_request) | Выбор/уточнение, не дом по умолчанию |
| «12/3» vs «12/4», «12-14» vs «12», «12а» vs «12б» | rejected (conflict) | Разные полные номера, не совпадение префикса |
| «12» vs «12а» или «12/3», краткий номер явно записан как номер дома, а не доказанная неполная карточка | rejected при явных разных полных номерах; иначе review | Никогда не автоматически verified; для неполноты нужно evidence, не просто общий префикс |
| Отсутствует критичная география/house или объект street/organization | review/ambiguous | Уточнить/выбрать; не отправлять в ORS до допустимого решения |
| Два одинаково правдоподобных здания или противоречивые поля источника | ambiguous / rejected при явном конфликте | Не выбирать первый; уточнение или другой кандидат |
| Корректный адрес, но NaN/Inf, за пределами допустимых координат или региона | verdict адреса сохраняется | blocked_invalid_coordinates / blocked_outside |
| Поиск успешно завершился без результата | not_found | Не маршрут, короткая negative cache политика COD-109 |
| Timeout/HTTP/network/blocked/extraction | technical_error | Не not_found, не negative cache hit; ограниченное восстановление |

Для missing/mismatch использовать отдельные reason codes по компонентам;
отсутствие explicit field нельзя классифицировать как explicit conflict.
Если вход сам противоречив, не лечить его выбором удобной карточки.
Исключение для COD-95 range-partial: полный составной номер 12-14 и
полный номер 12 — явное различие, не «корпус не показан».

Совместимость: COD-95 использует legacy status strong_mismatch для
rejected/conflict; out-of-area остаётся текстовый verified +
blocked_outside; review — необходимость проверки, а не разрешение
обойти guard. Для COD-101 адаптер сохраняет старые ожидаемые статусы
и смысл route_outcome (accepted/review/blocked_mismatch/blocked_outside)
пока COD-103 согласованно меняет policy и тесты. Не изменять fixture
expected или strict XFAIL ради прохождения. В COD-98 контракт не
выполняет ни одной из новых проверок.

## 6. Идентичность здания и ключи (спецификация COD-109)

Канонический ключ только для **доказанного однозначного здания**, не
просто синтаксически разобранного адреса. Достаточное доказательство:
проверенный уникальный актуальный GAR building ID (не ID улицы), с
совместимой географией и подтверждённым объектом; либо validated tuple
(region, полная административная/locality/area иерархия, street type/name,
полный house, block, building, litera) с доказанной уникальностью в
контексте. В tuple отсутствующий элемент, который может отличать здания,
должен иметь state=absent с доказательством (включая неприменимость по
доказанному типу адреса). not_applicable — relation при сравнении,
не дополнительный state компонента. Обычный missing не равен absent. Если словарь
не даёт доказательства уникальности, не создавать общий tuple key даже
для красивого «город, улица, дом». Не утверждать, что все V1 verified
результаты уже дают такое доказательство.

Representation: versioned structured serialization (например JSON array
с фиксированным порядком и типами), а не конкатенация через пробелы;
typed namespace gar-building / validated-tuple. Идентификатор GAR с
namespace и актуальностью, tuple включает kind + normalized name либо
согласованный ID каждого различающего уровня; unknown/ambiguous не
сериализуются как пустая строка. Хеширование допустимо как индекс, но
не подменяет сравнение структур и не является обезличиванием.
Проверить коллизии ё/е, регистра, типов и вложенных контекстов.
Версии в namespace/metadata validation, изменение версии требует
проверки совместимости и revalidation; правила TTL/миграции в COD-109.

Только после доказанной identity исключаются квартира, офис, подъезд,
этаж, notes, courier_zone. Один дом/разные квартиры или зоны может
переиспользовать validated result, но не чужое пользовательское
подтверждение. Разные корпуса/строения/литеры/города никогда не
объединяются по совпадающим первым словам/числам. При отсутствии
canonical key — conservative exact-request identity: структурированная
пара original + courier_zone, search context, provider, versions;
без lossy удаления компонентов/квартир/зоны, отдельный namespace.
Raw lookup cache — по точному безопасному query и provider/context/
extractor version; его hit не подтверждает здание.
User aliases/confirmations изолировать по владельцу и exact target,
глобальные закрепления только отдельным согласованным правилом.
Не превращать manual/alias/review в verified или общий cache для других.

Legacy: Stop.address_raw/district, GeoPoint.normalized_address,
raw._resolver и отчёты остаются совместимыми; адаптеры не должны
переписывать отображаемый адрес. V1 Storage.key (включает зону и ё/е)
сохраняется для чтения/точечного удаления старых записей, не считать его
безколлизионным или новым canonical key. Не удалять/переключать
существующие cache и aliases, не объединять старые записи массово.
Additive migration + rollback в COD-109/116; unresolved исходный alias
COD-121 не угадывать, сохранять данные. До миграции старый код работает
как есть. Для DaData/Nominatim — адаптер typed fields, не снижать
политику из-за неполноты другой схемы; реализация и включение отдельно.

## 7. Тест-контракты и порядок внедрения

[Машиночитаемые vectors](../tests/fixtures/cod98_address_contract.json)
содержат дополнительные синтетические parser/identity/decision cases.
Это ожидаемые результаты будущих тестов, не измерения и не PASS.
Модель полей и формат vectors:
- parser_cases: input, courier_zone, expected_known (плоские paths
  полей типа settlement.name или areas.0.kind), expected_states,
  required_unresolved, query_excludes, required_reasons; отсутствующие
  assertions не означают разрешение угадывать. required_unresolved=true
  требует сохранённого неразрешённого evidence (в unresolved либо в
  alternatives/evidence конфликтного компонента); false — нет такого
  обязательного assertion, не гарантия полной идентичности. known values — normalized
  comparison values, lowercase/ё→е; original всегда равен input.
  flat_kind проверяется отдельно при наличии поля в vector. query_excludes —
  обязательные отсутствующие подстроки без учёта регистра после render_query.
  required_reasons — будущие parser reason codes (например misplaced_flat_marker);
  пока не расширяют production allowlist. Paths areas.N.* адресуют элемент цепочки.
- identity_cases: pair parser IDs либо самосодержащиеся адреса,
  evidence condition, expected relation same/distinct/unavailable.
  same/distinct при доказанной identity означает сравнение canonical
  keys; unavailable означает хотя бы одна сторона не имеет права на
  canonical key. Не моделировать proof строкой «verified» без evidence
  в runtime; тест создаёт искусственные проверенные identities.
- decision_cases: conditions/evidence и expected_verdict/route_gate;
  таблица задаёт обязательные проверки после COD-101/103. Verdict enum:
  verified/review/rejected/ambiguous/not_found/technical_error;
  route_gate enum: allow/hold/block/blocked_outside/blocked_invalid_coordinates.
  hold не является допуском в ORS.
- legacy_cases: ID всех 31 существующих COD-95 vectors, ожидаемый контракт
  берётся из исходного JSON, не дублируется. Каждый случай должен
  сохраниться в проверках migration; четыре известных strict XFAIL
  исправляются соответствующими задачами.

Обязательные свойства: отсутствие мутации original/Stop и порядка/числа
заказов, deterministic parse, idempotent normalization, query не содержит
delivery fields, неизвестное не подменяется догадкой, разные protected
names/building modifiers не коллапсируют, missing не conflict, explicit
conflict не ослабляется, version-aware cache, отсутствие сети в unit tests.
Использовать только искусственные inputs/evidence. Сначала COD-99
реализует parser и tests, затем COD-100 GAR, COD-101 comparison,
COD-102 candidate selection, COD-103 policy; интеграция поэтапно,
не одним глобальным переписыванием. COD-109 — ключи/миграция,
COD-115 — quality/performance gates. Не считать существующие 17
исключённых legacy OCR tests пройденными; восстановить в COD-113.

В COD-98 приёмка — наличие непротиворечивой спецификации, decision table,
проверка ссылок/структуры fixtures и согласование интерфейса для COD-99.
Runtime tests/parser/validation/key implementation не входят в задачу.


## 8. COD-99 — реализация парсера (candidate)

Модуль [address_components.py](../src/courier_router/address_components.py):
`parse_address(original, courier_zone="")`, `parse_stop(stop)` (read-only
адаптер), `normalize_name`, `normalize_number`, `render_query(parts)`.
Schema version=1, parser version=1. Только standard library; legacy
normalizer, resolver, кэш, Stop, импорт, диагностические схемы и вызовы
провайдеров не изменены. В рабочий pipeline модуль пока не подключён.

Парсер сохраняет исходную строку, зону, spans/evidence, повторные и
конфликтующие компоненты, неизвестные фрагменты и детали доставки.
Явные типы и составные номера обрабатываются ограниченной грамматикой;
нераспознанные границы не заполняются догадками. Федеральный город —
отдельный субъект, явное вложенное поселение не заменяется им.
Неоднозначные сочетания разнотипных locality сохраняются как alternatives,
не образуют выдуманную цепочку parent_localities. Произвольные вложенные
иерархии без однозначного синтаксиса требуют последующего обогащения
COD-100. Не исправлять орфографию улиц или географические имена на этом
этапе. Квартиры, офисы, подъезд, этаж, комментарии, зона и unresolved
не включаются в render_query. Query — offline representation распознанной
части; неполная строка не означает, что её можно отправлять провайдеру
или использовать для ключа/маршрута. Evidence и исходный текст приватны.

[Тесты COD-99](../tests/test_cod99_address_components.py) используют все
25 parser vectors COD-98 и все 31 синтетических input COD-95, сравнивают
legacy normalization/house extraction без изменения старых ожиданий.
Дополнительные проверки: детерминизм, offsets, NFC/idempotence, round-trip
географической проекции разрешённых компонентов, компактные номера,
сохранность деталей доставки, различение похожих символов, конфликт
и неоднозначная вложенность. Старый resolver contract остаётся в
test_cod95_regressions.py; четыре известных XFAIL адресного resolver
не снимаются до выполнения соответствующих задач.

До фактического offline pytest на exact candidate SHA это реализация и
тесты, а не измеренный PASS. Полный разрешённый suite запускать по
BUILD_REPRODUCIBILITY.md, REGRESSION_CORPUS.md и QUALITY_BASELINE.md
с теми же 17 исключёнными legacy OCR items; никаких реальных provider
calls. Identity/validation/GAR/cache и migration gates остаются задачами
COD-100–109; live gate COD-115.

### Offline-проверка и follow-up (04.12.2026)

Фактически проверенный SHA `a3d0b8b03408e5ec0ede1cb6d4025cbdbd987900`:
ARM64, CPython 3.13.14, 39 third-party pins COD-97, Bubblewrap
--unshare-net. Compileall и pip check PASS; COD-99 85 PASS, COD-95 address
contract 27 PASS/4 XFAIL, full permitted 600 PASS/7 XFAIL/17 deselected,
0 неожиданных FAIL/XPASS, exit 0. Все пять SHA-256 приложений к COD-99
и ID контрактных тестов в JUnit независимо сверены. Четыре известные
ошибки resolver V1 остаются, новый парсер не подключён к pipeline.
17 legacy OCR cases остаются непроверенными до COD-113.

Независимый review выявил дополнительную неоднозначность границ:
`ул Учебная Ленинградская обл, д 12` ранее могла интерпретироваться как
единое имя региона. Follow-up запрещает склеивать разные явные
географические роли в имя региона/административного района; сохраняет
весь фрагмент в unresolved с исходным span и правилом
unresolved_geography_boundary. Не пытается угадать разделение. Добавлены
шесть синтетических регрессий.

Повторный фактический offline-прогон на SHA
`7a66ff9d46fb4686cc2a40ac8e078ef64c5fe16f`: COD-99 91 PASS,
COD-95 27 PASS/4 XFAIL, full permitted 606 PASS/7 XFAIL/17 deselected,
0 FAIL/XPASS, pip check и compileall PASS; все exits 0.
ARM64 CPython 3.13.14, 39 third-party pins, Bubblewrap --unshare-net.
JUnit xunit1; все 5 SHA-256 артефактов, 25 parser IDs, 31 legacy IDs
и 6 follow-up cases независимо сверены. Единственное предупреждение
Starlette/httpx deprecation. Артефакты и точные исключения в COD-99
Resources. 17 legacy OCR cases не проверены (COD-113); четыре
известных отклонения V1 resolver остались. Независимый повтор на Pi
не выполнялся. Последующий documentation-only commit не требует
повторения pytest при неизменных исходниках/тестах.
Live и benchmark интегрированного pipeline остаются воротами COD-115.


## COD-100 — GAR evidence (04.12.2026)

Реализация `GarSnapshot` и `enrich_address` находится в
[gar_enrichment.py](../src/courier_router/gar_enrichment.py); политика,
формат typed snapshot, границы unknown/ambiguous/conflict, совместимость
и оценка импорта домов — [FNS_DICTIONARY.md](FNS_DICTIONARY.md#cod-100--типизированный-контекст-v2-04122026).
Original не изменяется; effective отличается только street evidence либо
узкой supported коррекцией улицы. Неизвестные дополнительные areas
сохраняются в unverified_areas. Street object ID не является building ID.
Старый flat snapshot не даёт typed evidence. Ни provider query, ни
resolver, ни cache ещё не переключены; COD-101/102/109 не реализованы.
Фактические измерения точности street evidence — offline JUnit матрица
COD-100 после проверки точного candidate SHA.


## COD-101 — структурированная проверка кандидата (04.12.2026)

[`address_validation.py`](../src/courier_router/address_validation.py):
`parse_candidate(ProviderCard)`, `compare_address(request, candidate, enrichment)`
и адаптер `validate_yandex_candidate` в geocode.py. V2 resolver version 8,
parser rule version 2 (узкий alias нумерованной линии В.О.), schema 1.
Это offline-слой для последующей интеграции COD-102/103: действующий
YandexMapsGeocoder.geocode(), legacy resolver version 7, запросы, cache,
координатные guards и CLI/UI пока не переключены. Не инвалидировать
legacy cache до миграции COD-109. Результат сравнения не разрешает маршрут.

### Разбор источника

- ProviderCard хранит неизменённые title/subtitle, is_house, координаты,
  provider_ref; YResult пока не даёт структурированных полей. Title и
  subtitle разбираются отдельно, evidence source=provider, ref=title/subtitle,
  spans относятся к исходному полю. Значения из request не копируются.
- Для house title — узкая поддержка единственного полного числового
  фрагмента после явно размеченной улицы: `Учебная улица, 12к2` и
  `Учебная улица 12к2`. Временный parse marker не меняет исходный текст;
  offsets восстанавливаются. Только однозначная граница, никаких
  подстановок номера из запроса. Поля >1024 символов не обрезаются до
  verified; перебор числовых границ ограничен 32 позициями.
- В subtitle с явным регионом одно оставшееся самостоятельное
  немаркированное имя населённого пункта до региона — supported
  provider_subtitle_locality_slot, kind=None. Для указанного города
  допустимо точное совпадение полного имени при независимом совпадении
  региона; это не подтверждает юридический тип населённого пункта.
  Для явно типизированной деревни/посёлка отсутствующий тип оставляет
  ambiguous. Другие неразобранные фрагменты не игнорируются; исключения
  только явное название страны Россия/РФ и misplaced_flat_marker.
  Эту узкую конвенцию необходимо проверить на реальных карточках в COD-115.
- Противоречащие явные значения в title/subtitle дают conflict,
  не перезаписываются. Синтетический default города СПб не конфликтует
  с явно указанным вложенным городом в пределах федерального региона.
  Несколько областей одного типа без доказанной иерархии неоднозначны.
  Координаты, rank, courier_zone и сходство отдельных слов не являются
  evidence совпадения.

### Решение по компонентам

`ValidationResult` содержит status, resolver_version, parser_version,
reason_codes, ambiguous и отдельные ComponentComparison с evidence
обеих сторон. Регион, settlement, улица, полный номер дома обязательны;
район, parent localities, мкр/тер/СНТ и модификаторы проверяются по роли.
Явные различия — conflict, отсутствующее значение — missing_request
или missing_candidate, обе отсутствующие необязательные части —
not_applicable; неизвестное или неоднозначное критичное поле не verified.
Номер 12 не равен 12а/12/3/12-14, если обе стороны представляют видимые
полные номера; корпус не приравнивается к строению. Дополнительный
корпус кандидата при отсутствии корпуса в запросе требует review.
Сравнение улиц точное, с узким alias линий В.О.; допустим только
доказанный COD-100 unique GAR street correction с совпадающим original,
версиями и evidence. Сохранено узкое правило Коменданский →
Комендантский для проспекта в СПб (не глобальная fuzzy-замена).
GAR context_conflict/ambiguity не подменяют provider evidence и не дают
verified. Другие исправления не угадываются.

Приоритет: explicit conflict → rejected, неоднозначность/неполнота/
non-house → review, полное доказанное совпадение → verified.
`legacy_status` отображает rejected в strong_mismatch для совместимости
с контрактом; это только отображение статуса, не допуск координат.
Пустой завершённый поиск — not_found; ошибка сети, блокировка, timeout,
повреждённая карточка — technical_error с безопасными кодами. Неполная
карточка и ambiguity не not_found. Географические bounds и проверка
NaN/Inf остаются отдельным gate COD-103. В частности out-of-area
в 31-case corpus имеет text verdict verified, а route outcome
blocked_outside; новый тест не вызывает route policy.

### Приёмка

Не менять 31-case fixture и существующие strict XFAIL V1: тест
`tests/test_cod101_address_validation.py` сравнивает новый V2 адаптер
со всеми 31 исходными expected verdict. Ожидается 11 verified,
6 review, 14 rejected; четыре известных расхождения V1 исправляются
в V2 verdict (micro-omitted → review; territory-conflict,
numbered-settlement-conflict, wrong-region → rejected).
Дополнительные случаи: критичные missing, неполные/различные номера,
несовпадающие роли, подмножества слов, противоречия provider,
неоднозначность, источники evidence, ошибки поиска, known typo,
GAR correction, diagnostics privacy.

Фактический offline-прогон exact SHA
`93beefb4d6529f42bb3dc72e99db989f4c046a8a` (base
`30350d54a48ef3184d0f116f6bbf2b3ba45b33e9`):
79 PASS COD-101, 181 PASS parser/GAR/dictionary/FNS/diagnostics,
27 PASS/4 XFAIL COD-95 legacy contract, полный разрешённый suite
719 PASS/7 XFAIL/17 deselected, 0 FAIL/XPASS. git diff --check,
pip check и compileall PASS; все exit codes 0. ARM64 CPython 3.13.14,
Bubblewrap --unshare-net по отчёту агента; три известные
Starlette/httpx deprecation warnings. В 31 V2 сценарии 11 verified,
6 review, 14 rejected, 0 расхождений с контрактом.

Независимо проверены SHA-256 ZIP и всех 31 файлов его manifest,
отдельный отчёт, SHA-256 восьми изменённых исходных файлов, 39/39
dependency pins, 131 reason-code enum parity, JUnit counts, 31 ID и
вердикты в focused/full JUnit. COD-95 fixture неизменён. Артефакты
в COD-101 Resources; отдельного повторного запуска pytest на Pi
при review не выполнялось. 17 исключённых OCR cases не покрыты
(COD-113); число deselected подтверждается отчётом/логами, не JUnit.
Legacy XFAIL не объявлять исправленными в действующем pipeline до
его переключения. Никаких route outcomes V2 и live provider calls
в этом тестировании: synthetic verdict не является разрешением
маршрута. Live проверка конвенций title/subtitle и производительности
— COD-115; ranking, fallback query, route permission и cache migration
остаются COD-102/103/109. До интеграции не активировать V2 verdict
в обход отдельной проверки координат и policy.


## COD-102 — ограниченный поиск и выбор кандидатов V2 (05.12.2026)

[`candidate_search.py`](../src/courier_router/candidate_search.py) —
pure/injectable `build_queries(parts, enrichment)` и
`select_candidate(request, backend, enrichment)`. Адаптер
`search_yandex_candidates(address, context, ...)` в geocode.py и
[`yandex_candidate_backend.py`](../src/courier_router/yandex_candidate_backend.py)
используют переданный вызывающей стороной Chromium context. Search version 1,
resolver version 8, parser version 2. Старые `lookup_batch`, `geocode()`,
кэш и действующий resolver v7 не переключены. Политика допуска маршрута
не реализуется в этой задаче.

### Поисковые строки

Primary формируется только из однозначных распознанных обязательных
region/settlement/street/house и сохранённых дополнительных географических
компонентов. Round-trip parse/render обязан сохранять географическую
проекцию. Не передаются квартиры, офисы, подъезды, этажи, примечания,
курьерская зона или unresolved-фрагменты. Противоречивый запрос
отклоняется до вызова провайдера; неполный или неподдерживаемый —
review без запроса. Для supported street correction применяется
действующая политика COD-101, без самостоятельной fuzzy-подстановки.

Не более одного fallback: удалить один мкр, иначе одну территорию,
только при полной независимой обязательной географии. Не удалять СНТ,
район, остальные areas и модификаторы дома. Не делать последовательное
снятие нескольких ограничений. SearchQuery хранит исходное evidence
исключённого контекста и версии. Fallback разрешён после полного
primary без verified; при ошибке, неполном переборе или verified
primary не запускается. Открытая карточка всегда сравнивается с
оригинальным request, а не с сокращённой строкой поиска. Отсутствие
удалённого мкр/тер остаётся review, другой мкр/тер — rejected.

### Лимиты и ранжирование

Предлагаемые консервативные defaults, подлежат проверке COD-115:

| Ограничение на адрес | Значение |
|---|---:|
| Поисковые запросы | максимум 2 (primary + fallback) |
| Читаемые snippets на выдачу | максимум 12 |
| Открытия primary | максимум 4 |
| Открытия fallback | максимум 2 |
| Всего дополнительных открытий | максимум 6 |
| Cooperative wall budget | 60 с |
| Повтор при timeout/blocked | 0 |

Прямая карточка извлекается в рамках поискового запроса, не считается
дополнительным открытием. Ранжирование snippets: меньше явных конфликтов,
больше совпадений обязательных компонентов, больше всех совпадений,
house hint, исходный индекс как детерминированный tie-break только
порядка открытия. Пустые/неполные snippets остаются в пределах бюджета.
Snippet score, позиция в выдаче и hint не дают verified. Даже при
найденном точном доме проверяются остальные доступные кандидаты в пределах
бюджета. Не считать неполную выдачу доказанно полной; если список
обрезан/не просмотрен полностью в пределах бюджета — review.
60 с проверяются до и после вызовов; поздний результат не подтверждается.
Это не жёсткое прерывание уже начавшейся браузерной операции;
индивидуальные таймауты и lifecycle/retry — COD-110.

### Карточки, выбор, диагностика

Один поисковый запрос/дополнительное открытие — новая страница
в переданном context, обязательное закрытие страницы. Для открытия
используется только однозначная HTTPS-ссылка на объект yandex.ru/maps
(house/geo/org, в том числе с префиксом города); не использовать
произвольные ссылки, query/fragment или устаревшие DOM handles.
Если такой ссылки нет, либо карточка перенаправлена на другой объект,
результат technical_error. Не подставлять title/subtitle из snippet,
не использовать координаты центра карты. Реальная совместимость
с DOM, ссылками и URL-конвенциями Яндекса пока не доказана.
До live-проверки только явная /house/ карточка считается house;
/org/ — организация; /geo/ без доказательства типа остаётся unknown,
не автоматически домом. Новое поле ProviderCard.object_kind отделяет
явно non-house от неизвестного типа.

Только один уникальный verified и отсутствие других возможных домов,
непроверенных кандидатов и ошибок → selected. Два различных verified,
либо verified + неполный потенциальный дом → review без selected;
порядок выдачи не разрешает неоднозначность. Явно организация/улица
не конкурируют как дом; неизвестный тип может конкурировать.
Повторы объединяются только при совпадении stable ref, title/subtitle,
типа и конечных координат; тот же ref с иными данными остаётся
альтернативой. Все проверенные конфликтные карточки → rejected;
подтверждённая пустая выдача → not_found; ошибка extraction/timeout/
blocked → technical_error даже после обнаружения одного verified.
Не считать ошибку пустой выдачей и не обходить CAPTCHA.
Selected здесь означает текстовую проверку адреса в рамках ограниченного
поиска; координатные guards и решение о маршруте — отдельный COD-103.
Глобальная полнота выдачи не гарантируется.

SelectionResult хранит приватные карточки/вердикты/альтернативы, безопасный
Trace (kind, phase, status, rank, snippet index, reason codes, elapsed_ms),
search_count, open_count, incomplete, total elapsed_ms. Не логировать
полные объекты SearchQuery/SelectionResult или evidence. Новые reason
codes добавлены в REASON_CODES и JSON Schema; никаких новых публичных
логов с адресами или координатами. Synthetic fake latency не доказывает
реальную производительность; собирать live метрики в COD-115.

### Приёмка и границы

`tests/test_cod102_candidate_search.py`: mock backend и fake browser;
неверный первый/верный второй, ошибка при открытии после verified,
два равнозначных дома, неполная выдача, организация/unknown,
compound house, direct card, неполный subtitle, fallback с исходным
контекстом, приватность, лимиты, timeout/blocked, безопасные ссылки,
fresh-page extraction, late result; 9-case JUnit selection/latency
matrix. Existing COD-95 contract и V1 strict XFAIL сохраняются.
Фактический offline-прогон exact SHA
`16c4b4bcf6e882aebb3785fbfaa12f67e17c771c` на base
`27a94d9f718a2922f9b5497d381c3202d8039066`:
75 PASS COD-102, 260 PASS regressions, COD-95 legacy contract
27 PASS/4 XFAIL; full permitted 794 PASS/7 XFAIL/17 deselected,
0 неожиданных FAIL/XPASS. git diff --check, pip check, compileall PASS
по отчёту; все exit codes 0. ARM64 CPython 3.13.14, Bubblewrap
--unshare-net. Независимо сверены 36 SHA-256 manifest entries,
отдельный отчёт, все 8 файлов GitHub, 39 dependency pins, 138 reason
codes и четыре JUnit. Все девять selection cases в focused/full
JUnit соответствуют контракту; fake elapsed 0–5 ms не является
реальной latency провайдера. 17 deselected по отчёту (COD-113).
Повторный независимый запуск Python-тестов не выполнялся.

**Activation blocker (review 05.12.2026):** существующий opt-in
backend определяет SearchBatch.complete по числу DOM nodes после
появления первого видимого результата. Это ещё не доказательство
завершённой загрузки или отсутствия дополнительных кандидатов.
Нельзя активировать V2 до реализации bounded readiness/completeness
(COD-110), включая delayed second candidate, virtualized/paginated
list, direct/empty response, единый объект для title/subtitle/coords,
identity и hard deadline/cleanup. Неустановленная полнота должна
давать complete=False/review либо technical_error без selected
и negative cache. Реальная совместимость и latency остаются
обязательными live gates COD-115 на согласованных данных и квотах.
Route policy COD-103 и versioned cache COD-109 остаются отдельными.
Offline acceptance относится к алгоритму и fake-browser контракту,
не разрешает включение текущего backend.


## Реализация COD-103 — политика допуска v1

`route_policy.py` отделяет текстовый вердикт от допуска к маршруту.
`DecisionContext` — приватный неизменяемый снимок строки, исходного адреса,
результата поиска, GAR enrichment и границ. Подтверждение связано с этим
снимком и индексом кандидата; повторное сравнение карточки с исходным
запросом обязательно. Не принимать этот объект из HTTP/JSON клиента.
Разрешены только: автоматический verified с допустимыми координатами;
явный выбор полностью совпавшего здания при неоднозначной полной выдаче;
подтверждение отсутствующей в карточке дополнительной детали (район,
микрорайон, территория) при единственном допустимом доме и совпавших
критичных компонентах; независимая ручная точка с валидными координатами.
Пропуск корпуса, строения или литеры не является дополнительной деталью.
Incomplete search, конфликт и неполное здание не разрешаются общей галочкой.
Ручная точка не является доказательством совпадения адреса.

V1 остаётся действующим геокодером. Legacy gate использует его собственные
вердикты, точность, confidence и координаты; не включает V2 parser/search.
`--allow-low-confidence` и прежнее поле формы принимаются для совместимости,
но больше не разрешают ни конфликт, ни review, ни выход за границы.
Review остаётся в диагностическом отчёте; маршрут с такой строкой не
отправляется в ORS/OSRM. При сверке провайдеров близость координат не снимает
review. Депо, aliases и ручные правки проходят тот же координатный gate.
Границы задаёт Config: REGION_MIN_LAT/MAX_LAT и REGION_MIN_LON/MAX_LON
(по умолчанию 58.2–61.7, 26.5–36.5); это прямоугольная рабочая зона, не
точный административный полигон. Для structured policy допустимые субъекты
остаются Санкт-Петербург и Ленинградская область.

Существующий legacy cache не становится доказательством V2; review cache
остаётся диагностическим. Версионирование/ключи — COD-109; атомарность
правок — COD-105; хранение и привязка подтверждений к черновикам — COD-106/108.
Не активировать V2 до COD-110/113/115 и согласованной приёмки.

Legacy V1 не исправляет известные расхождения его адресного сравнения
(в частности numbered-settlement-conflict в baseline). Они не являются
допустимым результатом V2. Интеграция structured policy с реальным маршрутом,
верификация происхождения карточки и live quality gates остаются обязательными.

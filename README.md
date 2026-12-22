# pyAS4

Бібліотека Python для роботи з AS4 (OASIS ebXML AS4) протоколом обміну повідомленнями.

**pyAS4** — це зручна обгортка навколо Zeep та MTOM/XOP-транспорту, яка спрощує створення й керування AS4-сумісними
повідомленнями для систем електронної доставки та B2B-комунікацій.

## Опис

pyAS4 надає удосконалений клієнт для роботи з AS4 веб-сервісами, включаючи:

- **AS4Send** - клієнт для відправлення AS4-повідомлень
- **AS4Receive** - клієнт для отримання AS4-повідомлень
- **Header** - конструктор заголовків AS4 для керування метаданими повідомлень
- Підтримка MTOM/XOP для передачі великих файлів
- Керування ідентифікаторами сторін і параметрами service/action
- Обробка вхідних та вихідних повідомлень

## Вимоги

- Python >= 3.12
- lxml >= 6.1.1
- zeep >= 4.3.3
- pymtom-xop-fork >= 0.0.3

## Встановлення

За допомогою uv:

    uv add pyAS4

Або за допомогою pip:

    python -m pip install pyAS4

Для розробки з вихідного коду:

    git clone https://github.com/AndreyShapovalovVN/pyAS4.git
    cd pyAS4
    uv sync --extra dev

## Використання

### Спільні параметри клієнтів

`AS4Send` і `AS4Receive` використовують однакові параметри інфраструктури:

- `wsdl` — URL або локальний шлях до WSDL AS4/Domibus-сервісу. `AS4Send` також приймає вже розібраний
  `zeep.wsdl.Document`.

- `transport` — транспорт Zeep. Для обох клієнтів параметр необов'язковий і залишений для сумісності: з нього
  беруться `session`, `cache` і таймаути. Новий спосіб — keyword-параметри `session`, `cache`, `timeout`,
  `operation_timeout`.

- `plugins` — список плагінів Zeep, наприклад `[HistoryPlugin()]`. Якщо плагіни не потрібні, можна передати
  порожній список `[]` або нічого не передавати.

Різниця між клієнтами стосується лише даних AS4: для відправлення потрібен повний
`Header`, а для отримання достатньо `c4_party_id` (`finalRecipient`).

### Вибір плагіна Domibus: `plugin="REST"` або `plugin="WS"`

Обидва клієнти приймають `plugin: "REST" | "WS"`:

- `"REST"` — Domibus REST Plugin (REST API `/domibus/api/rest-plugin/v1`, Domibus REST Plugin 1.x).
  `wsdl` у цьому разі — базова URL-адреса REST API; потрібні `username` і `password` (Basic auth).
- `"WS"` — Domibus SOAP WS Plugin. Поки що це значення за замовчуванням, але воно **застаріле**: при
  використанні видається `DeprecationWarning`, а у Domibus 6.0 `WS` перестане підтримуватися.

```python
import requests
from pyAS4.AS4Client import AS4Receive, AS4Send

session = requests.Session()

sender = AS4Send(
    "https://domibus.example.eu/domibus/api/rest-plugin/v1",
    session=session,
    plugin="REST",
    username="blue_gw",
    password="***",
    operation_timeout=60,
)
sender.send_message(payloads, header=header)  # POST /messages, auto-submit

receiver = AS4Receive(
    "https://domibus.example.eu/domibus/api/rest-plugin/v1",
    session=session,
    plugin="REST",
    username="red_gw",
    password="***",
    c4_party_id="party-4",
)
for message in receiver.receive_message():  # GET /messages + POST .../download-request
    ...
```

Контракт `receive_message()` однаковий для обох плагінів (`MessageData`). Для REST:

- повідомлення беруться зі статусами `RECEIVED` / `RECEIVED_WITH_WARNINGS` для `final_recipient = c4_party_id`;
- `download-request` позначає повідомлення як `DOWNLOADED` навіть якщо відповідь не дійшла, тож delivery
  також at-most-once; повідомлення з помилкою розбору повертаються з `error` і `raw`;
- вкладення, не вбудовані у відповідь (великі), докачуються окремо. Якщо якесь не вдалося отримати, повідомлення
  приходить з `error` і `raw`, а `payload` містить решту вкладень; після таймауту чи мережевої помилки пачка
  завершується;
- `header["MessageProperties"]` має ту саму форму, що й для WS (`{"originalSender": "...", "type": "..."}`);
- наступні сторінки списку завжди запитуються з хоста базової URL-адреси, тож пароль не потрапляє на інший хост;
- `send_message()` передає і властивості з `Header.add_message_property()`. Якщо Domibus створив повідомлення, але
  не відправив його (HTTP 202), піднімається `pyAS4.rest.MessageNotSubmittedError` з відповіддю в `details`.
  Повідомлення вже існує в Domibus, тому не надсилайте його повторно наосліп;
- `transport` для REST не підтримується.

Реалізація HTTP-шару — у `pyAS4/rest.py`. Перевірено за OpenAPI-описом REST Plugin 1.0
(`openapi-1.0.json`); специфікація 1.1 має окремі зміни (наприклад `AgreementRef` у відповіді) — їх
варто звірити з OpenAPI 1.1 перед продуктивним використанням.

### Відправлення повідомлень

Контракт конструктора:

```python
AS4Send(
    wsdl: str | zeep.wsdl.Document,
    transport: zeep.Transport | None = None,   # застарілий спосіб, див. нижче
    plugins: Sequence[Plugin] | None = None,
    header: Header | None = None,              # заголовок за замовчуванням
    *,
    session: requests.Session | None = None,
    cache: zeep.cache.Base | None = None,      # кеш для завантаження WSDL
    timeout: int = 300,                        # таймаут завантаження WSDL
    operation_timeout: int | None = None,      # таймаут виклику submitMessage
)
```

Рекомендований спосіб — **один екземпляр `AS4Send` на сервіс**, створений при старті:

- WSDL розбирається ліниво, лише один раз (під `threading.Lock`). Якщо завантаження впало, помилка не кешується:
  наступний виклик пробує знову.
- HTTP-сесія спільна для всіх відправок.
- Кожен виклик `send_message()` створює власний `MtomTransport` лише з вкладеннями цього повідомлення та додає
  `PartInfo` до **копії** заголовка. Ні заголовок із конструктора, ні заголовок, переданий у виклик, не змінюються.

Тому один екземпляр можна безпечно використовувати повторно, зокрема з кількох потоків
(`asyncio.to_thread`, `ThreadPoolExecutor`). Плагіни спільні для всіх викликів, тож вони теж мають бути
придатні для такого використання (наприклад, `HistoryPlugin` зберігатиме останні запити з усіх потоків).

Повний `Header` потрібен для формування ebMS-заголовка, включно з інформацією про сторони C1–C4, сервіс, дію,
conversation ID і вкладення.

```python
from requests import Session
from zeep.exceptions import Fault
from zeep.plugins import HistoryPlugin

from pyAS4.AS4Client import AS4Send
from pyAS4.header import Header

session = Session()
session.auth = ("domibus-user", "domibus-password")

# Один раз при старті сервісу.
sender = AS4Send(
    wsdl="https://domibus.example.eu/services/backend?wsdl",
    session=session,
    plugins=[HistoryPlugin()],
)

# На кожне повідомлення — власний заголовок і payload.
header = Header(
    c1_party_id="original-sender",
    c1_party_id_type="urn:example:identifier:sender",
    c2_party_id="sender-gateway",
    c2_party_id_type="urn:example:identifier:gateway",
    c3_party_id="receiver-gateway",
    c3_party_id_type="urn:example:identifier:gateway",
    c4_party_id="final-recipient",
    c4_party_id_type="urn:example:identifier:recipient",
    service="http://example.eu/services/evidence",
    service_type="urn:oasis:names:tc:ebcore:ebrs:ebms:binding:1.0",
    action="http://example.eu/actions/submit-evidence",
)

# Додаткові Property у MessageProperties (type є необов'язковим).
header.add_message_property("requestId", "request-123")
header.add_message_property("trackingId", "tracking-456", property_type="urn:example:tracking")

payloads = [
    {
        "content": b"<EvidenceRequest>...</EvidenceRequest>",
        "content_type": "application/xml",
        "cid": "evidence-request.xml",
    },
    {
        "content": b"%PDF-1.7 ...",
        "content_type": "application/pdf",
        "cid": "supporting-document.pdf",
    },
]

try:
    response = sender.send_message(payloads, header=header)
    # в asyncio: await asyncio.to_thread(sender.send_message, payloads, header=header)
except Fault as exc:
    print(f"Domibus відхилив повідомлення: {exc}")

# При зупинці сервісу.
sender.close()
```

`close()` закриває HTTP-сесію лише тоді, коли `AS4Send` створив її сам (не було передано ні `session`, ні
`transport`). `AS4Send` також можна використовувати як контекстний менеджер: `with AS4Send(...) as sender: ...`.

#### Сумісний (старий) спосіб

Старий виклик працює як раніше:

```python
sender = AS4Send(
    wsdl="https://domibus.example.eu/services/backend?wsdl",
    transport=MtomTransport(session=session),
    plugins=[HistoryPlugin()],
    header=header,
)
response = sender.send_message(payloads)
```

Якщо передано `transport`, з нього беруться `session`, `cache`, таймаути та додаткові HTTP-заголовки
`MtomTransport.headers`, але вкладення в нього більше не додаються, а `header` більше не змінюється. Якщо `header` не
передано ні в конструктор, ні у виклик, `send_message()` викидає `RuntimeError`.

Контракт одного елемента `payload`:

```python
from typing import NotRequired, TypedDict


class Payload(TypedDict):
    content: bytes | str
    content_type: str
    cid: NotRequired[str]
```

Сигнатура методу:

```python
def send_message(self, payloads: Sequence[Payload], header: Header | None = None) -> Any:
    ...
```

- `content` (`bytes | str`) — обов'язковий вміст вкладення. Рядок кодується як UTF-8.

- `content_type` (`str`) — обов'язковий MIME-тип, наприклад `application/xml`
  або `application/pdf`.

- `cid` (`str`, необов'язковий) — Content-ID вкладення. Якщо значення не передано, бібліотека генерує UUID.

`send_message()` створює MTOM-транспорт із вкладеннями цього виклику, формує `PayloadInfo` у копії заголовка,
викликає SOAP-операцію `submitMessage` і
повертає відповідь Zeep без додаткового перетворення. SOAP Fault та інші транспортні помилки логуються і передаються
виклику користувача.

### Отримання очікуючих повідомлень

Контракт конструктора:

```python
AS4Receive(
    wsdl: str | zeep.wsdl.Document,
    transport: zeep.Transport | None = None,   # застарілий спосіб, див. нижче
    plugins: Sequence[Plugin] | None = None,
    header: Header | None = None,
    *,
    c4_party_id: str | None = None,
    session: requests.Session | None = None,
    cache: zeep.cache.Base | None = None,      # кеш для завантаження WSDL
    timeout: int = 300,                        # таймаут завантаження WSDL
    operation_timeout: int | None = 120,       # таймаут кожного SOAP-виклику
)
```

`c4_party_id` використовується як `finalRecipient` в операції `listPendingMessages`; тип ідентифікатора
(`c4_party_id_type`) для цього виклику не потрібен. Якщо передано лише `header`, recipient береться з
`header.c4_party_id`; якщо передано обидва, явний `c4_party_id` має пріоритет. Якщо не передано жодного,
конструктор піднімає `ValueError`.

Конструктор **не ходить у мережу**. WSDL завантажується ліниво під час першого виклику, один раз (під
`threading.Lock`). Невдале завантаження не кешується: помилка виходить із першого `next()` генератора, а наступне
опитування пробує знову.

Кожен SOAP-виклик обмежений `operation_timeout` (за замовчуванням 120 с). `None` вимикає таймаут — тоді виклик і
потік, у якому він виконується, можуть висіти вічно.

```python
from requests import Session
from zeep.plugins import HistoryPlugin

from pyAS4.AS4Client import AS4Receive

session = Session()
session.auth = ("domibus-user", "domibus-password")

receiver = AS4Receive(
    "https://domibus.example.eu/services/wsplugin?wsdl",
    session=session,
    plugins=[HistoryPlugin()],
    c4_party_id="final-recipient",
    operation_timeout=60,
)

for message in receiver.receive_message():
    if message["error"]:
        # Повідомлення вже забране з Domibus: не відкидати, а відповісти помилкою.
        print(message["messageId"], message["error"])
        continue
    print(message["header"]["CollaborationInfo"]["conversationId"])
    for payload in message["payload"]:
        print(payload.get("MimeType"), payload["content"])
```

#### Сумісний (старий) спосіб

Старий виклик працює без змін:

```python
receiver = AS4Receive(
    DOMIBUS_WSDL,
    transport=Transport(session=session),
    plugins=[HistoryPlugin()],
    c4_party_id=DOMIBUS_CLIENT_ID,
)
```

З `transport` беруться `session`, `cache`, `timeout` і `operation_timeout`. Якщо в транспорті `operation_timeout`
не задано (як у `Transport(session=session)`), використовується значення keyword-параметра `operation_timeout`
(120 с), а не нескінченне очікування.

#### Контракт `receive_message()`

`receive_message()` — синхронний генератор. Перший `next()` викликає `listPendingMessages`, далі **кожен `next()`
робить рівно один `retrieveMessage`** і повертає одне повідомлення. Тому генератор можна просувати з потоку
(`await asyncio.to_thread(next, messages, END)`) по одному, як це робить EvidenceRequestReceiver.

```python
class MessageData(TypedDict):
    messageId: str
    header: dict[str, Any]
    payload: list[dict[str, Any]]
    error: str | None
    raw: NotRequired[Any]       # лише коли error не None
```

- `header` — результат `get_dict_header()` (`messageId`, `timestamp`, `Party`, `CollaborationInfo`,
  `MessageProperties`, `PayloadInfo`).
- Кожен елемент `payload` містить копію метаданих частини з `header["PayloadInfo"]` (`href`, `MimeType`,
  `CharacterSet`, `FileName`, ...) та `content`. `content` — це `str`, якщо байти декодуються кодуванням з
  `CharacterSet` частини (UTF-8 за замовчуванням), інакше сирі `bytes` (бінарні вкладення, наприклад PDF).
  Частини зіставляються за `href` і `payloadId` (зовнішні лапки в `href` прибираються), порядок — як у
  `PayloadInfo`; частини без вкладення або з порожнім вмістом пропускаються.
- `error` — `None`, якщо повідомлення розібране повністю. Інакше — опис помилки розбору (`Cannot parse header:
  ...` або `Cannot parse payload: ...`). Тоді `header` містить те, що вдалося прочитати (або `{}`), `payload` —
  сирі вкладення з тіла відповіді (`href`, `contentType`, `content` як `bytes`), а `raw` — незмінену відповідь
  `retrieveMessage`. Генератор після цього продовжує обробку решти пачки.

Обробка помилок:

| Ситуація | Поведінка |
|---|---|
| Немає повідомлень (`listPendingMessages` повертає `[]` або `None`) | генератор нічого не віддає |
| Fault / таймаут / помилка WSDL на `listPendingMessages` | виняток із першого `next()`; нічого ще не забрано |
| Помилка розбору після `retrieveMessage` | повідомлення віддається з `error`, пачка продовжується |
| Fault на `retrieveMessage` | id пропускається (лишається pending у Domibus), пачка продовжується |
| Таймаут / мережева помилка на `retrieveMessage` | пачка завершується; решта — на наступному опитуванні |

Повторні збої `retrieveMessage` для одного id логуються з трейсбеком лише першого разу, далі — одним рядком
`failed again (N times in a row, ...)`. Поточні лічильники доступні через `receiver.retrieve_failures`
(`{messageId: count}`); лічильник скидається після успіху або коли id зникає з pending.

Оскільки після мережевої помилки пачка завершується, один `next()` чекає не більше ніж на один `listPendingMessages`
і один `retrieveMessage`, кожен обмежений `operation_timeout` (плюс одноразове завантаження WSDL, обмежене
`timeout`). Зважайте, що в `requests` таймаут діє на з'єднання та кожне читання з сокета, а не на всю відповідь.

Для отримання одного повідомлення за відомим id є `receiver.retrieve_message(message_id) -> MessageData`
(SOAP-помилки піднімаються, помилки розбору — у `error`).

Асинхронної обгортки (`areceive_message`) свідомо немає: якщо скасувати `await` посеред `retrieveMessage`,
забране повідомлення загубиться. Просувайте генератор через `asyncio.to_thread(next, ...)` і захищайте виклик
`asyncio.shield`, як у EvidenceRequestReceiver.

#### Підтвердження отримання (markAsDownloaded)

У Domibus WS plugin (перевірено за `WebServicePlugin.wsdl` і `webservicePlugin-body.xsd` Domibus 5.0) є лише
операції `submitMessage`, `getStatus`, `listPendingMessages`, `getMessageErrors` і `retrieveMessage`.
`retrieveMessageRequest` містить тільки `messageID`: параметра `markAsDownloaded` і операції
`markMessageAsDownloaded` немає. `retrieveMessage` одразу позначає повідомлення як завантажене, тож окремо
підтвердити його після обробки неможливо: доставка з боку Domibus — at-most-once. Бібліотека гарантує лише те, що
кожне забране повідомлення буде віддане споживачу (за потреби з `error`), а не загублене мовчки.

#### Перехід EvidenceRequestReceiver на 0.3.0

Без змін у коді receiver працює так само, з такими відмінностями:

- `zeep_init()` більше не падає при недоступному WSDL: помилка з'явиться в першому опитуванні й буде оброблена
  backoff-ом у `poll_loop`.
- SOAP-виклики тепер обмежені 120 с замість нескінченного очікування.
- Повідомлення з помилкою розбору тепер приходять у `_handle_message` (раніше губились). `Retrieve(...)` на
  неповному `header` впаде, а виняток залогує `_handle_message`.

Рекомендовані зміни:

1. Таймаути: `AS4Receive(DOMIBUS_WSDL, session=session, plugins=[HistoryPlugin()], c4_party_id=DOMIBUS_CLIENT_ID,
   operation_timeout=SHUTDOWN_TIMEOUT_SEC)` — тоді зупинка за SIGTERM не чекатиме поточний `retrieve` довше
   за цей таймаут.
2. Ознака помилки: на початку `_handle_message` перевіряти `message["error"]`; якщо вона є — логувати
   `messageId`, зберегти `message["raw"]`/`message["payload"]` для розбору й, якщо в `header` є `conversationId`,
   відповісти EDM-помилкою замість звичайної обробки.
3. Бінарні вкладення: `payload["content"]` може бути `bytes` — перевіряти тип перед розбором XML.
4. Підтвердження: Domibus 5.0 його не підтримує (див. вище), змін не потрібно.

#### Приклад реального отриманого повідомлення

Нижче наведено анонімізований приклад повідомлення, отриманого від Domibus у сценарії OOTS `ExecuteQueryRequest`.
Операційні ідентифікатори та персональні дані замінені демонстраційними значеннями.

```python
import datetime

messages = [
    {
        "messageId": "00000000-0000-0000-0000-000000000001@domibus.eu",
        "header": {
            "messageId": "00000000-0000-0000-0000-000000000001@domibus.eu",
            "timestamp": datetime.datetime(2026, 9, 4, 10, 16, 33, 679505),
            "Party": {
                "From": {
                    "name": "domibus-red",
                    "type": "urn:oasis:names:tc:ebcore:partyid-type:unregistered:oots",
                    "role": "http://sdg.europa.eu/edelivery/gateway",
                },
                "To": {
                    "name": "domibus-blue",
                    "type": "urn:oasis:names:tc:ebcore:partyid-type:unregistered:oots",
                    "role": "http://sdg.europa.eu/edelivery/gateway",
                },
            },
            "CollaborationInfo": {
                "service": "QueryManager",
                "serviceType": "urn:oasis:names:tc:ebcore:ebrs:ebms:binding:1.0",
                "action": "ExecuteQueryRequest",
                "conversationId": "00000000-0000-0000-0000-000000000002",
            },
            "MessageProperties": [
                {
                    "finalRecipient": "EXAMPLE_PROVIDER",
                    "type": "urn:oasis:names:tc:ebcore:partyid-type:unregistered:XX",
                },
                {
                    "originalSender": "EXAMPLE_REQUESTER",
                    "type": "urn:oasis:names:tc:ebcore:partyid-type:unregistered:XX",
                },
            ],
            "PayloadInfo": [
                {
                    "href": "cid:ootsPayload@er.oots.eu",
                    "MimeType": "application/x-ebrs+xml",
                }
            ],
        },
        "payload": [
            {
                "href": "cid:ootsPayload@er.oots.eu",
                "MimeType": "application/x-ebrs+xml",
                "content": """\
<query:QueryRequest
    xmlns:query="urn:oasis:names:tc:ebxml-regrep:xsd:query:4.0"
    xmlns:rim="urn:oasis:names:tc:ebxml-regrep:xsd:rim:4.0"
    xmlns:sdg="http://data.europa.eu/p4s"
    xmlns:xsi="http://www.w3.org/2001/XMLSchema-instance"
    id="urn:uuid:00000000-0000-0000-0000-000000000003"
    xml:lang="EN">
  <!-- Скорочено: SpecificationIdentifier, Procedure, Requirements тощо -->
  <query:Query queryDefinition="DocumentQuery">
    <rim:Slot name="NaturalPerson">
      <rim:SlotValue xsi:type="rim:AnyValueType">
        <sdg:Person>
          <sdg:LevelOfAssurance>Substantial</sdg:LevelOfAssurance>
          <sdg:Identifier schemeID="eidas">XX/YY/REDACTED</sdg:Identifier>
          <sdg:FamilyName>REDACTED</sdg:FamilyName>
          <sdg:GivenName>REDACTED</sdg:GivenName>
          <sdg:DateOfBirth>REDACTED</sdg:DateOfBirth>
        </sdg:Person>
      </rim:SlotValue>
    </rim:Slot>
  </query:Query>
</query:QueryRequest>""",
            }
        ],
    }
]
```

Це Python-структура, а не готовий JSON: поле `timestamp` містить
`datetime.datetime`. Перед серіалізацією в JSON його потрібно перетворити, наприклад, через `timestamp.isoformat()`.
Повний XML payload доступний у
`message["payload"][0]["content"]`; MIME-тип доступний у `message["payload"][0]["MimeType"]` і також залишається
в `message["header"]["PayloadInfo"]` за тим самим `href`.

### Робота з заголовками AS4

```python
from pyAS4.header import Header

# Створіть заголовок AS4
header = Header(
    c1_party_id="sender-id",
    c1_party_id_type="urn:fdc:peppol.eu:2017:identifiers:C1",
    c2_party_id="recipient-id",
    c2_party_id_type="urn:fdc:peppol.eu:2017:identifiers:C2",
    c3_party_id="intermediary-id",
    c3_party_id_type="urn:fdc:peppol.eu:2017:identifiers:C3",
    c4_party_id="carrier-id",
    c4_party_id_type="urn:fdc:peppol.eu:2017:identifiers:C4",
    conversationid="unique-conversation-id",
    service="http://docs.oasis-open.org/ebxml-msg/as4/200902/service",
    service_type="urn:oasis:names:tc:ebcore:ebrs:ebms:binding:1.0",
    action="http://docs.oasis-open.org/ebxml-msg/as4/200902/action",
)
```

## Структура проєкту

```text
pyAS4/
├── pyAS4/
│   ├── __init__.py           # Точка входу бібліотеки
│   ├── AS4Client.py          # AS4Client, AS4Send та AS4Receive
│   └── header.py             # Клас Header для керування AS4-заголовками
├── README.md                 # Цей файл
├── pyproject.toml            # Конфігурація проєкту (PEP 517/518)
└── uv.lock                   # Зафіксовані залежності для uv
```

## Архітектура

- **AS4Send / AS4Receive** — базові клієнти для відправлення й отримання AS4-повідомлень через WSDL, транспорт та
  плагіни Zeep. `AS4Send` використовує повний AS4-заголовок, тоді як `AS4Receive` може працювати лише з
  `finalRecipient`.

- **Header** — клас для конструювання та керування ebXML AS4-заголовками повідомлень. Генерує XML на основі стандартів
  OASIS ebXML.

- **MtomTransport** — транспорт із підтримкою MTOM/XOP для обробки великих бінарних вкладень.

## Стандарти та протоколи

Проєкт реалізує наступні стандарти:

- **OASIS ebXML AS4 v3.0** - Асинхронна обробка SOAP повідомлень
- **MTOM/XOP** - SOAP з вкладеннями (передача великих файлів)

## Автор

Andrey Shapovalov (mt.andrey@gmail.com)

## Ліцензія

EUPL v1.2

## Поточна версія

0.4.0

### Ще не випущено

- REST: властивості з `add_message_property()` більше не губляться під час відправлення.
- REST: `header["MessageProperties"]` має ту саму форму, що й для WS (раніше `name`/`value`/`type`).
- REST: HTTP 202 піднімає `MessageNotSubmittedError` замість звичайного результату.
- REST: збій одного вкладення не відкидає решту; мережева помилка на вкладенні завершує пачку.
- REST: облікові дані не надсилаються на інший хост чи схему з посилання `next`.
- REST: відповідь із `metadata: null` після відправлення більше не спричиняє виняток.

### Зміни у 0.4.0

- Додано підтримку Domibus REST Plugin: `AS4Send` і `AS4Receive` приймають `plugin="REST"` (+ `username`, `password`).
- `plugin="WS"` (SOAP) лишається за замовчуванням, але видає `DeprecationWarning`; підтримку буде припинено в Domibus 6.0.

### Зміни у 0.3.0

- `AS4Receive`: конструктор не ходить у мережу, WSDL завантажується ліниво й один раз; невдале завантаження
  не кешується.
- `AS4Receive` приймає keyword-параметри `session`, `cache`, `timeout`, `operation_timeout` (за замовчуванням
  120 с, також для старого `transport` без таймауту). `wsdl` може бути розібраним `zeep.wsdl.Document`.
- `MessageData` отримав поле `error` (і `raw` для невдало розібраних повідомлень): повідомлення, забране з
  Domibus, більше не губиться через помилку розбору, а пачка не переривається.
- `payload["content"]` декодується кодуванням з `CharacterSet`; бінарний вміст повертається як `bytes`.
- Порожня відповідь `listPendingMessages` (`None`) більше не кидає `TypeError`.
- Мережева помилка на `retrieveMessage` завершує пачку; повторні збої одного id логуються без трейсбека,
  лічильник — `retrieve_failures`. Додано `retrieve_message(message_id)`.
- Задокументовано відсутність `markAsDownloaded` у Domibus WS plugin і перехід для EvidenceRequestReceiver.

### Зміни у 0.1.24

- Виправлено втрату `MimeType` та інших властивостей `PartInfo` під час отримання повідомлень:
  `get_payload()` копіює метадані з `header["PayloadInfo"]` і додає відповідний `content`.
- Збережено підтримку одиничного та множинних payload, нормалізацію лапок у `href`,
  порядок частин заголовка й пропуск частин без вмісту без зміни вхідних структур.
- Додано регресійні тести для ланцюжка `_payload_info()` → `get_payload()`,
  різних MIME-типів, порядку вкладень і додаткових властивостей.

### Зміни у 0.1.23

- Виправлено параметр `submitMessage`: вкладення передаються через `payload` замість `body`.
- Додано `Header.add_message_property(name, value, property_type=None)` для додавання
  властивостей у `MessageProperties` з необов'язковим атрибутом `type`.

## Внески

Розробка ведеться у [репозиторії pyAS4 на GitHub](https://github.com/AndreyShapovalovVN/pyAS4).

## Контакти

Для питань та пропозицій звертайтеся:

- Email: mt.andrey@gmail.com

---

Примітка: Бібліотека розроблена для роботи з системами електронної доставки, що відповідають стандартам OASIS ebXML AS4,
та особливо для проєктів, що використовують OOTS мережу.

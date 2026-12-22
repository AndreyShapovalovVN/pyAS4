import base64
import logging
import threading
import uuid
import warnings
from collections.abc import Generator, Sequence
from io import BytesIO
from types import TracebackType
from typing import Any, Literal, NotRequired, Self, TypedDict

from pymtom_xop import MtomAttachment, MtomTransport
from requests import Session
from requests.exceptions import ConnectionError as RequestsConnectionError
from requests.exceptions import RequestException, Timeout
from zeep import Client, Settings, Transport
from zeep.cache import Base as CacheBase
from zeep.exceptions import Fault, TransportError
from zeep.plugins import Plugin
from zeep.wsdl import Document

from pyAS4 import rest
from pyAS4.header import Header, get_dict_header
from pyAS4.rest import RestPluginClient

_logger = logging.getLogger(__name__)

# Real class for isinstance checks; ``Document`` itself is what loads the WSDL.
_DocumentType = Document

PluginName = Literal["REST", "WS"]
_PLUGINS: tuple[str, ...] = ("REST", "WS")
_WS_DEPRECATION = (
    'plugin="WS" (Domibus SOAP WS Plugin) is deprecated and will not be supported in Domibus 6.0. '
    'Use plugin="REST" (Domibus REST Plugin).'
)


def _resolve_plugin(plugin: str) -> PluginName:
    """Validate the ``plugin`` argument and warn that ``WS`` is deprecated.

    Called from a constructor, so the warning points at the caller's line.
    """
    if plugin not in _PLUGINS:
        raise ValueError(f"plugin must be 'REST' or 'WS', got {plugin!r}")
    if plugin == "WS":
        warnings.warn(_WS_DEPRECATION, DeprecationWarning, stacklevel=3)
    return plugin  # type: ignore[return-value]


class MessageData(TypedDict):
    """One message yielded by :meth:`AS4Receive.receive_message`.

    ``payload`` items are copies of the matching ``header["PayloadInfo"]`` part (``href``,
    ``MimeType``, ``CharacterSet``, ...) plus ``content``: ``str`` when the bytes decode
    with the part's ``CharacterSet`` (UTF-8 by default), otherwise the raw ``bytes``.

    ``error`` is ``None`` for a message that was parsed completely. Otherwise it describes
    what failed; ``header`` and ``payload`` then hold whatever could be read (``payload``
    falls back to the raw body attachments: ``href``, ``contentType``, ``content`` as
    ``bytes``) and ``raw`` holds the untouched ``retrieveMessage`` response. The message
    has already been taken from Domibus, so the caller must handle it (e.g. reply with an
    error) instead of dropping it.
    """

    messageId: str
    header: dict[str, Any]
    payload: list[dict[str, Any]]
    error: str | None
    raw: NotRequired[Any]


class Payload(TypedDict):
    """One MTOM payload accepted by :meth:`AS4Send.send_message`."""

    content: bytes | str
    content_type: str
    cid: NotRequired[str]


class SubmitResult(TypedDict):
    """Same shape for both plugins: empty strings where Domibus gives no value."""

    messageID: str
    messageEntityID: str


def normalize_submit_response(response: object) -> SubmitResult:
    """Turn a WS (zeep) or REST (``MessageDetails`` JSON) submit answer into :class:`SubmitResult`. Never raises."""
    if isinstance(response, str):
        return SubmitResult(messageID=response, messageEntityID="")

    def field(name: str) -> str:
        value = response.get(name) if isinstance(response, dict) else getattr(response, name, None)
        if isinstance(value, (list, tuple)):
            value = value[0] if value else None
        return "" if value is None else str(value)

    if isinstance(response, dict) and "metadata" in response:
        info = (response.get("metadata") or {}).get("message_info") or {}
        return SubmitResult(messageID=str(info.get("message_id") or ""), messageEntityID=field("id"))
    return SubmitResult(messageID=field("messageID"), messageEntityID=field("messageEntityID"))


def _open_io(content: bytes | str | None, encoding_b64: bool = False) -> BytesIO:
    """Повертає `BytesIO` для payload; за потреби кодує вміст у base64."""
    _logger.debug("Opening payload content of type %s", type(content).__name__)

    if content is None:
        raise ValueError("Content cannot be None")

    if isinstance(content, str):
        return BytesIO(content.encode("utf-8"))

    if encoding_b64:
        return BytesIO(base64.b64encode(content))

    return BytesIO(content)


def _norm_cid(cid: str | bytes) -> str:
    """Нормалізує Content-ID для використання в SOAP payloadId."""
    # CID у payloadId має бути без кутових дужок і без префікса `cid:`.
    cid = cid.decode() if isinstance(cid, bytes) else cid

    if not cid:
        return ""
    cid = cid.strip().strip("<>").strip()
    if cid.lower().startswith("cid:"):
        cid = cid[4:]
    return cid


def attachment(files: Sequence[Payload], attachments: list[MtomAttachment] | None = None) -> list[MtomAttachment]:
    """
    Додає вкладення до списку `attachments` на основі переданих файлів.
    Кожен файл у списку `files` повинен бути словником з ключами
    `content`, `content_type` та необов'язковим `cid`.
    :param files:
    :param attachments:
    :return:
    """
    if attachments is None:
        attachments = []
    for file in files:
        attachments.append(
            MtomAttachment(
                file=_open_io(file.get("content")),
                content_type=file.get("content_type"),
                cid=f"<{_norm_cid(file.get('cid', str(uuid.uuid4())))}>",
            )
        )
    return attachments


def _decode_content(value: Any, charset: str | None = None) -> str | bytes | None:
    """Decode payload bytes as text when possible, otherwise return them unchanged."""
    if value is None or isinstance(value, str):
        return value
    data = bytes(value)
    try:
        return data.decode(charset or "utf-8")
    except (UnicodeDecodeError, LookupError):
        return data


def get_payload(user_message: dict[str, Any], body: Any) -> list[dict[str, Any]]:
    """
    Перетворює частини повідомлення та payload на список словників для зручності обробки.

    ``content`` — текст, якщо байти декодуються кодуванням ``CharacterSet`` частини
    (UTF-8 за замовчуванням), інакше сирі ``bytes`` (бінарні вкладення).
    :param user_message:
    :param body:
    :return:
    """

    payloads = body.payload
    if isinstance(payloads, list):
        _logger.info("Received %d payloads in part", len(payloads))
    else:
        payloads = [payloads]
        _logger.info("Received a single payload in part, wrapping in lists")

    meta_parts = []
    for part in user_message.get("PayloadInfo", []):
        # PayloadInfo already contains the flattened PartInfo metadata.
        m = dict(part)
        m["href"] = part.get("href", "").strip('"')

        for payload in payloads:
            if payload.payloadId == m["href"]:
                m.update({"content": _decode_content(payload.value, m.get("CharacterSet"))})
        if not m.get("content"):
            _logger.error("Part %s has no content, skipping", part.get("href", ""))
            continue
        meta_parts.append(m)
    return meta_parts


class AS4Client:
    """
    Base class for AS4 clients: keeps the WSDL location, transport, plugins and header.

    :ivar wsdl: The URL or path to the WSDL (or an already parsed
        :class:`zeep.wsdl.Document`).
    :ivar transport: The transport object that handles the communication layer.
    :ivar plugins: zeep plugins, such as HistoryPlugin.
    :ivar header: The AS4 header used for outgoing messages (optional).
    :ivar plugin: ``"REST"`` or ``"WS"``, the Domibus plugin this client talks to.
    """

    plugin: PluginName

    def __init__(
        self,
        wsdl: str | Document,
        transport: Transport | None,
        plugins: Sequence[Plugin] | None,
        header: Header | None,
    ):
        self.wsdl = wsdl
        self.transport = transport
        self.plugins: list[Plugin] = list(plugins or [])
        self.header = header

        self.settings = Settings(strict=False, xml_huge_tree=True)
        self.client: Client | None = None

        self._wsdl_lock = threading.Lock()
        self._document: Document | None = wsdl if isinstance(wsdl, _DocumentType) else None
        self._owns_session = False
        self._loader: Transport | None = None

        # ``self.plugin`` is set by the subclass constructor before this runs.
        self._rest: RestPluginClient | None = None

    def _setup_rest(
        self,
        wsdl: str | Document,
        transport: Transport | None,
        username: str | None,
        password: str | None,
        operation_timeout: int | None,
    ) -> None:
        """Create the REST client on the shared session (plugin ``REST`` only)."""
        if transport is not None:
            raise ValueError("transport is supported only with plugin='WS'")
        if not isinstance(wsdl, str):
            raise TypeError("With plugin='REST' the first argument is the REST API base URL (str)")
        if not username or not password:
            raise ValueError("username and password are required with plugin='REST'")
        self._rest = RestPluginClient(
            base_url=wsdl,
            session=self.session,
            username=username,
            password=password,
            timeout=operation_timeout,
        )

    def _init_session(
        self,
        session: Session | None,
        cache: CacheBase | None,
        timeout: int,
        operation_timeout: int | None,
    ) -> None:
        """Set up the shared HTTP session and the transport used to load the WSDL."""
        self._owns_session = session is None
        self.session: Session = session if session is not None else Session()
        self.cache = cache
        self.timeout = timeout
        self.operation_timeout = operation_timeout

        # Creating a zeep Transport mounts the file:// adapter and sets User-Agent on the
        # session. Do it once here, so later per-call transports only overwrite existing
        # keys and never resize the session's dicts while another thread uses them.
        # No network access happens here.
        self._loader = Transport(
            cache=self.cache,
            timeout=self.timeout,
            operation_timeout=self.operation_timeout,
            session=self.session,
        )

    def _get_document(self) -> Document:
        """Return the parsed WSDL, parsing it once. A failed load is not cached."""
        document = self._document
        if document is not None:
            return document
        with self._wsdl_lock:
            if self._document is None:
                _logger.debug("Loading WSDL %s", self.wsdl)
                # zeep annotates `transport` as type[Transport], but it takes an instance.
                self._document = Document(self.wsdl, self._loader, settings=self.settings)  # type: ignore[arg-type]
            return self._document

    def close(self) -> None:
        """Close the HTTP session if this instance created it."""
        if self._owns_session:
            self.session.close()

    def __enter__(self) -> Self:
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        self.close()


class MtomTransportProtocol(Transport):
    def add_files(self, files: list[MtomAttachment]) -> None: ...


class AS4Send(AS4Client):
    """
    Reusable, thread-safe AS4 sender (Domibus ``submitMessage``).

    Create one instance per service and call :meth:`send_message` as many times as
    needed, also from several threads (for example via ``asyncio.to_thread``).
    The WSDL is parsed once, lazily, and shared; the HTTP session is shared; every
    call gets its own :class:`MtomTransport` with only its own attachments and its
    own copy of the header.

    Recommended::

        sender = AS4Send(wsdl=WSDL_URL, session=session, plugins=[history])
        sender.send_message(payloads, header=header)

    The older form ``AS4Send(wsdl, transport=MtomTransport(...), plugins, header)``
    followed by ``send_message(payloads)`` still works: ``session``, ``cache`` and
    timeouts are taken from ``transport``, but attachments are no longer added to it.
    """

    def __init__(
        self,
        wsdl: str | Document,
        transport: Transport | None = None,
        plugins: Sequence[Plugin] | None = None,
        header: Header | None = None,
        *,
        session: Session | None = None,
        cache: CacheBase | None = None,
        timeout: int = 300,
        operation_timeout: int | None = None,
        plugin: PluginName = "WS",
        username: str | None = None,
        password: str | None = None,
    ):
        """
        :param wsdl: WSDL URL, path, or an already parsed :class:`zeep.wsdl.Document`.
            With ``plugin="REST"`` it is the REST API base URL, e.g.
            ``https://domibus.example.eu/domibus/api/rest-plugin/v1``.
        :param transport: (Legacy) a zeep ``Transport``/``MtomTransport`` used only as a
            source of ``session``, ``cache`` and timeouts. Takes precedence over the
            corresponding keyword arguments. Only with ``plugin="WS"``.
        :param plugins: zeep plugins used for every call. They are shared between calls
            (and threads), so they must be safe for that use. Only with ``plugin="WS"``.
        :param header: Default header used when :meth:`send_message` gets none.
            It is never modified.
        :param session: Shared ``requests.Session``. If omitted (and no ``transport``),
            the instance creates one and closes it in :meth:`close`.
        :param cache: zeep cache used when loading the WSDL. Only with ``plugin="WS"``.
        :param timeout: Timeout for loading the WSDL (``zeep.Transport`` ``timeout``).
        :param operation_timeout: Timeout for the ``submitMessage`` POST (or the REST
            ``POST /messages`` request).
        :param plugin: ``"REST"`` (Domibus REST Plugin) or ``"WS"`` (Domibus SOAP WS Plugin,
            the default for now). ``"WS"`` is deprecated and will not be supported in Domibus 6.0.
        :param username: Basic-auth user; required with ``plugin="REST"``.
        :param password: Basic-auth password; required with ``plugin="REST"``.
        :raises TypeError: If ``transport`` is not a zeep ``Transport``.
        :raises ValueError: For an unknown ``plugin`` or missing REST credentials.
        """
        self.plugin = _resolve_plugin(plugin)
        if self.plugin == "WS" and transport is not None and not isinstance(transport, Transport):
            raise TypeError("Transport must be an instance of zeep.Transport (e.g. MtomTransport)")

        super().__init__(wsdl, transport, plugins, header)

        self._extra_headers: dict[str, str] = {}
        if transport is not None:
            session = getattr(transport, "session", None)
            cache = getattr(transport, "cache", None)
            timeout = getattr(transport, "load_timeout", timeout)
            operation_timeout = getattr(transport, "operation_timeout", None)
            self._extra_headers = dict(getattr(transport, "headers", None) or {})

        self._init_session(session, cache, timeout, operation_timeout)
        if self.plugin == "REST":
            self._setup_rest(wsdl, transport, username, password, operation_timeout)

    def _new_transport(self, files: list[MtomAttachment]) -> MtomTransport:
        transport = MtomTransport(
            cache=self.cache,
            timeout=self.timeout,
            operation_timeout=self.operation_timeout,
            session=self.session,
        )
        if self._extra_headers:
            transport.update_headers(dict(self._extra_headers))
        transport.add_files(files=files)
        return transport

    def send_message(self, payloads: Sequence[Payload], header: Header | None = None) -> SubmitResult:
        """
        Send one AS4 message with the given payloads.

        Builds the MTOM attachments, a fresh :class:`MtomTransport` on the shared session
        and a zeep ``Client`` on the shared WSDL, adds PartInfo to a copy of the header
        and calls ``submitMessage``. Neither ``header`` nor the default header is changed.

        :param payloads: Payloads of this message only.
        :param header: Header for this message; defaults to the one given to the constructor.
        :return: :class:`SubmitResult` with ``messageID`` and ``messageEntityID`` (empty
            string when Domibus gives none), the same for ``plugin="WS"`` and ``plugin="REST"``.
        :raises RuntimeError: If no header is given here or in the constructor.
        :raises pyAS4.rest.MessageNotSubmittedError: ``plugin="REST"`` only: Domibus stored the
            message but did not submit it. Do not resend blindly, the message already exists.
        """
        base_header = header if header is not None else self.header
        if base_header is None:
            raise RuntimeError("Header is required to send a message")

        if self._rest is not None:
            return self._send_rest(payloads, base_header)

        attach = attachment(payloads)
        message_header = base_header.copy()

        client = Client(
            wsdl=self._get_document(),
            transport=self._new_transport(attach),
            settings=self.settings,
            plugins=self.plugins,
        )
        self.client = client

        PayloadType = client.get_type("ns0:LargePayloadType")  # NOSONAR
        bodyload_obj = None
        payload_objs = []

        for file in attach:
            payload_id = f"cid:{_norm_cid(file.get_cid())}"
            # pyrefly: ignore [not-callable]
            obj = PayloadType(
                value=file.get_cid(),
                payloadId=payload_id,
                contentType=file.content_type,
            )
            message_header.payload_append([{"href": payload_id, "mimetype": file.content_type}])
            payload_objs.append(obj)
        try:
            response = client.service.submitMessage(
                _soapheaders=[message_header.element],
                payload=payload_objs,
                bodyload=bodyload_obj,
            )
        except Fault as fault:
            _logger.exception("Fault code: %s, Fault string: %s", fault.code, fault.detail)
            raise
        except Exception:
            _logger.exception("Error sending message")
            raise
        _logger.info("Message sent successfully: %s", response)
        return normalize_submit_response(response)

    def _send_rest(self, payloads: Sequence[Payload], header: Header) -> SubmitResult:
        """Send one message through the Domibus REST Plugin (``POST /messages``)."""
        if self._rest is None:  # pragma: no cover - guarded by send_message
            raise RuntimeError("REST plugin is not configured")
        attachments: list[tuple[str, str, bytes | str]] = []
        for payload in payloads:
            cid = payload.get("cid") or str(uuid.uuid4())
            attachments.append((f"cid:{_norm_cid(cid)}", payload["content_type"], payload["content"]))
        metadata = rest.build_submit_request(header, attachments)
        try:
            response = self._rest.submit(metadata)
        except (RequestException, rest.MessageNotSubmittedError):
            _logger.exception("Error sending message through REST plugin")
            raise
        result = normalize_submit_response(response)
        _logger.info("Message submitted via REST plugin: %s", result)
        return result


def _raw_payloads(body: Any) -> list[dict[str, Any]]:
    """Best-effort list of the attachments in a ``retrieveMessage`` body. Never raises."""
    try:
        payloads = getattr(body, "payload", None)
        if payloads is None:
            return []
        if not isinstance(payloads, list):
            payloads = [payloads]
        return [
            {
                "href": getattr(item, "payloadId", None),
                "contentType": getattr(item, "contentType", None),
                "content": getattr(item, "value", None),
            }
            for item in payloads
        ]
    except Exception:
        _logger.exception("Cannot read raw payloads")
        return []


def _describe(exc: BaseException) -> str:
    return f"{type(exc).__name__}: {exc}"


# Errors that mean "Domibus is not reachable / not answering in time" rather than
# "this one message is broken". After one of these the batch stops, so a single
# ``next()`` never waits for more than one hanging call after the list request.
_TRANSPORT_ERRORS: tuple[type[BaseException], ...] = (RequestException, TransportError)
# REST: an HTTP status (HTTPError) is a problem with one message; only no connection or
# no answer in time counts as "Domibus is not reachable".
_REST_TRANSPORT_ERRORS: tuple[type[BaseException], ...] = (RequestsConnectionError, Timeout)


class AS4Receive(AS4Client):
    """
    AS4 receiver for the Domibus WS plugin (``listPendingMessages`` + ``retrieveMessage``).

    The constructor does no network I/O: the WSDL is loaded on first use, once, and a
    failed load is retried on the next call. Every SOAP call is bounded by
    ``operation_timeout``.

    Recommended::

        receiver = AS4Receive(WSDL_URL, session=session, c4_party_id="party-4", operation_timeout=60)
        for message in receiver.receive_message():
            if message["error"]:
                ...  # already taken from Domibus: reply with an error, do not drop it
            ...

    The older form ``AS4Receive(wsdl, transport=Transport(session=...), plugins=[...],
    c4_party_id=...)`` still works; ``session``, ``cache`` and timeouts are taken from
    ``transport``. If that transport has no ``operation_timeout``, the
    ``operation_timeout`` keyword (default 120 s) is used instead of waiting forever.

    Domibus WS plugin (checked against Domibus 5.0 ``WebServicePlugin.wsdl``) has no
    ``markAsDownloaded`` parameter and no ``markMessageAsDownloaded`` operation:
    ``retrieveMessage`` marks the message as downloaded. Delivery is therefore
    at-most-once on the Domibus side; this class makes sure every retrieved message is
    yielded (possibly with ``error`` set) and never lost silently.
    """

    def __init__(
        self,
        wsdl: str | Document,
        transport: Transport | None = None,
        plugins: Sequence[Plugin] | None = None,
        header: Header | None = None,
        *,
        c4_party_id: str | None = None,
        session: Session | None = None,
        cache: CacheBase | None = None,
        timeout: int = 300,
        operation_timeout: int | None = 120,
        plugin: PluginName = "WS",
        username: str | None = None,
        password: str | None = None,
    ):
        """
        :param wsdl: WSDL URL, path, or an already parsed :class:`zeep.wsdl.Document`.
            With ``plugin="REST"`` it is the REST API base URL, e.g.
            ``https://domibus.example.eu/domibus/api/rest-plugin/v1``.
        :param transport: (Legacy) zeep ``Transport`` used as a source of ``session``,
            ``cache`` and timeouts; its values take precedence over the
            keyword arguments (a missing ``operation_timeout`` falls back to the keyword).
            Only with ``plugin="WS"``.
        :param plugins: zeep plugins, e.g. ``[HistoryPlugin()]``. Only with ``plugin="WS"``.
        :param header: Full header; only ``header.c4_party_id`` is used.
        :param c4_party_id: ``finalRecipient`` for ``listPendingMessages`` (WS) or the
            ``final_recipient`` filter (REST); wins over ``header``.
        :param session: Shared ``requests.Session``. If omitted (and no ``transport``), the
            instance creates one and closes it in :meth:`close`.
        :param cache: zeep cache used when loading the WSDL. Only with ``plugin="WS"``.
        :param timeout: Timeout for loading the WSDL.
        :param operation_timeout: Timeout (seconds) for each SOAP or REST call. ``None``
            disables it, which lets a call (and the thread running it) hang forever.
        :param plugin: ``"REST"`` (Domibus REST Plugin) or ``"WS"`` (Domibus SOAP WS Plugin,
            the default for now). ``"WS"`` is deprecated and will not be supported in Domibus 6.0.
        :param username: Basic-auth user; required with ``plugin="REST"``.
        :param password: Basic-auth password; required with ``plugin="REST"``.
        :raises ValueError: If neither ``header`` nor ``c4_party_id`` is given, or for an
            unknown ``plugin`` or missing REST credentials.
        :raises TypeError: If ``transport`` is not a zeep ``Transport``.
        """
        self.plugin = _resolve_plugin(plugin)
        if self.plugin == "WS" and transport is not None and not isinstance(transport, Transport):
            raise TypeError("Transport must be an instance of zeep.Transport")

        super().__init__(wsdl, transport, plugins, header)

        resolved_c4_party_id = c4_party_id or getattr(header, "c4_party_id", None)
        if not resolved_c4_party_id:
            raise ValueError("Either header or c4_party_id must be provided")
        self.c4_party_id: str = resolved_c4_party_id

        if transport is not None:
            session = getattr(transport, "session", None)
            cache = getattr(transport, "cache", None)
            timeout = getattr(transport, "load_timeout", timeout)
            legacy_operation_timeout = getattr(transport, "operation_timeout", None)
            if legacy_operation_timeout is not None:
                operation_timeout = legacy_operation_timeout

        self._init_session(session, cache, timeout, operation_timeout)
        if self.plugin == "REST":
            self._setup_rest(wsdl, transport, username, password, operation_timeout)

        self._client_lock = threading.Lock()
        # message ID -> consecutive retrieveMessage failures (cleared on success or when
        # the ID is no longer pending).
        self._retrieve_failures: dict[str, int] = {}

    # -- infrastructure ---------------------------------------------------------

    def _get_client(self) -> Client:
        """Return the zeep client, creating it (and loading the WSDL) on first use."""
        client = self.client
        if client is not None:
            return client
        with self._client_lock:
            if self.client is None:
                self.client = Client(
                    wsdl=self._get_document(),
                    transport=self._loader,
                    settings=self.settings,
                    plugins=self.plugins,
                )
            return self.client

    @property
    def retrieve_failures(self) -> dict[str, int]:
        """Message IDs whose ``retrieveMessage`` keeps failing, with the failure count."""
        return dict(self._retrieve_failures)

    # -- SOAP operations --------------------------------------------------------

    def _get_pending(self) -> list[str]:
        """Return the IDs of pending messages for ``c4_party_id`` (``[]`` when none).

        :raises Fault: SOAP Fault from Domibus.
        :raises Exception: Transport errors (including timeouts) and WSDL load errors.
        """
        try:
            response = self._get_client().service.listPendingMessages(finalRecipient=self.c4_party_id)
        except Fault as fault:
            _logger.error("listPendingMessages fault: code=%s, string=%s", fault.code, fault.message)
            raise
        except Exception as exc:
            _logger.error("listPendingMessages failed: %s", _describe(exc))
            raise

        # zeep unwraps listPendingMessagesResponse to its only child, the repeated
        # messageID: a list, [] when there is nothing, or None for an empty body.
        if response is None:
            items: list[Any] = []
        elif isinstance(response, list):
            items = response
        else:
            items = [response]

        ids: list[str] = []
        for item in items:
            message_id = getattr(item, "messageId", None) or item
            if message_id is None or not str(message_id).strip():
                _logger.warning("Pending item without message ID: %r", item)
                continue
            ids.append(str(message_id).strip())
        _logger.debug("Received %d pending messages", len(ids))
        return ids

    def _parse(self, message_id: str, retrieved: Any) -> MessageData:
        """Convert a ``retrieveMessage`` response into :class:`MessageData`. Never raises."""
        header: dict[str, Any] = {}
        payload: list[dict[str, Any]] = []
        error: str | None = None
        try:
            header = get_dict_header(retrieved.header.ebMSHeaderInfo.UserMessage)
        except Exception as exc:
            error = f"Cannot parse header: {_describe(exc)}"
            _logger.exception("Message %s: cannot parse header", message_id)
        else:
            try:
                payload = get_payload(header, retrieved.body)
            except Exception as exc:
                error = f"Cannot parse payload: {_describe(exc)}"
                _logger.exception("Message %s: cannot parse payload", message_id)

        message = MessageData(messageId=message_id, header=header, payload=payload, error=error)
        if error is not None:
            message["payload"] = _raw_payloads(getattr(retrieved, "body", None))
            message["raw"] = retrieved
            _logger.error("Message %s was retrieved but not parsed; yielding it with error: %s", message_id, error)
        return message

    def retrieve_message(self, message_id: str) -> MessageData:
        """Retrieve one message by ID and parse it.

        After this call Domibus treats the message as downloaded. Parsing problems do not
        raise: they are reported in ``MessageData["error"]``.

        :raises Fault: SOAP Fault from ``retrieveMessage``.
        :raises Exception: Transport errors (including timeouts).
        """
        if self._rest is not None:
            return self._rest_to_message(message_id, self._rest.download(message_id))[0]
        retrieved = self._get_client().service.retrieveMessage(messageID=message_id)
        return self._parse(message_id, retrieved)

    def _rest_to_message(self, message_id: str, details: dict[str, Any]) -> tuple[MessageData, bool]:
        """Convert a REST ``MessageDetails`` answer into :class:`MessageData`. Never raises.

        Attachments that are not embedded in the answer are fetched one by one. A problem
        is reported in ``error``; ``payload`` keeps the attachments that could be read and
        ``raw`` the untouched answer. After a transport error no more attachments are fetched.

        :return: The message, and whether Domibus is still reachable.
        """
        header: dict[str, Any] = {}
        payload: list[dict[str, Any]] = []
        errors: list[str] = []
        reachable = True
        try:
            header = rest.message_header(details)
            attachments = rest.attachments_of(details)
        except Exception as exc:
            errors.append(_describe(exc))
            attachments = []
            _logger.exception("Message %s: cannot parse REST answer", message_id)

        for attachment_obj in attachments:
            content_id = attachment_obj.get("content_id")
            try:
                data = rest.attachment_data(attachment_obj)
                if data is None:
                    if self._rest is None or attachment_obj.get("id") is None:
                        raise ValueError("attachment has no content")
                    if not reachable:
                        raise ValueError("not fetched after a transport error")
                    data = self._rest.get_attachment(message_id, attachment_obj["id"])
            except Exception as exc:
                errors.append(f"attachment {content_id}: {_describe(exc)}")
                _logger.error("Message %s: cannot read attachment %s", message_id, content_id, exc_info=exc)
                if isinstance(exc, _REST_TRANSPORT_ERRORS):
                    reachable = False
                continue
            payload.append(
                {
                    "href": content_id,
                    "MimeType": attachment_obj.get("content_type"),
                    "name": attachment_obj.get("name"),
                    "content": _decode_content(data),
                }
            )

        error = f"Cannot parse REST message: {'; '.join(errors)}" if errors else None
        message = MessageData(messageId=message_id, header=header, payload=payload, error=error)
        if error is not None:
            message["raw"] = details
            _logger.error("Message %s was retrieved but not parsed; yielding it with error: %s", message_id, error)
        return message, reachable

    def _receive_rest(self) -> Generator[MessageData, None, None]:
        """REST variant of :meth:`receive_message`: list received messages, then download each."""
        if self._rest is None:  # pragma: no cover - guarded by receive_message
            raise RuntimeError("REST plugin is not configured")
        pending = self._rest.list_received_ids(final_recipient=self.c4_party_id)
        for stale in set(self._retrieve_failures) - set(pending):
            del self._retrieve_failures[stale]

        for message_id in pending:
            try:
                details = self._rest.download(message_id)
            except Exception as exc:
                self._record_failure(message_id, exc)
                if isinstance(exc, _REST_TRANSPORT_ERRORS):
                    _logger.warning("Stopping this batch after a transport error; the rest is retried next poll")
                    return
                continue

            if self._retrieve_failures.pop(message_id, None):
                _logger.info("download of %s succeeded after earlier failures", message_id)
            message, reachable = self._rest_to_message(message_id, details)
            yield message
            if not reachable:
                _logger.warning("Stopping this batch after a transport error; the rest is retried next poll")
                return

    def _record_failure(self, message_id: str, exc: BaseException) -> None:
        count = self._retrieve_failures.get(message_id, 0) + 1
        self._retrieve_failures[message_id] = count
        if isinstance(exc, Fault):
            reason = f"Fault code={exc.code}, string={exc.message}"
        else:
            reason = _describe(exc)
        if count == 1:
            # Full traceback once; afterwards one line per poll.
            _logger.error("retrieveMessage %s failed: %s", message_id, reason, exc_info=exc)
        else:
            _logger.error(
                "retrieveMessage %s failed again (%d times in a row, still pending in Domibus): %s",
                message_id,
                count,
                reason,
            )
        if isinstance(exc, _TRANSPORT_ERRORS):
            _logger.warning(
                "retrieveMessage %s hit a transport error; Domibus may already have marked it as "
                "downloaded. If it is not listed as pending again, check it in Domibus.",
                message_id,
            )

    def receive_message(self) -> Generator[MessageData, None, None]:
        """Yield every pending message, one ``retrieveMessage`` per step.

        - ``listPendingMessages`` errors (Fault, timeout, WSDL load) are raised from the
          first ``next()``, nothing has been retrieved at that point.
        - A message whose header/payload cannot be parsed is still yielded, with
          ``error`` set (see :class:`MessageData`): it is never dropped.
        - A ``retrieveMessage`` Fault skips that ID (it stays pending in Domibus and is
          retried on the next poll); repeated failures are logged as one line each.
        - A transport error or timeout on ``retrieveMessage`` ends the batch, so one
          ``next()`` makes at most one call after the list request that can hang for
          ``operation_timeout``.

        With ``plugin="REST"`` the same contract applies: ``GET /messages`` for the
        received messages, then ``POST .../download-request`` per message. Note that
        Domibus marks a message as DOWNLOADED on that POST, even if the answer is lost.
        """
        if self._rest is not None:
            yield from self._receive_rest()
            return

        pending = self._get_pending()
        # Forget failure counters of messages that are no longer pending.
        for stale in set(self._retrieve_failures) - set(pending):
            del self._retrieve_failures[stale]

        for message_id in pending:
            try:
                message = self.retrieve_message(message_id)
            except Exception as exc:
                self._record_failure(message_id, exc)
                if isinstance(exc, _TRANSPORT_ERRORS):
                    _logger.warning("Stopping this batch after a transport error; the rest is retried next poll")
                    return
                continue

            if self._retrieve_failures.pop(message_id, None):
                _logger.info("retrieveMessage %s succeeded after earlier failures", message_id)
            _logger.debug("Retrieved message %s", message_id)
            yield message
        _logger.debug("No more messages to retrieve")

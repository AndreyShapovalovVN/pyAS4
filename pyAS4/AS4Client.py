import base64
import logging
import threading
import uuid
from collections.abc import Generator, Sequence
from io import BytesIO
from types import TracebackType
from typing import Any, NotRequired, Self, TypedDict

from pymtom_xop import MtomAttachment, MtomTransport
from requests import Session
from zeep import Client, Settings, Transport
from zeep.cache import Base as CacheBase
from zeep.exceptions import Fault
from zeep.plugins import HistoryPlugin, Plugin
from zeep.wsdl import Document

from pyAS4.header import Header, get_dict_header

_logger = logging.getLogger(__name__)

# Real class for isinstance checks; ``Document`` itself is what loads the WSDL.
_DocumentType = Document


class MessageData(TypedDict):
    messageId: str
    header: dict[str, Any]
    payload: list[dict[str, str]]


class Payload(TypedDict):
    """One MTOM payload accepted by :meth:`AS4Send.send_message`."""

    content: bytes | str
    content_type: str
    cid: NotRequired[str]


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


def get_payload(user_message: dict[str, Any], body: Any) -> list[dict[str, str]]:
    """
    Перетворює частини повідомлення та payload на список словників для зручності обробки.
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
                m.update({"content": payload.value.decode()})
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
    """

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
    ):
        """
        :param wsdl: WSDL URL, path, or an already parsed :class:`zeep.wsdl.Document`.
        :param transport: (Legacy) a zeep ``Transport``/``MtomTransport`` used only as a
            source of ``session``, ``cache`` and timeouts. Takes precedence over the
            corresponding keyword arguments.
        :param plugins: zeep plugins used for every call. They are shared between calls
            (and threads), so they must be safe for that use.
        :param header: Default header used when :meth:`send_message` gets none.
            It is never modified.
        :param session: Shared ``requests.Session``. If omitted (and no ``transport``),
            the instance creates one and closes it in :meth:`close`.
        :param cache: zeep cache used when loading the WSDL.
        :param timeout: Timeout for loading the WSDL (``zeep.Transport`` ``timeout``).
        :param operation_timeout: Timeout for the ``submitMessage`` POST.
        :raises TypeError: If ``transport`` is not a zeep ``Transport``.
        """
        if transport is not None and not isinstance(transport, Transport):
            raise TypeError("Transport must be an instance of zeep.Transport (e.g. MtomTransport)")

        super().__init__(wsdl, transport, plugins, header)

        self._extra_headers: dict[str, str] = {}
        if transport is not None:
            session = getattr(transport, "session", None)
            cache = getattr(transport, "cache", None)
            timeout = getattr(transport, "load_timeout", timeout)
            operation_timeout = getattr(transport, "operation_timeout", None)
            self._extra_headers = dict(getattr(transport, "headers", None) or {})

        self._owns_session = session is None
        self.session: Session = session if session is not None else Session()
        self.cache = cache
        self.timeout = timeout
        self.operation_timeout = operation_timeout

        # Creating a zeep Transport mounts the file:// adapter and sets User-Agent on the
        # session. Do it once here, so later per-call transports only overwrite existing
        # keys and never resize the session's dicts while another thread uses them.
        self._loader = Transport(
            cache=self.cache,
            timeout=self.timeout,
            operation_timeout=self.operation_timeout,
            session=self.session,
        )

        self._wsdl_lock = threading.Lock()
        self._document: Document | None = wsdl if isinstance(wsdl, _DocumentType) else None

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

    def send_message(self, payloads: Sequence[Payload], header: Header | None = None) -> Any:
        """
        Send one AS4 message with the given payloads.

        Builds the MTOM attachments, a fresh :class:`MtomTransport` on the shared session
        and a zeep ``Client`` on the shared WSDL, adds PartInfo to a copy of the header
        and calls ``submitMessage``. Neither ``header`` nor the default header is changed.

        :param payloads: Payloads of this message only.
        :param header: Header for this message; defaults to the one given to the constructor.
        :return: The ``submitMessage`` response.
        :raises RuntimeError: If no header is given here or in the constructor.
        """
        base_header = header if header is not None else self.header
        if base_header is None:
            raise RuntimeError("Header is required to send a message")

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
        return response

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


class AS4Receive(AS4Client):
    def __init__(
        self,
        wsdl: str,
        transport: Transport,
        plugins: list[HistoryPlugin],
        header: Header | None = None,
        *,
        c4_party_id: str | None = None,
    ):
        """Initialize a receiver from either a full header or a recipient ID."""
        super().__init__(wsdl, transport, plugins, header)

        resolved_c4_party_id = c4_party_id or getattr(header, "c4_party_id", None)
        if not resolved_c4_party_id:
            raise ValueError("Either header or c4_party_id must be provided")
        self.c4_party_id = resolved_c4_party_id

        self.client = Client(
            wsdl=self.wsdl,
            transport=self.transport,
            settings=self.settings,
            plugins=self.plugins,
        )

    def _get_pending(self) -> list[Any]:
        try:
            if self.client is None:
                raise RuntimeError("Client not initialized")
            response = self.client.service.listPendingMessages(finalRecipient=self.c4_party_id)
            _logger.debug("Received %d pending messages", len(response))
            return response
        except Fault as fault:
            _logger.exception("Fault code: %s, Fault string: %s", fault.code, fault.detail)
            raise
        except Exception:
            _logger.exception("Error receiving message")
            raise

    def receive_message(self) -> Generator[MessageData, None, None]:

        for item in self._get_pending():
            message_id = getattr(item, "messageId", None) or str(item)
            if not message_id:
                _logger.warning("Message ID not found in pending item")
                continue

            try:
                if self.client is None:
                    raise RuntimeError("Client not initialized")
                retrieved = self.client.service.retrieveMessage(messageID=message_id)
            except Fault as fault:
                _logger.exception("Fault code: %s, Fault string: %s", fault.code, fault.detail)
                continue
            except Exception:
                _logger.exception("Error retrieving message %s", message_id)
                continue

            header_data = get_dict_header(retrieved.header.ebMSHeaderInfo.UserMessage)
            message = MessageData(
                messageId=message_id,
                header=header_data,
                payload=get_payload(header_data, retrieved.body),
            )

            _logger.debug("Retrieved message %s", message_id)
            yield message
        _logger.debug("No more messages to retrieve")

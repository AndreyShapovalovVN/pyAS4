# pyrefly: ignore [missing-import]

import base64
import logging
import threading
from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
from io import BytesIO
from types import SimpleNamespace
from unittest.mock import Mock, patch

import pytest
from pymtom_xop import MtomAttachment, MtomTransport
from requests import Response, Session
from requests.exceptions import ConnectionError as RequestsConnectionError
from requests.exceptions import ReadTimeout
from zeep import Client, Transport
from zeep.exceptions import Fault
from zeep.plugins import HistoryPlugin
from zeep.wsdl import Document

from pyAS4.AS4Client import AS4Client, AS4Receive, AS4Send, Payload, _norm_cid, _open_io, attachment, get_payload
from pyAS4.header import Header, _payload_info


class TestOpenIO:
    def test_open_io_with_string(self):
        result = _open_io("test content")
        assert isinstance(result, BytesIO)
        assert result.getvalue() == b"test content"

    def test_open_io_with_bytes(self):
        result = _open_io(b"test bytes")
        assert isinstance(result, BytesIO)
        assert result.getvalue() == b"test bytes"

    def test_open_io_with_bytes_base64_encoded(self):
        result = _open_io(b"test bytes", encoding_b64=True)
        assert isinstance(result, BytesIO)
        assert result.getvalue() == base64.b64encode(b"test bytes")

    def test_open_io_with_none_raises_error(self):
        with pytest.raises(ValueError, match="Content cannot be None"):
            _open_io(None)


class TestNormCid:
    def test_norm_cid_with_string(self):
        assert _norm_cid("test-cid") == "test-cid"

    def test_norm_cid_with_bytes(self):
        assert _norm_cid(b"test-cid") == "test-cid"

    def test_norm_cid_with_angle_brackets(self):
        assert _norm_cid("<test-cid>") == "test-cid"

    def test_norm_cid_with_cid_prefix(self):
        assert _norm_cid("cid:test-cid") == "test-cid"

    def test_norm_cid_with_all_prefixes(self):
        assert _norm_cid("<cid:test-cid>") == "test-cid"


class TestAttachment:
    def test_attachment_single_file(self):
        files: list[Payload] = [{"content": b"test content", "content_type": "text/plain", "cid": "test-cid"}]
        result = attachment(files)
        assert len(result) == 1
        assert isinstance(result[0], MtomAttachment)
        assert result[0].content_type == "text/plain"

    def test_attachment_multiple_files(self):
        files: list[Payload] = [
            {"content": b"file1", "content_type": "text/plain", "cid": "cid1"},
            {"content": b"file2", "content_type": "application/xml", "cid": "cid2"},
        ]
        result = attachment(files)
        assert len(result) == 2
        assert result[0].content_type == "text/plain"
        assert result[1].content_type == "application/xml"

    def test_attachment_with_auto_generated_cid(self):
        result = attachment([{"content": b"test", "content_type": "text/plain"}])
        assert len(result) == 1
        assert result[0].get_cid().decode()

    def test_attachment_appends_to_existing_list(self):
        existing = [Mock(spec=MtomAttachment)]
        result = attachment([{"content": b"new", "content_type": "text/plain", "cid": "new-cid"}], attachments=existing)
        assert len(result) == 2
        assert result[0] == existing[0]


class TestGetPayload:
    @pytest.mark.parametrize("multiple", [False, True])
    def test_payload_info_metadata_survives_get_payload(self, multiple):
        parts = [
            SimpleNamespace(
                href='"cid:xml"',
                PartProperties=SimpleNamespace(Property=[
                    SimpleNamespace(name="MimeType", _value_1="application/xml"),
                    SimpleNamespace(name="CharacterSet", _value_1="UTF-8"),
                    SimpleNamespace(name="Description", _value_1="Evidence"),
                ]),
            ),
        ]
        payloads = [SimpleNamespace(payloadId="cid:xml", value=b"<evidence/>")]
        expected = [{
            "href": "cid:xml",
            "MimeType": "application/xml",
            "CharacterSet": "UTF-8",
            "Description": "Evidence",
            "content": "<evidence/>",
        }]
        if multiple:
            parts.append(SimpleNamespace(
                href="cid:json",
                PartProperties=SimpleNamespace(Property=[
                    SimpleNamespace(name="MimeType", _value_1="application/json"),
                    SimpleNamespace(name="FileName", _value_1="evidence.json"),
                ]),
            ))
            payloads.insert(0, SimpleNamespace(payloadId="cid:json", value=b'{"id": 1}'))
            expected.append({
                "href": "cid:json",
                "MimeType": "application/json",
                "FileName": "evidence.json",
                "content": '{"id": 1}',
            })
        source = SimpleNamespace(PayloadInfo=SimpleNamespace(PartInfo=parts))
        source_before = deepcopy(source)
        header = {"PayloadInfo": _payload_info(source)}
        header_before = deepcopy(header)
        body = SimpleNamespace(payload=payloads if multiple else payloads[0])
        body_before = deepcopy(body)

        result = get_payload(header, body)

        assert result == expected
        assert source == source_before
        assert header == header_before
        assert body == body_before
        for metadata, received in zip(header["PayloadInfo"], result):
            assert received is not metadata
            assert received["MimeType"] == metadata["MimeType"]
            assert "content" not in metadata

    def test_get_payload_normalizes_quotes_without_mutating_metadata(self):
        header = {"PayloadInfo": [{"href": '"cid:1"', "MimeType": "text/plain", "custom": "value"}]}
        before = deepcopy(header)
        body = SimpleNamespace(payload=SimpleNamespace(payloadId="cid:1", value=b"text"))

        assert get_payload(header, body) == [
            {"href": "cid:1", "MimeType": "text/plain", "custom": "value", "content": "text"}
        ]
        assert header == before

    def test_get_payload_skips_missing_and_empty_content(self):
        header = {"PayloadInfo": [
            {"href": "cid:missing", "MimeType": "application/xml"},
            {"href": "cid:empty", "MimeType": "text/plain"},
            {"href": "cid:present", "MimeType": "application/json"},
        ]}
        before = deepcopy(header)
        body = SimpleNamespace(payload=[
            SimpleNamespace(payloadId="cid:empty", value=b""),
            SimpleNamespace(payloadId="cid:present", value=b"{}"),
            SimpleNamespace(payloadId="cid:unmatched", value=b"extra"),
        ])

        assert get_payload(header, body) == [
            {"href": "cid:present", "MimeType": "application/json", "content": "{}"}
        ]
        assert header == before


class TestAS4Client:
    def test_as4client_initialization(self):
        client = AS4Client("http://example.com/service?wsdl", Mock(spec=MtomTransport), [], Mock(spec=Header))
        assert client.client is None


class TestHeader:
    @staticmethod
    def _make_header(**kwargs):
        return Header("c1", "type-1", "c2", "type-2", "c3", "type-3", "c4", "type-4", **kwargs)

    def test_default_conversation_id_is_unique_per_header(self):
        first = self._make_header()
        second = self._make_header()

        assert first.conversationid != second.conversationid

    def test_service_type_is_written_to_xml(self):
        header = self._make_header(service_type="custom-service-type")
        service = header.element.find(".//{http://docs.oasis-open.org/ebxml-msg/ebms/v3.0/ns/core/200704/}Service")

        assert service is not None
        assert service.get("type") == "custom-service-type"

    def test_payload_append_adds_part_info_to_header(self):
        header = self._make_header()

        header.payload_append(
            [{"href": "cid:evidence.xml", "mimetype": "application/xml"}]
        )

        namespace = "{http://docs.oasis-open.org/ebxml-msg/ebms/v3.0/ns/core/200704/}"
        part_info = header.element.find(f".//{namespace}PartInfo")
        mime_type = header.element.find(
            f".//{namespace}PartProperties/{namespace}Property[@name='MimeType']"
        )
        assert part_info is not None
        assert part_info.get("href") == "cid:evidence.xml"
        assert mime_type is not None
        assert mime_type.text == "application/xml"


class TestAS4Send:
    @patch("pyAS4.AS4Client.Document")
    @patch("pyAS4.AS4Client.Client")
    @patch("pyAS4.AS4Client.attachment")
    def test_as4send_send_message(self, mock_attachment_func, mock_client_class, _mock_document):
        transport = Mock(spec=MtomTransport)
        header = Mock(spec=Header)
        header.element = Mock()
        header.copy.return_value = header
        mock_attach = Mock(spec=MtomAttachment)
        mock_attach.get_cid.return_value = b"test-cid"
        mock_attach.cid = "<test-cid>"
        mock_attach.content_type = "text/plain"
        mock_attachment_func.return_value = [mock_attach]
        mock_zeep_client = Mock(spec=Client)
        mock_zeep_client.get_type.return_value = Mock

        def submit_message(*, _soapheaders, payload, bodyload):
            assert _soapheaders == [header.element]
            assert len(payload) == 1
            assert payload[0].payloadId == "cid:test-cid"
            assert payload[0].value == b"test-cid"
            assert payload[0].contentType == "text/plain"
            assert bodyload is None
            return "success"

        # Reject unexpected keywords just as the WSDL-bound operation does.
        mock_zeep_client.service.submitMessage.side_effect = submit_message
        mock_client_class.return_value = mock_zeep_client
        client = AS4Send("http://example.com/wsdl", transport, [], header)
        result = client.send_message([{"content": b"test", "content_type": "text/plain"}])
        assert result == {"messageID": "success", "messageEntityID": ""}


_EB3 = "{http://docs.oasis-open.org/ebxml-msg/ebms/v3.0/ns/core/200704/}"


def _real_header() -> Header:
    return Header("c1", "type-1", "c2", "type-2", "c3", "type-3", "c4", "type-4")


def _part_hrefs(element) -> list[str]:
    return [part.get("href") for part in element.iter(f"{_EB3}PartInfo")]


class _FakeClient:
    """Stands in for zeep.Client and records what one send_message call submitted."""

    instances: list["_FakeClient"] = []
    lock = threading.Lock()

    def __init__(self, wsdl, transport, settings, plugins):
        self.wsdl = wsdl
        self.transport = transport
        self.settings = settings
        self.plugins = plugins
        self.submitted: dict = {}
        self.service = SimpleNamespace(submitMessage=self._submit)
        with self.lock:
            self.instances.append(self)

    @staticmethod
    def get_type(_name):
        return lambda **kwargs: SimpleNamespace(**kwargs)

    def _submit(self, *, _soapheaders, payload, bodyload):
        self.submitted = {
            "hrefs": _part_hrefs(_soapheaders[0]),
            "payload_ids": [p.payloadId for p in payload],
            "transport_cids": [f"cid:{_norm_cid(f.get_cid())}" for f in self.transport.files],
        }
        return {"messageID": "id-" + "-".join(self.submitted["payload_ids"])}


@pytest.fixture
def fake_client():
    _FakeClient.instances = []
    with patch("pyAS4.AS4Client.Client", _FakeClient):
        yield _FakeClient


@pytest.fixture
def fake_document():
    with patch("pyAS4.AS4Client.Document") as document_class:
        document_class.return_value = Mock(name="document")
        yield document_class


def _payloads(*cids: str) -> list[Payload]:
    return [{"content": f"<{cid}/>", "content_type": "application/xml", "cid": cid} for cid in cids]


class TestReusableAS4Send:
    def test_wsdl_parsed_once_for_several_calls(self, fake_client, fake_document):
        sender = AS4Send("http://example.com/wsdl", header=_real_header())

        sender.send_message(_payloads("a"))
        sender.send_message(_payloads("b"))

        fake_document.assert_called_once()
        assert fake_document.call_args.args[0] == "http://example.com/wsdl"
        assert fake_document.call_args.kwargs["settings"] is sender.settings
        assert all(c.wsdl is fake_document.return_value for c in fake_client.instances)

    def test_preparsed_document_is_used_as_is(self, fake_client, fake_document):
        document = Mock(spec=Document)
        sender = AS4Send(document, header=_real_header())

        sender.send_message(_payloads("a"))

        fake_document.assert_not_called()
        assert fake_client.instances[0].wsdl is document

    def test_attachments_and_part_info_are_isolated(self, fake_client, fake_document):
        header = _real_header()
        xml_before = header.xml
        sender = AS4Send("http://example.com/wsdl", header=header)

        sender.send_message(_payloads("first-1", "first-2"))
        sender.send_message(_payloads("second"))

        first, second = (c.submitted for c in fake_client.instances)
        assert first["hrefs"] == ["cid:first-1", "cid:first-2"]
        assert first["transport_cids"] == ["cid:first-1", "cid:first-2"]
        assert second["hrefs"] == ["cid:second"]
        assert second["payload_ids"] == ["cid:second"]
        assert second["transport_cids"] == ["cid:second"]
        assert header.xml == xml_before
        assert _part_hrefs(header.element) == []

    def test_header_per_call_is_not_modified(self, fake_client, fake_document):
        sender = AS4Send("http://example.com/wsdl")
        header = _real_header()

        sender.send_message(_payloads("a"), header=header)
        sender.send_message(_payloads("b"), header=header)

        assert _part_hrefs(header.element) == []
        assert [c.submitted["hrefs"] for c in fake_client.instances] == [["cid:a"], ["cid:b"]]

    def test_header_required(self, fake_client, fake_document):
        sender = AS4Send("http://example.com/wsdl")

        with pytest.raises(RuntimeError, match="Header is required"):
            sender.send_message(_payloads("a"))
        fake_document.assert_not_called()

    def test_new_transport_per_call_with_shared_session(self, fake_client, fake_document):
        session = Session()
        sender = AS4Send(
            "http://example.com/wsdl",
            header=_real_header(),
            session=session,
            operation_timeout=7,
        )

        sender.send_message(_payloads("a"))
        sender.send_message(_payloads("b"))

        first, second = (c.transport for c in fake_client.instances)
        assert isinstance(first, MtomTransport) and isinstance(second, MtomTransport)
        assert first is not second
        assert first.session is session and second.session is session
        assert first.operation_timeout == 7

    def test_failed_wsdl_load_is_retried(self, fake_client, fake_document):
        fake_document.side_effect = [ConnectionError("domibus down"), Mock(name="document")]
        sender = AS4Send("http://example.com/wsdl", header=_real_header())

        with pytest.raises(ConnectionError):
            sender.send_message(_payloads("a"))
        assert sender.send_message(_payloads("b")) == {"messageID": "id-cid:b", "messageEntityID": ""}

        assert fake_document.call_count == 2
        assert len(fake_client.instances) == 1

    def test_parallel_calls_do_not_mix_attachments(self, fake_client, fake_document):
        header = _real_header()
        sender = AS4Send("http://example.com/wsdl", header=header)
        jobs = [[f"m{i}-p{j}" for j in range(i % 3 + 1)] for i in range(40)]

        with ThreadPoolExecutor(max_workers=8) as pool:
            results = list(pool.map(lambda cids: sender.send_message(_payloads(*cids)), jobs))

        fake_document.assert_called_once()
        expected_results = [
            {"messageID": "id-" + "-".join(f"cid:{c}" for c in cids), "messageEntityID": ""} for cids in jobs
        ]
        assert results == expected_results
        submitted = sorted((c.submitted for c in fake_client.instances), key=lambda s: s["payload_ids"])
        expected = sorted(([f"cid:{c}" for c in cids] for cids in jobs))
        assert [s["hrefs"] for s in submitted] == expected
        assert [s["transport_cids"] for s in submitted] == expected
        assert _part_hrefs(header.element) == []

    def test_legacy_call_with_external_transport(self, fake_client, fake_document):
        session = Session()
        cache = Mock()
        legacy_transport = MtomTransport(cache=cache, timeout=11, operation_timeout=22, session=session)
        legacy_transport.update_headers({"X-Custom": "1"})
        header = _real_header()
        sender = AS4Send("http://example.com/wsdl", legacy_transport, [], header)

        assert sender.send_message(_payloads("a")) == {"messageID": "id-cid:a", "messageEntityID": ""}
        sender.send_message(_payloads("b"))

        assert legacy_transport.files == []
        assert _part_hrefs(header.element) == []
        transport = fake_client.instances[1].transport
        assert transport is not legacy_transport
        assert transport.session is session
        assert transport.cache is cache
        assert transport.load_timeout == 11
        assert transport.operation_timeout == 22
        assert transport.headers["X-Custom"] == "1"
        assert fake_client.instances[1].submitted["transport_cids"] == ["cid:b"]

    def test_rejects_non_transport(self):
        with pytest.raises(TypeError):
            AS4Send("http://example.com/wsdl", transport=object())  # type: ignore[arg-type]

    def test_close_only_closes_own_session(self):
        external = Mock(spec=Session)
        external.adapters = {}
        external.headers = {}
        AS4Send("http://example.com/wsdl", session=external).close()
        external.close.assert_not_called()

        with patch("pyAS4.AS4Client.Session") as session_class:
            session_class.return_value.adapters = {}
            session_class.return_value.headers = {}
            with AS4Send("http://example.com/wsdl"):
                pass
            session_class.return_value.close.assert_called_once()

    def test_transport_session_is_not_closed(self):
        session = Mock(spec=Session, adapters={}, headers={})
        AS4Send("http://example.com/wsdl", transport=Transport(session=session)).close()
        session.close.assert_not_called()


class TestHeaderCopy:
    def test_copy_is_independent(self):
        header = _real_header()
        header.add_message_property("p1", "v1")

        clone = header.copy()
        clone.payload_append([{"href": "cid:x", "mimetype": "text/plain"}])
        clone.add_message_property("p2", "v2")

        assert _part_hrefs(clone.element) == ["cid:x"]
        assert _part_hrefs(header.element) == []
        assert b"p2" not in header.xml
        assert b"p1" in clone.xml
        assert clone.conversationid == header.conversationid


WSDL_URL = "http://example.com/wsdl"

# Minimal document/literal WSDL with the Domibus WS plugin shape of listPendingMessages
# (Domibus 5.0 webservicePlugin-body.xsd: repeated, optional messageID in the response).
_PENDING_WSDL = """<?xml version="1.0" encoding="UTF-8"?>
<wsdl:definitions xmlns:wsdl="http://schemas.xmlsoap.org/wsdl/"
    xmlns:soap="http://schemas.xmlsoap.org/wsdl/soap/"
    xmlns:xsd="http://www.w3.org/2001/XMLSchema"
    xmlns:tns="http://eu.domibus.wsplugin/"
    targetNamespace="http://eu.domibus.wsplugin/">
  <wsdl:types>
    <xsd:schema targetNamespace="http://eu.domibus.wsplugin/" elementFormDefault="unqualified">
      <xsd:element name="listPendingMessagesRequest">
        <xsd:complexType><xsd:sequence>
          <xsd:element name="finalRecipient" type="xsd:string" minOccurs="0"/>
        </xsd:sequence></xsd:complexType>
      </xsd:element>
      <xsd:element name="listPendingMessagesResponse">
        <xsd:complexType><xsd:sequence>
          <xsd:element maxOccurs="unbounded" minOccurs="0" name="messageID" nillable="true" type="xsd:string"/>
        </xsd:sequence></xsd:complexType>
      </xsd:element>
    </xsd:schema>
  </wsdl:types>
  <wsdl:message name="listPendingMessages">
    <wsdl:part name="listPendingMessagesRequest" element="tns:listPendingMessagesRequest"/>
  </wsdl:message>
  <wsdl:message name="listPendingMessagesResponse">
    <wsdl:part name="listPendingMessagesResponse" element="tns:listPendingMessagesResponse"/>
  </wsdl:message>
  <wsdl:portType name="WebServicePluginInterface">
    <wsdl:operation name="listPendingMessages">
      <wsdl:input message="tns:listPendingMessages"/>
      <wsdl:output message="tns:listPendingMessagesResponse"/>
    </wsdl:operation>
  </wsdl:portType>
  <wsdl:binding name="Binding" type="tns:WebServicePluginInterface">
    <soap:binding style="document" transport="http://schemas.xmlsoap.org/soap/http"/>
    <wsdl:operation name="listPendingMessages">
      <soap:operation soapAction=""/>
      <wsdl:input><soap:body use="literal"/></wsdl:input>
      <wsdl:output><soap:body use="literal"/></wsdl:output>
    </wsdl:operation>
  </wsdl:binding>
  <wsdl:service name="WebServicePlugin">
    <wsdl:port name="PORT" binding="tns:Binding">
      <soap:address location="http://domibus.invalid/services/wsplugin"/>
    </wsdl:port>
  </wsdl:service>
</wsdl:definitions>
"""


def _soap_response(body: str) -> Response:
    response = Response()
    response.status_code = 200
    response.headers["Content-Type"] = "text/xml; charset=utf-8"
    response._content = (
        '<soap:Envelope xmlns:soap="http://schemas.xmlsoap.org/soap/envelope/" '
        'xmlns:ns="http://eu.domibus.wsplugin/"><soap:Body>' + body + "</soap:Body></soap:Envelope>"
    ).encode()
    return response


def _retrieved(message_id: str = "msg-1", value: object = b"<x/>") -> SimpleNamespace:
    """A retrieveMessage response shaped like zeep's (header is mocked separately)."""
    return SimpleNamespace(
        header=SimpleNamespace(ebMSHeaderInfo=SimpleNamespace(UserMessage=message_id)),
        body=SimpleNamespace(payload=SimpleNamespace(payloadId="cid:p1", contentType="application/xml", value=value)),
    )


def _header_for(user_message: str) -> dict:
    return {"messageId": user_message, "PayloadInfo": [{"href": "cid:p1", "MimeType": "application/xml"}]}


@pytest.fixture
def zeep_client():
    """Patch WSDL loading and zeep Client; yields the mock client's ``service``."""
    with patch("pyAS4.AS4Client.Document") as document, patch("pyAS4.AS4Client.Client") as client_class:
        client = Mock()
        client_class.return_value = client
        client.service.document = document
        client.service.client_class = client_class
        yield client.service


@pytest.fixture
def parse_header():
    with patch("pyAS4.AS4Client.get_dict_header", side_effect=_header_for) as mocked:
        yield mocked


def _receiver(**kwargs) -> AS4Receive:
    kwargs.setdefault("c4_party_id", "party-4")
    return AS4Receive(WSDL_URL, **kwargs)


class TestAS4ReceiveConstruction:
    @patch("pyAS4.AS4Client.Document")
    def test_legacy_call_still_works_without_network(self, document):
        session = Session()
        history = HistoryPlugin()
        receiver = AS4Receive(
            WSDL_URL,
            transport=Transport(session=session),
            plugins=[history],
            c4_party_id="party-4",
        )
        document.assert_not_called()
        assert receiver.client is None
        assert receiver.session is session
        assert receiver.plugins == [history]
        assert receiver.c4_party_id == "party-4"
        # Legacy Transport() has no operation_timeout: the default bound is used instead.
        assert receiver.operation_timeout == 120
        with patch.object(session, "close") as close:
            receiver.close()
        close.assert_not_called()  # a session passed in is not closed by the receiver

    @patch("pyAS4.AS4Client.Document")
    def test_legacy_positional_call_with_header(self, document):
        header = Mock(spec=Header)
        header.c4_party_id = "party-4"
        transport = Transport(session=Session(), timeout=10, operation_timeout=30)
        receiver = AS4Receive(WSDL_URL, transport, [], header)
        assert receiver.header is header
        assert receiver.c4_party_id == "party-4"
        assert (receiver.timeout, receiver.operation_timeout) == (10, 30)
        document.assert_not_called()

    @patch("pyAS4.AS4Client.Document")
    def test_new_keyword_call(self, document):
        session = Session()
        cache = Mock()
        receiver = _receiver(session=session, cache=cache, timeout=15, operation_timeout=7)
        assert receiver.session is session
        assert receiver._loader is not None
        assert receiver._loader.session is session
        assert receiver._loader.cache is cache
        assert receiver._loader.load_timeout == 15
        assert receiver._loader.operation_timeout == 7
        document.assert_not_called()

    def test_explicit_c4_party_id_wins_over_header(self):
        header = Mock(spec=Header)
        header.c4_party_id = "from-header"
        assert _receiver(header=header, c4_party_id="explicit").c4_party_id == "explicit"

    def test_requires_recipient(self):
        with pytest.raises(ValueError, match="c4_party_id"):
            AS4Receive(WSDL_URL)

    def test_rejects_non_zeep_transport(self):
        with pytest.raises(TypeError):
            AS4Receive(WSDL_URL, transport=object(), c4_party_id="p")  # type: ignore[arg-type]

    def test_owned_session_closed(self):
        with _receiver() as receiver:
            assert receiver._owns_session
            close = patch.object(receiver.session, "close").start()
        close.assert_called_once()
        patch.stopall()

    def test_wsdl_loaded_once_and_failure_not_cached(self, zeep_client):
        zeep_client.listPendingMessages.return_value = []
        document = zeep_client.document
        document.side_effect = [ConnectionError("wsdl down"), Mock(spec=Document)]
        receiver = _receiver()

        with pytest.raises(ConnectionError):
            list(receiver.receive_message())
        assert receiver.client is None

        assert list(receiver.receive_message()) == []
        assert list(receiver.receive_message()) == []
        assert document.call_count == 2
        zeep_client.client_class.assert_called_once()

    def test_accepts_parsed_document(self, zeep_client):
        zeep_client.listPendingMessages.return_value = []
        parsed = Mock(spec=Document)
        receiver = AS4Receive(parsed, c4_party_id="p")
        list(receiver.receive_message())
        zeep_client.document.assert_not_called()
        assert zeep_client.client_class.call_args.kwargs["wsdl"] is parsed


class TestAS4ReceivePending:
    @pytest.mark.parametrize("response", [None, []])
    def test_empty_pending(self, zeep_client, response):
        zeep_client.listPendingMessages.return_value = response
        receiver = _receiver()
        assert receiver._get_pending() == []
        assert list(receiver.receive_message()) == []
        zeep_client.retrieveMessage.assert_not_called()
        zeep_client.listPendingMessages.assert_called_with(finalRecipient="party-4")

    def test_single_and_object_items(self, zeep_client):
        zeep_client.listPendingMessages.return_value = "msg-1"
        assert _receiver()._get_pending() == ["msg-1"]
        zeep_client.listPendingMessages.return_value = [SimpleNamespace(messageId="m2"), "m3", None, " "]
        assert _receiver()._get_pending() == ["m2", "m3"]

    def test_list_fault_is_raised(self, zeep_client):
        zeep_client.listPendingMessages.side_effect = Fault("boom")
        with pytest.raises(Fault):
            list(_receiver().receive_message())

    def test_list_timeout_is_raised(self, zeep_client):
        zeep_client.listPendingMessages.side_effect = ReadTimeout("slow")
        with pytest.raises(ReadTimeout):
            list(_receiver().receive_message())

    @pytest.mark.parametrize(
        ("body", "expected"),
        [
            ("<ns:listPendingMessagesResponse/>", []),
            ("<ns:listPendingMessagesResponse><messageID>a</messageID></ns:listPendingMessagesResponse>", ["a"]),
            (
                "<ns:listPendingMessagesResponse><messageID>a</messageID><messageID>b</messageID>"
                "</ns:listPendingMessagesResponse>",
                ["a", "b"],
            ),
        ],
    )
    def test_real_zeep_response_and_operation_timeout(self, tmp_path, body, expected):
        wsdl = tmp_path / "plugin.wsdl"
        wsdl.write_text(_PENDING_WSDL)
        session = Session()
        receiver = AS4Receive(str(wsdl), session=session, c4_party_id="party-4", operation_timeout=7)
        with patch.object(session, "post", return_value=_soap_response(body)) as post:
            assert receiver._get_pending() == expected
        assert post.call_args.kwargs["timeout"] == 7
        assert b"<finalRecipient>party-4</finalRecipient>" in post.call_args.kwargs["data"]

    def test_real_zeep_timeout_propagates(self, tmp_path):
        wsdl = tmp_path / "plugin.wsdl"
        wsdl.write_text(_PENDING_WSDL)
        session = Session()
        receiver = AS4Receive(str(wsdl), session=session, c4_party_id="party-4", operation_timeout=1)
        with patch.object(session, "post", side_effect=ReadTimeout("read timed out")):
            with pytest.raises(ReadTimeout):
                list(receiver.receive_message())


class TestAS4ReceiveMessages:
    def test_receive_message(self, zeep_client, parse_header):
        zeep_client.listPendingMessages.return_value = ["msg-1"]
        zeep_client.retrieveMessage.return_value = _retrieved("msg-1")
        messages = list(_receiver().receive_message())
        assert messages == [
            {
                "messageId": "msg-1",
                "header": _header_for("msg-1"),
                "payload": [{"href": "cid:p1", "MimeType": "application/xml", "content": "<x/>"}],
                "error": None,
            }
        ]
        zeep_client.retrieveMessage.assert_called_once_with(messageID="msg-1")

    def test_binary_payload_is_kept_as_bytes(self, zeep_client, parse_header):
        data = b"%PDF-1.7\n\xff\xfe\x00\x81binary"
        zeep_client.listPendingMessages.return_value = ["msg-1"]
        zeep_client.retrieveMessage.return_value = _retrieved("msg-1", value=data)
        (message,) = _receiver().receive_message()
        assert message["error"] is None
        assert message["payload"][0]["content"] == data

    def test_charset_from_part_info_is_used(self):
        header = {"PayloadInfo": [{"href": "cid:p1", "CharacterSet": "windows-1251"}]}
        body = SimpleNamespace(payload=SimpleNamespace(payloadId="cid:p1", value="Привіт".encode("cp1251")))
        assert get_payload(header, body)[0]["content"] == "Привіт"
        header["PayloadInfo"][0]["CharacterSet"] = "no-such-charset"
        assert get_payload(header, body)[0]["content"] == "Привіт".encode("cp1251")

    def test_header_parse_error_after_retrieve_is_yielded_and_batch_continues(self, zeep_client):
        zeep_client.listPendingMessages.return_value = ["bad", "good"]
        bad, good = _retrieved("bad"), _retrieved("good")
        zeep_client.retrieveMessage.side_effect = [bad, good]

        def header(user_message):
            if user_message == "bad":
                raise AttributeError("no PartyInfo")
            return _header_for(user_message)

        with patch("pyAS4.AS4Client.get_dict_header", side_effect=header):
            first, second = _receiver().receive_message()

        assert first["messageId"] == "bad"
        assert first["error"] is not None and "no PartyInfo" in first["error"]
        assert first["raw"] is bad
        assert first["header"] == {}
        assert first["payload"] == [{"href": "cid:p1", "contentType": "application/xml", "content": b"<x/>"}]
        assert second["messageId"] == "good"
        assert second["error"] is None
        assert "raw" not in second

    def test_payload_parse_error_keeps_header_and_raw_payloads(self, zeep_client, parse_header):
        zeep_client.listPendingMessages.return_value = ["msg-1"]
        retrieved = _retrieved("msg-1")
        zeep_client.retrieveMessage.return_value = retrieved
        with patch("pyAS4.AS4Client.get_payload", side_effect=UnicodeDecodeError("utf-8", b"\xff", 0, 1, "bad")):
            (message,) = _receiver().receive_message()
        assert message["error"] is not None and message["error"].startswith("Cannot parse payload")
        assert message["header"] == _header_for("msg-1")
        assert message["payload"][0]["content"] == b"<x/>"
        assert message["raw"] is retrieved

    def test_fault_on_retrieve_skips_message_and_continues(self, zeep_client, parse_header):
        zeep_client.listPendingMessages.return_value = ["broken", "ok"]
        zeep_client.retrieveMessage.side_effect = [Fault("no such message"), _retrieved("ok")]
        receiver = _receiver()
        messages = list(receiver.receive_message())
        assert [m["messageId"] for m in messages] == ["ok"]
        assert receiver.retrieve_failures == {"broken": 1}

    def test_repeated_retrieve_failure_logs_traceback_once(self, zeep_client, parse_header, caplog):
        zeep_client.listPendingMessages.return_value = ["broken"]
        zeep_client.retrieveMessage.side_effect = Fault("no such message")
        receiver = _receiver()
        with caplog.at_level(logging.ERROR, logger="pyAS4.AS4Client"):
            for _ in range(3):
                assert list(receiver.receive_message()) == []
        records = [r for r in caplog.records if "retrieveMessage broken" in r.getMessage()]
        assert len(records) == 3
        assert records[0].exc_info is not None
        assert all(r.exc_info is None for r in records[1:])
        assert "3 times in a row" in records[2].getMessage()
        assert receiver.retrieve_failures == {"broken": 3}

        # Recovered: the counter is cleared.
        zeep_client.retrieveMessage.side_effect = None
        zeep_client.retrieveMessage.return_value = _retrieved("broken")
        assert len(list(receiver.receive_message())) == 1
        assert receiver.retrieve_failures == {}

    def test_failure_counter_forgotten_when_no_longer_pending(self, zeep_client):
        zeep_client.listPendingMessages.return_value = ["broken"]
        zeep_client.retrieveMessage.side_effect = Fault("x")
        receiver = _receiver()
        list(receiver.receive_message())
        zeep_client.listPendingMessages.return_value = []
        list(receiver.receive_message())
        assert receiver.retrieve_failures == {}

    @pytest.mark.parametrize("error", [ReadTimeout("read timed out"), RequestsConnectionError("refused")])
    def test_transport_error_on_retrieve_stops_batch(self, zeep_client, parse_header, error):
        zeep_client.listPendingMessages.return_value = ["slow", "next"]
        zeep_client.retrieveMessage.side_effect = [error, _retrieved("next")]
        receiver = _receiver()
        assert list(receiver.receive_message()) == []
        zeep_client.retrieveMessage.assert_called_once_with(messageID="slow")
        assert receiver.retrieve_failures == {"slow": 1}

    def test_retrieve_message_by_id(self, zeep_client, parse_header):
        zeep_client.retrieveMessage.return_value = _retrieved("msg-9")
        message = _receiver().retrieve_message("msg-9")
        assert message["messageId"] == "msg-9"
        assert message["error"] is None

    def test_generator_is_advanced_lazily(self, zeep_client, parse_header):
        """Each next() retrieves exactly one message (the receiver relies on this)."""
        zeep_client.listPendingMessages.return_value = ["a", "b"]
        zeep_client.retrieveMessage.side_effect = [_retrieved("a"), _retrieved("b")]
        messages = _receiver().receive_message()
        assert next(messages)["messageId"] == "a"
        assert zeep_client.retrieveMessage.call_count == 1
        assert next(messages)["messageId"] == "b"
        assert next(messages, None) is None


class TestNormalizeSubmitResponse:
    def test_string(self):
        from pyAS4.AS4Client import normalize_submit_response

        assert normalize_submit_response("m1") == {"messageID": "m1", "messageEntityID": ""}

    def test_zeep_object_with_entity_id(self):
        from pyAS4.AS4Client import normalize_submit_response

        zeep_obj = SimpleNamespace(messageID=["m1"], messageEntityID="e1")
        assert normalize_submit_response(zeep_obj) == {"messageID": "m1", "messageEntityID": "e1"}

    def test_zeep_object_none_values(self):
        from pyAS4.AS4Client import normalize_submit_response

        assert normalize_submit_response(SimpleNamespace(messageID=None)) == {"messageID": "", "messageEntityID": ""}

    def test_rest_metadata(self):
        from pyAS4.AS4Client import normalize_submit_response

        rest_json = {"id": 42, "metadata": {"message_info": {"message_id": "m2@x"}}}
        assert normalize_submit_response(rest_json) == {"messageID": "m2@x", "messageEntityID": "42"}

    def test_plain_dict(self):
        from pyAS4.AS4Client import normalize_submit_response

        assert normalize_submit_response({"messageID": "m3"}) == {"messageID": "m3", "messageEntityID": ""}

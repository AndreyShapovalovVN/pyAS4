# pyrefly: ignore [missing-import]

import base64
import threading
from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
from io import BytesIO
from types import SimpleNamespace
from unittest.mock import Mock, patch

import pytest
from pymtom_xop import MtomAttachment, MtomTransport
from requests import Session
from zeep import Client, Transport
from zeep.exceptions import Fault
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
        assert client.send_message([{"content": b"test", "content_type": "text/plain"}]) == "success"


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
        assert sender.send_message(_payloads("b")) == {"messageID": "id-cid:b"}

        assert fake_document.call_count == 2
        assert len(fake_client.instances) == 1

    def test_parallel_calls_do_not_mix_attachments(self, fake_client, fake_document):
        header = _real_header()
        sender = AS4Send("http://example.com/wsdl", header=header)
        jobs = [[f"m{i}-p{j}" for j in range(i % 3 + 1)] for i in range(40)]

        with ThreadPoolExecutor(max_workers=8) as pool:
            results = list(pool.map(lambda cids: sender.send_message(_payloads(*cids)), jobs))

        fake_document.assert_called_once()
        assert results == [{"messageID": "id-" + "-".join(f"cid:{c}" for c in cids)} for cids in jobs]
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

        assert sender.send_message(_payloads("a")) == {"messageID": "id-cid:a"}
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


class TestAS4Receive:
    @patch("pyAS4.AS4Client.Client")
    def test_as4receive_can_use_recipient_id_without_header(self, mock_client_class):
        client = AS4Receive(
            "http://example.com/wsdl",
            Mock(spec=MtomTransport),
            [],
            c4_party_id="party-4",
        )

        assert client.header is None
        assert client.c4_party_id == "party-4"
        mock_client_class.assert_called_once()

    @patch("pyAS4.AS4Client.Client")
    def test_as4receive_get_pending(self, mock_client_class):
        transport = Mock(spec=MtomTransport)
        header = Mock(spec=Header)
        header.c4_party_id = "party-4"
        mock_zeep_client = Mock(spec=Client)
        mock_zeep_client.service.listPendingMessages.return_value = [Mock(messageId="msg-1")]
        mock_client_class.return_value = mock_zeep_client
        client = AS4Receive("http://example.com/wsdl", transport, [], header)
        assert len(client._get_pending()) == 1

    @patch("pyAS4.AS4Client.get_dict_header")
    @patch("pyAS4.AS4Client.get_payload")
    @patch("pyAS4.AS4Client.Client")
    def test_as4receive_receive_message(self, mock_client_class, mock_get_payload, mock_get_dict_header):
        transport = Mock(spec=MtomTransport)
        header = Mock(spec=Header)
        header.c4_party_id = "party-4"
        mock_zeep_client = Mock(spec=Client)
        mock_pending_item = Mock()
        mock_pending_item.messageId = "msg-1"
        mock_zeep_client.service.listPendingMessages.return_value = [mock_pending_item]
        mock_retrieved = Mock()
        mock_retrieved.header.ebMSHeaderInfo.UserMessage = Mock()
        mock_retrieved.body = Mock()
        mock_zeep_client.service.retrieveMessage.return_value = mock_retrieved
        mock_client_class.return_value = mock_zeep_client
        mock_get_dict_header.return_value = {"key": "value"}
        mock_get_payload.return_value = [{"payload": "data"}]
        client = AS4Receive("http://example.com/wsdl", transport, [], header)
        messages = list(client.receive_message())
        assert messages[0]["messageId"] == "msg-1"

    # @patch("pyAS4.AS4Client.Client")
    # def test_as4receive_receive_message_skips_items_without_message_id(self, mock_client_class):
    #     transport = Mock(spec=MtomTransport)
    #     header = Mock(spec=Header)
    #     header.c4_party_id = "party-4"
    #     mock_zeep_client = Mock(spec=Client)
    #     mock_zeep_client.service.listPendingMessages.return_value = [object()]
    #     mock_client_class.return_value = mock_zeep_client
    #     client = AS4Receive("http://example.com/wsdl", transport, [], header)
    #     assert list(client.receive_message()) == []

    @patch("pyAS4.AS4Client.Client")
    def test_as4receive_get_pending_soap_fault(self, mock_client_class):
        transport = Mock(spec=MtomTransport)
        header = Mock(spec=Header)
        header.c4_party_id = "party-4"
        mock_zeep_client = Mock(spec=Client)
        mock_zeep_client.service.listPendingMessages.side_effect = Fault("Test fault")
        mock_client_class.return_value = mock_zeep_client
        client = AS4Receive("http://example.com/wsdl", transport, [], header)
        with pytest.raises(Fault):
            client._get_pending()

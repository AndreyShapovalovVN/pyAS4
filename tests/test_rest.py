import base64
import json
import warnings
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from requests import Response, Session
from requests.exceptions import ConnectionError as RequestsConnectionError
from requests.exceptions import HTTPError, ReadTimeout
from zeep.wsdl import Document

from pyAS4.AS4Client import AS4Receive, AS4Send
from pyAS4.header import Header, _proporty
from pyAS4.rest import MessageNotSubmittedError, build_submit_request

BASE_URL = "https://domibus.example.eu/domibus/api/rest-plugin/v1"


def _header() -> Header:
    return Header(
        c1_party_id="C1",
        c1_party_id_type="urn:oasis:names:tc:ebcore:partyid-type:unregistered",
        c2_party_id="BLUE",
        c2_party_id_type="urn:oasis:names:tc:ebcore:partyid-type:unregistered",
        c3_party_id="RED",
        c3_party_id_type="urn:oasis:names:tc:ebcore:partyid-type:unregistered",
        c4_party_id="C4",
        c4_party_id_type="urn:oasis:names:tc:ebcore:partyid-type:unregistered",
        conversationid="conv-1",
        action="TC1Leg1",
    )


def _response(status: int = 200, body=None, url: str = BASE_URL, links: str | None = None) -> Response:
    response = Response()
    response.status_code = status
    response.url = url
    response.headers["Content-Type"] = "application/json"
    if links:
        response.headers["Link"] = links
    response._content = b"" if body is None else json.dumps(body).encode()
    return response


def _details(resource_id: int, attachments: list[dict]) -> dict:
    return {
        "id": resource_id,
        "metadata": {
            "message_info": {"message_id": f"msg-{resource_id}@example.eu", "ebms3_timestamp": "2026-12-18T10:00:00Z"},
            "party_info": {
                "from": {"party_id": {"value": "BLUE", "type": "t-from"}, "role": "initiator"},
                "to": {"party_id": {"value": "RED", "type": "t-to"}, "role": "responder"},
            },
            "collaboration_info": {
                "service": {"value": "svc", "type": "svc-type"},
                "action": "TC1Leg1",
                "conversation_id": "conv-1",
            },
            "message_properties": {
                "property": [
                    {"name": "originalSender", "value": "C1", "type": "t1"},
                    {"name": "finalRecipient", "value": "C4", "type": "t4"},
                ]
            },
            "payload_info": {"attachments": attachments},
        },
    }


@pytest.fixture
def session() -> Session:
    """A real Session (zeep needs its ``headers``) whose HTTP methods are mocks."""
    shared = Session()
    shared.get = Mock()  # type: ignore[method-assign]
    shared.post = Mock()  # type: ignore[method-assign]
    return shared


def _sender(session: Mock) -> AS4Send:
    return AS4Send(BASE_URL, session=session, plugin="REST", username="user", password="secret")


def _receiver(session: Mock) -> AS4Receive:
    return AS4Receive(BASE_URL, session=session, plugin="REST", username="user", password="secret", c4_party_id="C4")


class TestBuildSubmitRequest:
    def test_maps_header_and_embeds_base64_attachments(self):
        metadata = build_submit_request(_header(), [("cid:a@x", "application/xml", b"<a/>")])

        assert metadata["party_info"]["from"]["party_id"]["value"] == "BLUE"
        assert metadata["party_info"]["to"]["party_id"]["value"] == "RED"
        assert metadata["collaboration_info"]["action"] == "TC1Leg1"
        assert metadata["collaboration_info"]["conversation_id"] == "conv-1"
        props = {p["name"]: p["value"] for p in metadata["message_properties"]["property"]}
        assert props == {"originalSender": "C1", "finalRecipient": "C4"}
        attachment = metadata["payload_info"]["attachments"][0]
        assert attachment["content_id"] == "cid:a@x"
        assert base64.b64decode(attachment["content"]) == b"<a/>"

    def test_text_content_is_utf8_encoded(self):
        metadata = build_submit_request(_header(), [("cid:t", "text/plain", "привіт")])
        content = metadata["payload_info"]["attachments"][0]["content"]
        assert base64.b64decode(content).decode("utf-8") == "привіт"

    def test_additional_message_properties_are_sent(self):
        header = _header()
        header.add_message_property("requestId", "r-1")
        header.add_message_property("trackingId", "t-1", property_type="urn:t")

        metadata = build_submit_request(header.copy(), [("cid:a", "text/plain", b"x")])

        properties = metadata["message_properties"]["property"]
        assert [p["name"] for p in properties[:2]] == ["originalSender", "finalRecipient"]
        assert properties[2:] == [
            {"name": "requestId", "value": "r-1"},
            {"name": "trackingId", "value": "t-1", "type": "urn:t"},
        ]

    def test_requires_at_least_one_payload(self):
        with pytest.raises(ValueError):
            build_submit_request(_header(), [])


class TestPluginSelection:
    def test_unknown_plugin_rejected(self, session):
        with pytest.raises(ValueError):
            AS4Send(BASE_URL, session=session, plugin="SOAP")  # type: ignore[arg-type]

    def test_rest_does_not_warn(self, session):
        with warnings.catch_warnings(record=True) as caught:
            warnings.simplefilter("always")
            _sender(session)
        assert not [w for w in caught if issubclass(w.category, DeprecationWarning)]

    def test_ws_is_deprecated_and_is_the_default(self):
        with pytest.warns(DeprecationWarning, match="6.0"):
            sender = AS4Send("https://domibus.example.eu/wsplugin?wsdl", session=Session())
        assert sender.plugin == "WS"

    def test_rest_needs_credentials(self, session):
        with pytest.raises(ValueError):
            AS4Send(BASE_URL, session=session, plugin="REST")

    def test_rest_needs_base_url_not_document(self, session):
        with pytest.raises(TypeError):
            AS4Send(Mock(spec=Document), session=session, plugin="REST", username="u", password="p")

    def test_rest_rejects_legacy_transport(self, session):
        from zeep import Transport

        with pytest.raises(ValueError):
            AS4Receive(
                BASE_URL,
                transport=Transport(session=session),
                plugin="REST",
                username="u",
                password="p",
                c4_party_id="C4",
            )


class TestRestSend:
    def test_posts_metadata_with_basic_auth(self, session):
        session.post.return_value = _response(201, _details(7, []))
        sender = _sender(session)

        result = sender.send_message(
            [{"content": b"<a/>", "content_type": "application/xml", "cid": "a@x"}],
            header=_header(),
        )

        assert result["messageEntityID"] == "7"
        assert result["messageID"] == _details(7, [])["metadata"]["message_info"]["message_id"]
        url = session.post.call_args.args[0]
        kwargs = session.post.call_args.kwargs
        assert url == f"{BASE_URL}/messages"
        assert kwargs["json"]["auto_send_if_complete"] is True
        assert kwargs["json"]["metadata"]["payload_info"]["attachments"][0]["content_id"] == "cid:a@x"
        assert kwargs["auth"].username == "user"

    def test_without_header_raises(self, session):
        with pytest.raises(RuntimeError):
            _sender(session).send_message([{"content": b"x", "content_type": "text/plain"}])

    @pytest.mark.parametrize("body, expected", [(_details(7, []), 7), (None, None)])
    def test_created_but_not_submitted_raises(self, session, body, expected):
        session.post.return_value = _response(202, body)
        with pytest.raises(MessageNotSubmittedError) as caught:
            _sender(session).send_message([{"content": b"x", "content_type": "text/plain"}], header=_header())
        assert caught.value.details.get("id") == expected

    def test_null_metadata_after_submit_does_not_raise(self, session):
        session.post.return_value = _response(201, {"id": 7, "metadata": None})
        result = _sender(session).send_message([{"content": b"x", "content_type": "text/plain"}], header=_header())
        assert result == {"messageID": "", "messageEntityID": "7"}

    def test_http_error_propagates(self, session):
        session.post.return_value = _response(422, {"title": "PMode mismatch"})
        with pytest.raises(HTTPError):
            _sender(session).send_message(
                [{"content": b"x", "content_type": "text/plain"}],
                header=_header(),
            )


class TestRestReceive:
    def test_lists_pending_and_maps_embedded_content(self, session):
        content = base64.b64encode(b"<invoice/>").decode()
        session.get.return_value = _response(200, [{"id": 11}])
        session.post.return_value = _response(
            201,
            _details(11, [{"id": 1, "content_id": "cid:inv", "content_type": "application/xml", "content": content}]),
        )

        messages = list(_receiver(session).receive_message())

        assert len(messages) == 1
        message = messages[0]
        assert message["error"] is None
        assert message["messageId"] == "11"
        assert message["header"]["messageId"] == "msg-11@example.eu"
        assert message["header"]["Party"]["From"]["name"] == "BLUE"
        assert message["header"]["CollaborationInfo"]["action"] == "TC1Leg1"
        assert message["payload"][0]["href"] == "cid:inv"
        assert message["payload"][0]["content"] == "<invoice/>"

        params = session.get.call_args.kwargs["params"]
        assert params["msh_role"] == "RECEIVING"
        assert params["final_recipient"] == "C4"
        assert "RECEIVED" in params["status"]
        assert session.post.call_args.args[0] == f"{BASE_URL}/messages/11/download-request"

    def test_follows_next_link(self, session):
        next_url = f"{BASE_URL}/messages?cursor=11"
        session.get.side_effect = [
            _response(200, [{"id": 11}], links=f'<{next_url}>; rel="next"'),
            _response(200, [{"id": 12}]),
        ]
        session.post.return_value = _response(201, _details(0, []))

        ids = [m["messageId"] for m in _receiver(session).receive_message()]

        assert ids == ["11", "12"]
        assert session.get.call_args_list[1].args[0] == next_url

    def test_fetches_attachment_not_embedded(self, session):
        big = _response(200, None)
        big._content = b"\x00\xffBIN"
        session.get.side_effect = [_response(200, [{"id": 5}]), big]
        session.post.return_value = _response(
            201,
            _details(5, [{"id": 9, "content_id": "cid:big", "content_type": "application/pdf"}]),
        )

        message = next(_receiver(session).receive_message())

        assert message["error"] is None
        assert message["payload"][0]["content"] == b"\x00\xffBIN"
        assert session.get.call_args.args[0] == f"{BASE_URL}/messages/5/attachments/9/content"

    def test_http_error_skips_message_and_continues(self, session):
        session.get.return_value = _response(200, [{"id": 1}, {"id": 2}])
        failing = _response(500, {"title": "boom"}, url=f"{BASE_URL}/messages/1/download-request")
        ok = _response(201, _details(2, []))
        session.post.side_effect = [failing, ok]

        messages = list(_receiver(session).receive_message())

        assert [m["messageId"] for m in messages] == ["2"]
        assert session.post.call_count == 2

    def test_connection_error_stops_batch(self, session):
        session.get.return_value = _response(200, [{"id": 1}, {"id": 2}])
        session.post.side_effect = RequestsConnectionError("no route")

        messages = list(_receiver(session).receive_message())

        assert messages == []
        assert session.post.call_count == 1

    def test_unparseable_answer_is_yielded_with_error(self, session):
        session.get.return_value = _response(200, [{"id": 3}])
        session.post.return_value = _response(
            201, {"metadata": {"payload_info": {"attachments": [{"id": 1, "content": "abc"}]}}}
        )

        message = next(_receiver(session).receive_message())

        assert message["error"] is not None
        assert message["raw"]["metadata"]["payload_info"]["attachments"][0]["id"] == 1

    def test_message_properties_have_the_same_shape_as_ws(self, session):
        details = _details(1, [])
        source = details["metadata"]["message_properties"]["property"]
        source.append({"name": "trackingId", "value": "t-1", "type": None})
        ws = _proporty(
            SimpleNamespace(
                MessageProperties=SimpleNamespace(
                    Property=[SimpleNamespace(name=p["name"], _value_1=p["value"], type=p["type"]) for p in source]
                )
            )
        )
        session.get.return_value = _response(200, [{"id": 1}])
        session.post.return_value = _response(201, details)

        message = next(_receiver(session).receive_message())

        assert message["header"]["MessageProperties"] == ws

    @pytest.mark.parametrize(
        "link",
        ["http://domibus.example.eu/domibus/api/rest-plugin/v1/messages?cursor=11", "https://evil.example/p?cursor=11"],
    )
    def test_next_link_stays_on_base_origin(self, session, link):
        session.get.side_effect = [_response(200, [], links=f'<{link}>; rel="next"'), _response(200, [])]

        assert list(_receiver(session).receive_message()) == []

        url = session.get.call_args.args[0]
        assert url.startswith("https://domibus.example.eu/")
        assert url.endswith("?cursor=11")

    def test_repeated_next_link_does_not_loop(self, session):
        session.get.return_value = _response(200, [], links=f'<{BASE_URL}/messages?cursor=1>; rel="next"')

        assert list(_receiver(session).receive_message()) == []
        assert session.get.call_count == 2

    def test_attachment_timeout_keeps_other_parts_and_stops_batch(self, session):
        embedded = base64.b64encode(b"ok").decode()
        attachments = [
            {"id": 1, "content_id": "cid:big1"},
            {"id": 2, "content_id": "cid:big2"},
            {"id": 3, "content_id": "cid:ok", "content": embedded},
        ]
        session.get.side_effect = [_response(200, [{"id": 5}, {"id": 6}]), ReadTimeout("slow")]
        session.post.return_value = _response(201, _details(5, attachments))

        messages = list(_receiver(session).receive_message())

        assert [m["messageId"] for m in messages] == ["5"]
        error = messages[0]["error"] or ""
        assert "cid:big1" in error and "cid:big2" in error
        assert [p["href"] for p in messages[0]["payload"]] == ["cid:ok"]
        assert messages[0]["raw"]["id"] == 5
        assert session.post.call_count == 1
        assert session.get.call_count == 2

    def test_attachment_http_error_keeps_other_parts_and_continues(self, session):
        big = _response(200)
        big._content = b"big"
        session.get.side_effect = [_response(200, [{"id": 5}, {"id": 6}]), _response(500), big]
        attachments = [{"id": 1, "content_id": "cid:bad"}, {"id": 2, "content_id": "cid:good"}]
        session.post.side_effect = [_response(201, _details(5, attachments)), _response(201, _details(6, []))]

        messages = list(_receiver(session).receive_message())

        assert [m["messageId"] for m in messages] == ["5", "6"]
        assert "cid:bad" in (messages[0]["error"] or "")
        assert [p["content"] for p in messages[0]["payload"]] == ["big"]
        assert messages[1]["error"] is None

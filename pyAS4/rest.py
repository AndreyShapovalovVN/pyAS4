"""
HTTP/JSON client for the Domibus REST Plugin (REST API ``/domibus/api/rest-plugin/v1``).

Used by :class:`pyAS4.AS4Client.AS4Send` and :class:`pyAS4.AS4Client.AS4Receive` with
``plugin="REST"``. This module only talks HTTP and JSON; the conversion to and from
the pyAS4 types (``Header``, ``MessageData``) is done in ``AS4Client``.

Endpoints used (Domibus REST Plugin 1.x, OpenAPI ``openapi-1.0.json``):

- ``POST /messages``                                  create (and auto-submit) a message
- ``GET /messages?msh_role=RECEIVING&...``            list received messages
- ``POST /messages/{id}/download-request``            consume a received message (marks it DOWNLOADED)
- ``GET /messages/{id}/attachments/{aid}/content``    download one attachment
"""

import base64
import logging
from collections.abc import Sequence
from typing import Any
from urllib.parse import urljoin, urlsplit, urlunsplit

from requests import Response, Session
from requests.auth import HTTPBasicAuth

from pyAS4.header import Header

_logger = logging.getLogger(__name__)

DEFAULT_MPC = "http://docs.oasis-open.org/ebxml-msg/ebms/v3.0/ns/core/200704/defaultMPC"

# Statuses of a message that was received by this MSH and not yet downloaded.
RECEIVED_STATUSES = ("RECEIVED", "RECEIVED_WITH_WARNINGS")

_JSON_HEADERS = {"Accept": "application/json", "Content-Type": "application/json"}


class MessageNotSubmittedError(RuntimeError):
    """Domibus stored the message but did not submit it (HTTP 202 on ``POST /messages``).

    The message already exists in Domibus, so sending it again creates a second one.
    ``details`` is the answer of Domibus (``{}`` if it had no JSON object), with the ``id``
    of the stored message.
    """

    def __init__(self, details: dict[str, Any]):
        self.details = details
        super().__init__(f"Domibus created message id={details.get('id')} but did not submit it (HTTP 202)")


class RestPluginClient:
    """
    Thin wrapper around a shared :class:`requests.Session` for the Domibus REST Plugin.

    Basic authentication is sent with every request (the shared session is not modified).
    ``timeout`` is passed to every request; ``None`` means no timeout.
    """

    def __init__(
        self,
        base_url: str,
        session: Session,
        username: str,
        password: str,
        timeout: float | None = None,
    ):
        self.base_url = base_url.rstrip("/")
        self.session = session
        self.timeout = timeout
        self._auth = HTTPBasicAuth(username, password)

    def _url(self, path: str) -> str:
        return f"{self.base_url}{path}"

    def _on_base_origin(self, url: str | None) -> str | None:
        """Move ``url`` to the scheme and host of ``base_url``.

        Domibus behind a reverse proxy may build links with its internal host or ``http``.
        """
        if url is None:
            return None
        base, link = urlsplit(self.base_url), urlsplit(url)
        if (link.scheme, link.netloc) != (base.scheme, base.netloc):
            _logger.debug("Next link points to %s://%s, using the base URL origin", link.scheme, link.netloc)
        return urlunsplit((base.scheme, base.netloc, link.path, link.query, ""))

    def submit(self, metadata: dict[str, Any], auto_send: bool = True) -> dict[str, Any]:
        """Create a message with its embedded attachments and submit it (``POST /messages``).

        :return: The ``MessageDetails`` JSON returned by Domibus.
        :raises requests.HTTPError: On a 4xx/5xx answer (e.g. 422 if the Processing Mode does not match).
        :raises MessageNotSubmittedError: On HTTP 202 with ``auto_send``: created but not submitted.
        """
        response = self.session.post(
            self._url("/messages"),
            json={"metadata": metadata, "auto_send_if_complete": auto_send},
            headers=_JSON_HEADERS,
            auth=self._auth,
            timeout=self.timeout,
        )
        response.raise_for_status()
        if response.status_code == 202 and auto_send:
            try:
                details = response.json()
            except ValueError:
                details = None
            raise MessageNotSubmittedError(details if isinstance(details, dict) else {})
        result: dict[str, Any] = response.json()
        return result

    def list_received_ids(self, final_recipient: str) -> list[str]:
        """Return the resource IDs of received, not yet downloaded messages for ``final_recipient``.

        Follows the ``next`` links of the paginated answer, always on the origin of
        ``base_url``: the credentials are never sent to another host or scheme.
        """
        ids: list[str] = []
        visited: set[str] = set()
        url: str | None = self._url("/messages")
        params: dict[str, str] | None = {
            "msh_role": "RECEIVING",
            "status": ",".join(RECEIVED_STATUSES),
            "final_recipient": final_recipient,
        }
        headers = {**_JSON_HEADERS, "Prefer": "return=minimal"}
        while url is not None:
            if url in visited:
                _logger.warning("Pagination of GET /messages repeats a page; stopping")
                break
            visited.add(url)
            response = self.session.get(url, params=params, headers=headers, auth=self._auth, timeout=self.timeout)
            response.raise_for_status()
            for item in response.json() or []:
                ids.append(str(item["id"]))
            url = self._on_base_origin(_next_link(response))
            params = None
        _logger.debug("Received %d REST messages for %s", len(ids), final_recipient)
        return ids

    def download(self, resource_id: str) -> dict[str, Any]:
        """Consume a received message (``POST /messages/{id}/download-request``).

        Domibus marks the message as DOWNLOADED even if the response is lost, so the
        caller must handle the answer (or the error) instead of retrying blindly.

        :return: The ``MessageDetails`` JSON, including attachment content (base64) when embedded.
        """
        response = self.session.post(
            self._url(f"/messages/{resource_id}/download-request"),
            headers={**_JSON_HEADERS, "Prefer": "return=representation"},
            auth=self._auth,
            timeout=self.timeout,
        )
        response.raise_for_status()
        result: dict[str, Any] = response.json()
        return result

    def get_attachment(self, resource_id: str, attachment_id: int | str) -> bytes:
        """Download the raw content of one attachment (``GET .../attachments/{aid}/content``)."""
        response = self.session.get(
            self._url(f"/messages/{resource_id}/attachments/{attachment_id}/content"),
            auth=self._auth,
            timeout=self.timeout,
        )
        response.raise_for_status()
        return response.content


def _next_link(response: Response) -> str | None:
    """URL of the ``rel="next"`` link (RFC 5988 ``Link`` header), absolute, or ``None``."""
    link = response.links.get("next")
    if not link or not link.get("url"):
        return None
    return urljoin(response.url, link["url"])


def _encode_attachment(content: bytes | str) -> bytes:
    return content.encode("utf-8") if isinstance(content, str) else bytes(content)


def build_submit_request(header: Header, attachments: Sequence[tuple[str, str, bytes | str]]) -> dict[str, Any]:
    """Build the ``metadata`` object of ``POST /messages`` from a pyAS4 :class:`Header`.

    Mapping (same meaning as in the SOAP ``UserMessage``): party ``c2`` is the sender
    (``From``), ``c3`` the receiver (``To``), ``c1`` the ``originalSender`` and ``c4``
    the ``finalRecipient`` property. Properties added with
    :meth:`Header.add_message_property` follow these two.

    :param attachments: ``(content_id, content_type, content)`` tuples. ``content_id`` must
        already be in the ``cid:...`` form; ``content`` is sent base64-encoded.
    :raises ValueError: If there are no attachments (Domibus requires at least one).
    """
    if not attachments:
        raise ValueError("The REST plugin needs at least one payload")

    return {
        "mpc": DEFAULT_MPC,
        "party_info": {
            "from": {
                "party_id": {"value": header.c2_party_id, "type": header.c2_party_id_type},
                "role": header.role,
            },
            "to": {
                "party_id": {"value": header.c3_party_id, "type": header.c3_party_id_type},
                "role": header.role,
            },
        },
        "collaboration_info": {
            "service": {"value": header.service, "type": header.service_type},
            "action": header.action,
            "conversation_id": header.conversationid,
        },
        "message_properties": {
            "property": [
                {"name": "originalSender", "value": header.c1_party_id, "type": header.c1_party_id_type},
                {"name": "finalRecipient", "value": header.c4_party_id, "type": header.c4_party_id_type},
                *header.additional_properties,
            ]
        },
        "payload_info": {
            "attachments": [
                {
                    "content_id": content_id,
                    "content_type": content_type,
                    "content": base64.b64encode(_encode_attachment(content)).decode("ascii"),
                }
                for content_id, content_type, content in attachments
            ]
        },
    }


def message_header(details: dict[str, Any]) -> dict[str, Any]:
    """Header dict of a ``MessageDetails`` JSON, shaped like ``get_dict_header`` for the SOAP plugin."""
    metadata = details.get("metadata") or {}
    message_info = metadata.get("message_info") or {}
    party_info = metadata.get("party_info") or {}
    collaboration = metadata.get("collaboration_info") or {}
    service = collaboration.get("service") or {}
    properties = (metadata.get("message_properties") or {}).get("property") or []

    def party(side: dict[str, Any]) -> dict[str, Any]:
        party_id = side.get("party_id") or {}
        return {"name": party_id.get("value"), "type": party_id.get("type"), "role": side.get("role")}

    return {
        "messageId": message_info.get("message_id"),
        "timestamp": message_info.get("ebms3_timestamp"),
        "Party": {"From": party(party_info.get("from") or {}), "To": party(party_info.get("to") or {})},
        "CollaborationInfo": {
            "service": service.get("value"),
            "serviceType": service.get("type"),
            "action": collaboration.get("action"),
            "conversationId": collaboration.get("conversation_id"),
        },
        "MessageProperties": [_message_property(prop) for prop in properties],
        "PayloadInfo": [
            {
                "href": attachment.get("content_id"),
                "MimeType": attachment.get("content_type"),
                "name": attachment.get("name"),
            }
            for attachment in attachments_of(details)
        ],
    }


def _message_property(prop: dict[str, Any]) -> dict[str, Any]:
    """One property as ``{name: value}``; ``type`` only for the two party properties, as in SOAP."""
    name = str(prop.get("name"))
    result = {name: prop.get("value")}
    if name in ("originalSender", "finalRecipient"):
        result["type"] = prop.get("type")
    return result


def attachments_of(details: dict[str, Any]) -> list[dict[str, Any]]:
    """The attachment objects (``payload_info.attachments``) of a ``MessageDetails`` JSON."""
    metadata = details.get("metadata") or {}
    payload_info = metadata.get("payload_info") or {}
    attachments: list[dict[str, Any]] = payload_info.get("attachments") or []
    return attachments


def attachment_data(attachment: dict[str, Any]) -> bytes | None:
    """Decoded inline content of an attachment, or ``None`` if it was not embedded in the answer."""
    content = attachment.get("content")
    if content is None:
        return None
    return base64.b64decode(content)

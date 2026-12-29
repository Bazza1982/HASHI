"""Framing and policy for one gateway request carried over an Exchange relay.

Workbench hands its local Remote one loopback request (``POST
/exchange/relay/forward``) with a small JSON envelope. The local Remote carries
that request over the Exchange relay stream to the paired instance, where it is
answered against the target's own Workbench gateway. This module owns only what
crosses the relay and what both ends must agree on:

* length-prefixed messages so a stream carries whole requests and responses;
* the request/response message shapes;
* the path allow-list that keeps the target from being used as an open proxy.

Nothing here owns a socket or opens a file: the transport supplies frames and
the API layer supplies the answer.
"""

from __future__ import annotations

import base64
import binascii
import json
import re
import struct
from typing import Any, Mapping
from urllib.parse import unquote, urlsplit

SCHEMA_VERSION = 1
MAX_RELAY_MESSAGE_BYTES = 16 * 1024 * 1024
MAX_RELAY_BODY_BYTES = 16 * 1024 * 1024

RELAY_STATUS_PATH = "/workbench/v1/status"
RELAY_PROXY_PREFIX = "/workbench/v1/proxy/api/"

RELAY_METHODS = frozenset({"GET", "POST", "PUT", "PATCH", "DELETE"})
RELAY_REQUEST_HEADERS = frozenset(
    {"accept", "content-type", "x-hashi-gateway-budget-ms"}
)
RELAY_DROPPED_RESPONSE_HEADERS = frozenset(
    {"transfer-encoding", "connection", "content-length"}
)

_TARGET_INSTANCE_RE = re.compile(r"^[a-z0-9][a-z0-9._-]{0,63}$", re.IGNORECASE)
_REQUEST_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,128}$", re.ASCII)
_ERROR_CODE_RE = re.compile(r"^[a-z0-9_]{1,64}$", re.ASCII)


class RelayForwardError(ValueError):
    """A relayed request was refused. ``code`` names why, ``status`` the HTTP answer."""

    def __init__(self, code: str, status: int = 400):
        self.code = str(code or "relay_forward_invalid")
        self.status = int(status)
        super().__init__(self.code)


def relay_path_allowed(path: Any) -> bool:
    """True only for the two gateway route families a peer may ask for.

    The target executes the path against its own loopback gateway, so no
    scheme, host, fragment, backslash or dot segment is accepted: a peer cannot
    steer the target to another host or out of the gateway prefix.
    """
    if not isinstance(path, str) or not path or len(path) > 2048:
        return False
    if any(character in path for character in ("\r", "\n", "\t", "\x00", "\\")):
        return False
    if path.startswith("//") or "://" in path:
        return False
    try:
        parsed = urlsplit(path)
    except ValueError:
        return False
    if parsed.scheme or parsed.netloc or parsed.fragment:
        return False
    if parsed.path == RELAY_STATUS_PATH:
        return True
    if not parsed.path.startswith(RELAY_PROXY_PREFIX):
        return False
    decoded = unquote(parsed.path)
    if not decoded.startswith(RELAY_PROXY_PREFIX):
        return False
    if any(segment in {".", ".."} for segment in decoded.split("/")):
        return False
    return True


def _encode_json(value: Mapping[str, Any]) -> bytes:
    try:
        raw = json.dumps(
            dict(value), ensure_ascii=False, separators=(",", ":")
        ).encode("utf-8")
    except (TypeError, ValueError, UnicodeError) as exc:
        raise RelayForwardError("relay_message_invalid", 400) from exc
    if len(raw) > MAX_RELAY_MESSAGE_BYTES:
        raise RelayForwardError("relay_message_too_large", 413)
    return raw


def _decode_json(raw: Any) -> dict[str, Any]:
    if not isinstance(raw, (bytes, bytearray)):
        raise RelayForwardError("relay_message_invalid", 400)
    if len(raw) > MAX_RELAY_MESSAGE_BYTES:
        raise RelayForwardError("relay_message_too_large", 413)
    try:
        value = json.loads(bytes(raw).decode("utf-8"))
    except (UnicodeDecodeError, ValueError) as exc:
        raise RelayForwardError("relay_message_invalid", 400) from exc
    if not isinstance(value, dict):
        raise RelayForwardError("relay_message_invalid", 400)
    return value


def _decode_body(value: Any) -> bytes:
    if value is None:
        return b""
    if not isinstance(value, str):
        raise RelayForwardError("relay_body_invalid", 400)
    try:
        body = base64.b64decode(value.encode("ascii"), validate=True)
    except (binascii.Error, ValueError, UnicodeEncodeError) as exc:
        raise RelayForwardError("relay_body_invalid", 400) from exc
    if len(body) > MAX_RELAY_BODY_BYTES:
        raise RelayForwardError("relay_body_too_large", 413)
    return body


def _clean_request_headers(value: Any) -> dict[str, str]:
    if value is None:
        return {}
    if not isinstance(value, Mapping):
        raise RelayForwardError("relay_headers_invalid", 400)
    headers: dict[str, str] = {}
    for name, item in value.items():
        key = str(name).strip().lower()
        if key not in RELAY_REQUEST_HEADERS or not isinstance(item, str):
            continue
        if len(item) > 512 or any(character in item for character in ("\r", "\n")):
            raise RelayForwardError("relay_headers_invalid", 400)
        headers[key] = item
    return headers


def decode_forward_envelope(raw: bytes) -> dict[str, Any]:
    """Validate the loopback envelope Workbench sends to its local Remote."""
    value = _decode_json(raw)
    if value.get("v") != 1:
        raise RelayForwardError("relay_envelope_invalid", 400)
    allowed = {"v", "target_instance", "method", "path", "headers", "body_b64"}
    if set(value) - allowed:
        raise RelayForwardError("relay_envelope_invalid", 400)
    target = value.get("target_instance")
    if not isinstance(target, str) or _TARGET_INSTANCE_RE.fullmatch(target) is None:
        raise RelayForwardError("relay_target_invalid", 400)
    method = str(value.get("method") or "").strip().upper()
    if method not in RELAY_METHODS:
        raise RelayForwardError("relay_method_not_allowed", 403)
    path = value.get("path")
    if not relay_path_allowed(path):
        raise RelayForwardError("relay_path_not_allowed", 403)
    headers = _clean_request_headers(value.get("headers"))
    body = _decode_body(value.get("body_b64"))
    return {
        "target_instance": target.strip().lower(),
        "method": method,
        "path": path,
        "headers": headers,
        "body": body,
    }


def encode_relay_request(
    *,
    request_id: str,
    method: str,
    path: str,
    headers: Mapping[str, str] | None = None,
    body: bytes = b"",
) -> bytes:
    """Encode the message the initiator sends over the relay stream."""
    return _encode_json(
        {
            "v": 1,
            "kind": "relay_forward_request",
            "request_id": str(request_id),
            "method": str(method or "").upper(),
            "path": str(path or ""),
            "headers": dict(headers or {}),
            "body_b64": base64.b64encode(bytes(body or b"")).decode("ascii"),
        }
    )


def decode_relay_request(raw: bytes) -> dict[str, Any]:
    """Validate the message a paired peer sent over the relay stream."""
    value = _decode_json(raw)
    if value.get("v") != 1 or value.get("kind") != "relay_forward_request":
        raise RelayForwardError("relay_request_invalid", 400)
    request_id = value.get("request_id")
    if not isinstance(request_id, str) or _REQUEST_ID_RE.fullmatch(request_id) is None:
        raise RelayForwardError("relay_request_invalid", 400)
    method = str(value.get("method") or "").strip().upper()
    if method not in RELAY_METHODS:
        raise RelayForwardError("relay_method_not_allowed", 403)
    path = value.get("path")
    if not relay_path_allowed(path):
        raise RelayForwardError("relay_path_not_allowed", 403)
    headers = _clean_request_headers(value.get("headers"))
    body = _decode_body(value.get("body_b64"))
    return {
        "request_id": request_id,
        "method": method,
        "path": path,
        "headers": headers,
        "body": body,
    }


def encode_relay_response(
    *,
    request_id: str,
    status: int,
    headers: Mapping[str, str] | None = None,
    body: bytes = b"",
) -> bytes:
    """Encode the target's answer for the initiating Remote."""
    clean_headers: dict[str, str] = {}
    if isinstance(headers, Mapping):
        for name, item in headers.items():
            key = str(name).strip().lower()
            if (
                not key
                or key in RELAY_DROPPED_RESPONSE_HEADERS
                or not isinstance(item, str)
                or len(item) > 2048
                or any(character in item for character in ("\r", "\n"))
            ):
                continue
            clean_headers[key] = item
    return _encode_json(
        {
            "v": 1,
            "kind": "relay_forward_response",
            "request_id": str(request_id or ""),
            "status": int(status),
            "headers": clean_headers,
            "body_b64": base64.b64encode(bytes(body or b"")).decode("ascii"),
        }
    )


def encode_relay_error(*, request_id: str, code: str) -> bytes:
    """Encode a refusal: the target could not or would not run the request."""
    clean = str(code or "relay_forward_failed").strip().lower()
    if _ERROR_CODE_RE.fullmatch(clean) is None:
        clean = "relay_forward_failed"
    return _encode_json(
        {
            "v": 1,
            "kind": "relay_forward_response",
            "request_id": str(request_id or ""),
            "error": clean,
        }
    )


def decode_relay_response(raw: bytes) -> dict[str, Any]:
    """Validate the target's answer before it is handed back to Workbench."""
    value = _decode_json(raw)
    if value.get("v") != 1 or value.get("kind") != "relay_forward_response":
        raise RelayForwardError("relay_response_invalid", 502)
    request_id = str(value.get("request_id") or "")
    if "error" in value:
        code = str(value.get("error") or "relay_forward_failed").strip().lower()
        if _ERROR_CODE_RE.fullmatch(code) is None:
            code = "relay_forward_failed"
        return {"request_id": request_id, "error": code}
    status = value.get("status")
    if type(status) is not int or not 200 <= status <= 599:
        raise RelayForwardError("relay_response_invalid", 502)
    headers: dict[str, str] = {}
    raw_headers = value.get("headers")
    if isinstance(raw_headers, Mapping):
        for name, item in raw_headers.items():
            key = str(name).strip().lower()
            if key and isinstance(item, str) and key not in RELAY_DROPPED_RESPONSE_HEADERS:
                headers[key] = item
    return {
        "request_id": request_id,
        "status": status,
        "headers": headers,
        "body": _decode_body(value.get("body_b64")),
    }


def frame_relay_message(payload: bytes) -> bytes:
    """Prefix one message with its 4-byte length so a stream can carry many."""
    data = bytes(payload or b"")
    if len(data) > MAX_RELAY_MESSAGE_BYTES:
        raise RelayForwardError("relay_message_too_large", 413)
    return struct.pack(">I", len(data)) + data


class MessageAssembler:
    """Read length-prefixed messages out of relay data chunks in order."""

    def __init__(self, limit: int = MAX_RELAY_MESSAGE_BYTES):
        self._buffer = bytearray()
        self._limit = max(1, int(limit))

    def feed(self, chunk: bytes) -> list[bytes]:
        if not chunk:
            return []
        self._buffer.extend(chunk)
        messages: list[bytes] = []
        while len(self._buffer) >= 4:
            (length,) = struct.unpack(">I", self._buffer[:4])
            if length <= 0 or length > self._limit:
                raise RelayForwardError("relay_message_too_large", 413)
            if len(self._buffer) < 4 + length:
                break
            messages.append(bytes(self._buffer[4 : 4 + length]))
            del self._buffer[: 4 + length]
        return messages


__all__ = [
    "SCHEMA_VERSION",
    "MAX_RELAY_MESSAGE_BYTES",
    "MAX_RELAY_BODY_BYTES",
    "RELAY_STATUS_PATH",
    "RELAY_PROXY_PREFIX",
    "RELAY_METHODS",
    "RELAY_REQUEST_HEADERS",
    "RELAY_DROPPED_RESPONSE_HEADERS",
    "RelayForwardError",
    "MessageAssembler",
    "relay_path_allowed",
    "decode_forward_envelope",
    "encode_relay_request",
    "decode_relay_request",
    "encode_relay_response",
    "encode_relay_error",
    "decode_relay_response",
    "frame_relay_message",
]

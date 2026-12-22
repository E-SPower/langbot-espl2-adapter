"""ESPL v3 protocol primitives (pure functions, no I/O).

This module is the single place where the wire format of the E-SP-Line2
adapter gateway is expressed: the v3 message envelope, the event-type
namespace, the outbound frame builders and the frame-size guard.

Everything here is synchronous and side-effect free so it can be unit tested
without sockets. The reference implementation lives in
``E-SP-Line2/internal/adaptergateway`` (``client.go``, ``client_connector.go``,
``tool_router.go``) and ``internal/protocol/v3``.

Frame types
-----------
``connected``    gateway -> adapter handshake, immediately followed by a
                 ``tool_catalog`` downlink.
``message``      adapter -> gateway outbound reply (carries a MessageChain).
``tool_catalog`` both directions. Up: the adapter declares the inactive-field
                 tools it can serve. Down: the gateway pushes its registry.
``tool_call``    caller -> tool bridge invocation.
``tool_result``  tool bridge -> caller answer, correlated by ``call_id``.
``ack``/``ping``/``pong``/``error`` control frames.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import time
import uuid
from typing import Any, Final, Iterable, Mapping

PROTOCOL_VERSION: Final = "v3"

#: Hard inbound/outbound frame ceiling, mirroring the gateway ``MaxMessageSize``.
MAX_FRAME_SIZE: Final = 1024 * 1024

#: Default tool-call deadline, mirroring ``DefaultToolCallTimeout`` in Go.
DEFAULT_TOOL_TIMEOUT_MS: Final = 15_000

#: WebSocket subprotocol name negotiated during the handshake.
SUBPROTOCOL: Final = "espl"

# ── Frame types ────────────────────────────────────────────────────────────
FRAME_CONNECTED: Final = "connected"
FRAME_MESSAGE: Final = "message"
FRAME_TOOL_CATALOG: Final = "tool_catalog"
FRAME_TOOL_CALL: Final = "tool_call"
FRAME_TOOL_RESULT: Final = "tool_result"
FRAME_ACK: Final = "ack"
FRAME_PING: Final = "ping"
FRAME_PONG: Final = "pong"
FRAME_ERROR: Final = "error"

FRAME_TYPES: Final = frozenset(
    {
        FRAME_CONNECTED,
        FRAME_MESSAGE,
        FRAME_TOOL_CATALOG,
        FRAME_TOOL_CALL,
        FRAME_TOOL_RESULT,
        FRAME_ACK,
        FRAME_PING,
        FRAME_PONG,
        FRAME_ERROR,
    }
)

# ── Event types (protocol-v3.md §"事件类型") ────────────────────────────────
EVENT_MESSAGE_RECEIVED: Final = "message.received"
EVENT_MESSAGE_SENT: Final = "message.sent"
EVENT_MESSAGE_DELIVERED: Final = "message.delivered"
EVENT_MESSAGE_ACKED: Final = "message.acked"
EVENT_MESSAGE_FAILED: Final = "message.failed"

EVENT_ADAPTER_CONNECTED: Final = "adapter.connected"
EVENT_ADAPTER_DISCONNECTED: Final = "adapter.disconnected"
EVENT_ADAPTER_STARTED: Final = "adapter.started"
EVENT_ADAPTER_STOPPED: Final = "adapter.stopped"
EVENT_ADAPTER_ERROR: Final = "adapter.error"

EVENT_COMMAND_CREATED: Final = "command.created"
EVENT_COMMAND_QUEUED: Final = "command.queued"
EVENT_COMMAND_SENDING: Final = "command.sending"
EVENT_COMMAND_SENT: Final = "command.sent"
EVENT_COMMAND_FAILED: Final = "command.failed"
EVENT_COMMAND_RETRYING: Final = "command.retrying"
EVENT_COMMAND_EXPIRED: Final = "command.expired"

EVENT_SYSTEM_ERROR: Final = "system.error"
EVENT_SYSTEM_HEALTH_CHECK: Final = "system.health_check"

# ── E-commerce lifecycle events (inactive-fields.md §7) ────────────────────
#: The 20 events the adapter understands beyond plain chat (base 9 + the 11
#: XianYuApis-compatible ones).
EVENT_ORDER_CREATED: Final = "order.created"
EVENT_ORDER_PAID: Final = "order.paid"
EVENT_ORDER_SHIPPED: Final = "order.shipped"
EVENT_ORDER_DELIVERED: Final = "order.delivered"
EVENT_ORDER_CANCELLED: Final = "order.cancelled"
EVENT_ORDER_REFUNDED: Final = "order.refunded"
EVENT_LOGISTICS_UPDATED: Final = "logistics.updated"
EVENT_PRODUCT_UPDATED: Final = "product.updated"
EVENT_ACTIVITY_RECEIVED: Final = "activity.received"

EVENT_ITEM_PUBLISHED: Final = "item.published"
EVENT_ITEM_UPDATED: Final = "item.updated"
EVENT_ITEM_PRICE_UPDATED: Final = "item.price_updated"
EVENT_ITEM_OFF_SHELF: Final = "item.off_shelf"
EVENT_CONVERSATION_CREATED: Final = "conversation.created"
EVENT_TRADE_CARD_RECEIVED: Final = "trade.card.received"
EVENT_MEDIA_UPLOADED: Final = "media.uploaded"
EVENT_TOKEN_REFRESHED: Final = "token.refreshed"
EVENT_CATEGORY_RECOMMENDED: Final = "category.recommended"
EVENT_ADDRESS_DEFAULT: Final = "address.default"
EVENT_LOGIN_QRCODE: Final = "login.qrcode"

_ECOMMERCE_EVENTS: Final[frozenset[str]] = frozenset(
    {
        EVENT_ORDER_CREATED,
        EVENT_ORDER_PAID,
        EVENT_ORDER_SHIPPED,
        EVENT_ORDER_DELIVERED,
        EVENT_ORDER_CANCELLED,
        EVENT_ORDER_REFUNDED,
        EVENT_LOGISTICS_UPDATED,
        EVENT_PRODUCT_UPDATED,
        EVENT_ACTIVITY_RECEIVED,
        EVENT_ITEM_PUBLISHED,
        EVENT_ITEM_UPDATED,
        EVENT_ITEM_PRICE_UPDATED,
        EVENT_ITEM_OFF_SHELF,
        EVENT_CONVERSATION_CREATED,
        EVENT_TRADE_CARD_RECEIVED,
        EVENT_MEDIA_UPLOADED,
        EVENT_TOKEN_REFRESHED,
        EVENT_CATEGORY_RECOMMENDED,
        EVENT_ADDRESS_DEFAULT,
        EVENT_LOGIN_QRCODE,
    }
)

#: Events that carry a chat message chain rather than a lifecycle fact.
MESSAGE_EVENTS: Final[frozenset[str]] = frozenset(
    {
        EVENT_MESSAGE_RECEIVED,
        EVENT_MESSAGE_SENT,
        EVENT_MESSAGE_DELIVERED,
        EVENT_MESSAGE_ACKED,
        EVENT_MESSAGE_FAILED,
    }
)

#: Tools with ``category=query_action`` perform a state change and need
#: ``confirm=true`` before the gateway executes them (inactive-fields.md §9).
TOOL_CATEGORY_QUERY_ONLY: Final = "query_only"
TOOL_CATEGORY_QUERY_ACTION: Final = "query_action"

#: Gateway tool error codes (inactive-fields.md §10).
TOOL_ERR_NOT_FOUND: Final = "40401"
TOOL_ERR_BRIDGE_OFFLINE: Final = "40402"
TOOL_ERR_TIMEOUT: Final = "40403"
TOOL_ERR_INVALID_ARGS: Final = "40404"
TOOL_ERR_PERMISSION: Final = "40405"
TOOL_ERR_UPSTREAM: Final = "40406"
TOOL_ERR_CONFIRM_REQUIRED: Final = "40407"
TOOL_ERR_DISABLED: Final = "40408"

TOOL_ERROR_MESSAGES: Final[Mapping[str, str]] = {
    TOOL_ERR_NOT_FOUND: "tool not found",
    TOOL_ERR_BRIDGE_OFFLINE: "bridge instance offline",
    TOOL_ERR_TIMEOUT: "tool call timeout",
    TOOL_ERR_INVALID_ARGS: "invalid tool arguments",
    TOOL_ERR_PERMISSION: "adapter has no permission for this tool",
    TOOL_ERR_UPSTREAM: "upstream bridge error",
    TOOL_ERR_CONFIRM_REQUIRED: "tool requires confirmation",
    TOOL_ERR_DISABLED: "tool is disabled",
}

# Transport-level error codes used in ``error`` frames.
ERR_INVALID_JSON: Final = "40001"
ERR_INVALID_ENVELOPE: Final = "40002"
ERR_FRAME_TOO_LARGE: Final = "40003"
ERR_UNAUTHORIZED: Final = "40101"
ERR_NO_WRITE_PERMISSION: Final = "40103"


class ProtocolError(ValueError):
    """Raised when a frame or envelope violates the v3 contract."""


class FrameTooLarge(ProtocolError):
    """Raised when a frame exceeds :data:`MAX_FRAME_SIZE`."""

    def __init__(self, size: int, limit: int = MAX_FRAME_SIZE) -> None:
        super().__init__(f"frame of {size} bytes exceeds the {limit} byte limit")
        self.size = size
        self.limit = limit


# ── Small helpers ──────────────────────────────────────────────────────────


def now_ms() -> int:
    """Current Unix time in milliseconds (the protocol's only timestamp unit)."""

    return int(time.time() * 1000)


def generate_event_id() -> str:
    """Return a fresh UUID usable as ``event_id``/``call_id``."""

    return str(uuid.uuid4())


def generate_trace_id() -> str:
    """Return a fresh ``trace-<hex>`` identifier, matching the Go generator."""

    return f"trace-{uuid.uuid4().hex[:16]}"


def is_ecommerce_event(event_type: str) -> bool:
    """Report whether ``event_type`` is one of the 20 e-commerce lifecycle events."""

    return event_type in _ECOMMERCE_EVENTS


def tool_error_message(code: str) -> str:
    """Return the human readable message for a tool error code."""

    return TOOL_ERROR_MESSAGES.get(code, "unknown tool error")


# ── Envelope construction / parsing ────────────────────────────────────────


def build_envelope(
    event_type: str,
    payload: Mapping[str, Any] | None = None,
    *,
    platform: str = "",
    adapter_id: str = "",
    trace_id: str = "",
    event_id: str = "",
    timestamp: int | None = None,
    instance_id: str = "",
) -> dict[str, Any]:
    """Build a v3 :class:`MessageEnvelope` dictionary.

    Args:
        event_type: One of the ``EVENT_*`` constants.
        payload: Event body; ``payload.instance_id`` is injected when
            ``instance_id`` is given.
        platform: Platform identifier (``xianyu`` / ``taobao``).
        adapter_id: Adapter instance identifier.
        trace_id: Trace identifier; generated when omitted.
        event_id: Event identifier; generated when omitted.
        timestamp: Milliseconds since epoch; ``now_ms()`` when omitted.
        instance_id: Convenience for ``payload.instance_id`` injection.

    Returns:
        A JSON-serialisable envelope dictionary.

    Raises:
        ProtocolError: If ``event_type`` is empty or ``payload`` is not a mapping.
    """

    if not event_type:
        raise ProtocolError("event_type must not be empty")
    if payload is not None and not isinstance(payload, Mapping):
        raise ProtocolError("payload must be a mapping")

    body: dict[str, Any] = dict(payload or {})
    if instance_id:
        body["instance_id"] = instance_id

    return {
        "protocol_version": PROTOCOL_VERSION,
        "event_id": event_id or generate_event_id(),
        "trace_id": trace_id or generate_trace_id(),
        "timestamp": now_ms() if timestamp is None else int(timestamp),
        "platform": platform,
        "adapter_id": adapter_id,
        "event_type": event_type,
        "payload": body,
    }


def parse_envelope(frame: Mapping[str, Any]) -> dict[str, Any]:
    """Validate and normalise an inbound envelope.

    The returned dictionary is a shallow copy with defaults applied:
    ``payload`` becomes a fresh dict, ``timestamp`` an int and identifiers
    strings. Unknown extra fields are preserved.

    Args:
        frame: Raw decoded frame.

    Returns:
        The normalised envelope.

    Raises:
        ProtocolError: If the frame is not a valid v3 envelope.
    """

    if not isinstance(frame, Mapping):
        raise ProtocolError("frame must be a mapping")

    version = frame.get("protocol_version")
    if version != PROTOCOL_VERSION:
        raise ProtocolError(f"unsupported protocol_version: {version!r}")

    event_type = frame.get("event_type")
    if not isinstance(event_type, str) or not event_type:
        raise ProtocolError("missing event_type")

    payload = frame.get("payload")
    if payload is None:
        payload = {}
    if not isinstance(payload, Mapping):
        raise ProtocolError("payload must be a mapping")

    timestamp = frame.get("timestamp")
    if timestamp is None:
        timestamp = now_ms()
    try:
        timestamp = int(timestamp)
    except (TypeError, ValueError) as exc:
        raise ProtocolError("timestamp must be an integer of milliseconds") from exc

    envelope = dict(frame)
    envelope.update(
        {
            "protocol_version": PROTOCOL_VERSION,
            "event_id": str(frame.get("event_id") or generate_event_id()),
            "trace_id": str(frame.get("trace_id") or ""),
            "timestamp": timestamp,
            "platform": str(frame.get("platform") or ""),
            "adapter_id": str(frame.get("adapter_id") or ""),
            "event_type": event_type,
            "payload": dict(payload),
        }
    )
    return envelope


def inject_instance_id(
    payload: Mapping[str, Any] | None, instance_id: str
) -> dict[str, Any]:
    """Return ``payload`` with ``instance_id`` set.

    Args:
        payload: Original payload, may be ``None``.
        instance_id: Instance identifier to inject.

    Returns:
        A new payload mapping.

    Raises:
        ProtocolError: If ``instance_id`` is empty.
    """

    if not instance_id:
        raise ProtocolError("instance_id must not be empty")
    body: dict[str, Any] = dict(payload or {})
    body["instance_id"] = instance_id
    return body


def require_instance_id(payload: Mapping[str, Any]) -> str:
    """Return ``payload.instance_id`` or raise :class:`ProtocolError`.

    The gateway rejects outbound messages without one
    (``client.go:handleOutboundMessage``), so the adapter must never send a
    ``message`` frame without it.
    """

    instance_id = payload.get("instance_id") if isinstance(payload, Mapping) else None
    if not isinstance(instance_id, str) or not instance_id:
        raise ProtocolError("payload.instance_id is required for outbound messages")
    return instance_id


# ── Signing (optional, HMAC-SHA256) ────────────────────────────────────────


def _canonical(envelope: Mapping[str, Any]) -> bytes:
    body = {k: v for k, v in envelope.items() if k != "signature"}
    return json.dumps(
        body, sort_keys=True, separators=(",", ":"), ensure_ascii=False
    ).encode("utf-8")


def sign_envelope(envelope: Mapping[str, Any], secret: str) -> str:
    """Return the HMAC-SHA256 signature of ``envelope`` (excluding ``signature``)."""

    if not secret:
        raise ProtocolError("secret must not be empty")
    return hmac.new(
        secret.encode("utf-8"), _canonical(envelope), hashlib.sha256
    ).hexdigest()


def verify_envelope(envelope: Mapping[str, Any], secret: str) -> bool:
    """Constant-time verification of :func:`sign_envelope`."""

    signature = envelope.get("signature")
    if not isinstance(signature, str) or not signature:
        return False
    if not secret:
        return False
    return hmac.compare_digest(signature, sign_envelope(envelope, secret))


# ── Outbound frame builders ────────────────────────────────────────────────


def _base_frame(frame_type: str, identifier: str) -> dict[str, Any]:
    return {
        "type": frame_type,
        "id": identifier or generate_event_id(),
        "timestamp": now_ms(),
    }


def build_message_frame(
    *,
    instance_id: str,
    command_type: str = "send_text",
    conversation_id: str = "",
    target_id: str = "",
    sender_id: str = "",
    message_chain: Iterable[Mapping[str, Any]] | None = None,
    message_content: str = "",
    adapter_id: str = "",
    frame_id: str = "",
) -> dict[str, Any]:
    """Build an outbound ``message`` frame (the adapter's reply to the buyer).

    The payload keys mirror what ``buildBridgeCommand`` in the gateway reads:
    ``conversation_id``/``target_id``/``sender_id``/``message_chain``/
    ``message_content``/``command_type``/``instance_id``.

    ``cid``, ``toid`` and ``text`` are emitted alongside the long names because
    ``buildBridgeCommand`` produces exactly those for the bridge
    (``gateway.go:buildBridgeCommand``) and bridges such as
    ``adapters/xianyu/main.py`` read ``cid``/``toid``/``text`` first. Carrying
    both spellings keeps a frame usable whether the gateway re-normalises it or
    forwards it unchanged.

    Raises:
        ProtocolError: If ``instance_id`` is empty.
    """

    if not instance_id:
        raise ProtocolError("instance_id is required for outbound messages")

    conversation = conversation_id
    target = target_id or conversation_id
    payload = {
        "instance_id": instance_id,
        "command_type": command_type,
        "conversation_id": conversation,
        "cid": conversation,
        "target_id": target,
        "toid": target,
        "sender_id": sender_id or target,
        "message_content": message_content,
        "text": message_content,
        "message_chain": [dict(element) for element in (message_chain or [])],
    }
    frame = _base_frame(FRAME_MESSAGE, frame_id)
    frame["adapter_id"] = adapter_id
    frame["payload"] = payload
    return frame


def build_tool_call_frame(
    *,
    tool: str,
    instance_id: str,
    arguments: Mapping[str, Any] | None = None,
    call_id: str = "",
    semantic_id: str = "",
    conversation_id: str = "",
    confirm: bool = False,
    timeout_ms: int = DEFAULT_TOOL_TIMEOUT_MS,
    adapter_id: str = "",
) -> dict[str, Any]:
    """Build a ``tool_call`` frame.

    ``call_id`` doubles as the frame ``id`` because the gateway falls back to
    ``frame["id"]`` when ``payload.call_id`` is absent
    (``tool_router.go:buildToolCallRequestFromFrame``).

    Raises:
        ProtocolError: If ``tool`` or ``instance_id`` is empty.
    """

    if not tool:
        raise ProtocolError("tool must not be empty")
    if not instance_id:
        raise ProtocolError("instance_id is required for tool calls")

    cid = call_id or generate_event_id()
    frame = _base_frame(FRAME_TOOL_CALL, cid)
    frame["adapter_id"] = adapter_id
    frame["payload"] = {
        "call_id": cid,
        "tool": tool,
        "semantic_id": semantic_id or tool,
        "instance_id": instance_id,
        "conversation_id": conversation_id,
        "arguments": dict(arguments or {}),
        "confirm": bool(confirm),
        "timeout_ms": int(timeout_ms),
    }
    return frame


def build_tool_result_frame(
    *,
    call_id: str,
    tool: str = "",
    success: bool = True,
    data: Any = None,
    error: str = "",
    error_code: str = "",
    duration_ms: int = 0,
    semantic_id: str = "",
    instance_id: str = "",
) -> dict[str, Any]:
    """Build a ``tool_result`` frame correlated to ``call_id``.

    Raises:
        ProtocolError: If ``call_id`` is empty.
    """

    if not call_id:
        raise ProtocolError("call_id is required for tool results")

    frame = _base_frame(FRAME_TOOL_RESULT, call_id)
    payload: dict[str, Any] = {
        "call_id": call_id,
        "tool": tool,
        "semantic_id": semantic_id or tool,
        "success": bool(success),
        "data": data,
        "error": error,
        "error_code": error_code,
        "duration_ms": int(duration_ms),
    }
    if instance_id:
        payload["instance_id"] = instance_id
    frame["payload"] = payload
    return frame


def build_tool_catalog_frame(
    tools: Iterable[Mapping[str, Any]],
    *,
    adapter_id: str = "",
    frame_id: str = "",
    instance_id: str = "",
) -> dict[str, Any]:
    """Build a ``tool_catalog`` frame declaring the tools this adapter serves.

    The gateway accepts the list at the top level (``tool_router.go:
    RegisterToolsFromCatalogFrame``); both spellings are emitted-compatible,
    but the top-level form is canonical.
    """

    frame = _base_frame(FRAME_TOOL_CATALOG, frame_id)
    frame["adapter_id"] = adapter_id
    frame["tools"] = [dict(tool) for tool in tools]
    if instance_id:
        frame["instance_id"] = instance_id
    return frame


def build_ack_frame(acked_id: str, *, adapter_id: str = "") -> dict[str, Any]:
    """Build an ``ack`` frame acknowledging ``acked_id``."""

    frame = _base_frame(FRAME_ACK, acked_id)
    if adapter_id:
        frame["adapter_id"] = adapter_id
    return frame


def build_ping_frame(*, nonce: str = "") -> dict[str, Any]:
    """Build a heartbeat ``ping`` frame."""

    frame: dict[str, Any] = {"type": FRAME_PING, "timestamp": now_ms()}
    if nonce:
        frame["nonce"] = nonce
    return frame


def build_pong_frame(*, nonce: str = "") -> dict[str, Any]:
    """Build a heartbeat ``pong`` frame."""

    frame: dict[str, Any] = {"type": FRAME_PONG, "timestamp": now_ms()}
    if nonce:
        frame["nonce"] = nonce
    return frame


def build_error_frame(code: str, message: str, *, frame_id: str = "") -> dict[str, Any]:
    """Build an ``error`` notification frame."""

    return {
        "type": FRAME_ERROR,
        "id": frame_id or generate_event_id(),
        "code": code,
        "message": message,
        "timestamp": now_ms(),
    }


# ── Encoding / decoding / size guard ───────────────────────────────────────


def encode_frame(frame: Mapping[str, Any], *, limit: int = MAX_FRAME_SIZE) -> str:
    """Serialise ``frame`` to compact JSON and enforce the frame-size ceiling.

    Raises:
        FrameTooLarge: If the encoded frame exceeds ``limit`` bytes.
    """

    data = json.dumps(frame, ensure_ascii=False, separators=(",", ":"))
    size = len(data.encode("utf-8"))
    if size > limit:
        raise FrameTooLarge(size, limit)
    return data


def frame_size(frame: Mapping[str, Any]) -> int:
    """Return the UTF-8 byte length of the encoded frame."""

    return len(
        json.dumps(frame, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    )


def decode_frame(raw: str | bytes, *, limit: int = MAX_FRAME_SIZE) -> dict[str, Any]:
    """Decode a raw frame, enforcing the size ceiling before parsing.

    Raises:
        FrameTooLarge: If the raw frame exceeds ``limit`` bytes.
        ProtocolError: If the frame is not a JSON object.
    """

    if isinstance(raw, bytes):
        size = len(raw)
        if size > limit:
            raise FrameTooLarge(size, limit)
        text = raw.decode("utf-8", "replace")
    else:
        size = len(raw.encode("utf-8"))
        if size > limit:
            raise FrameTooLarge(size, limit)
        text = raw

    try:
        frame = json.loads(text)
    except json.JSONDecodeError as exc:
        raise ProtocolError(f"invalid JSON frame: {exc.msg}") from exc
    if not isinstance(frame, dict):
        raise ProtocolError("frame must be a JSON object")
    return frame


def is_frame_too_large_error(error: BaseException) -> bool:
    """Report whether ``error`` represents a frame-size violation.

    Catches both :class:`FrameTooLarge` and the ``1009`` close code websockets
    raises when the library, not the adapter, enforces the limit.
    """

    if isinstance(error, FrameTooLarge):
        return True
    # ``ConnectionClosed.code`` is deprecated; close codes live on the
    # ``Close`` frames at ``rcvd.code`` / ``sent.code`` (websockets >= 13.1).
    # ``sent`` carries the code when the local side enforced the limit.
    for attribute in ("rcvd", "sent"):
        close = getattr(error, attribute, None)
        if close is None:
            continue
        if getattr(close, "code", None) == 1009:
            return True
    if getattr(error, "rcvd", None) is None and getattr(error, "sent", None) is None:
        return getattr(error, "code", None) == 1009
    return False


__all__ = [
    "DEFAULT_TOOL_TIMEOUT_MS",
    "ERR_FRAME_TOO_LARGE",
    "ERR_INVALID_ENVELOPE",
    "ERR_INVALID_JSON",
    "ERR_NO_WRITE_PERMISSION",
    "ERR_UNAUTHORIZED",
    "EVENT_ACTIVITY_RECEIVED",
    "EVENT_ADAPTER_CONNECTED",
    "EVENT_ADAPTER_DISCONNECTED",
    "EVENT_ADAPTER_ERROR",
    "EVENT_ADAPTER_STARTED",
    "EVENT_ADAPTER_STOPPED",
    "EVENT_ADDRESS_DEFAULT",
    "EVENT_CATEGORY_RECOMMENDED",
    "EVENT_COMMAND_CREATED",
    "EVENT_COMMAND_EXPIRED",
    "EVENT_COMMAND_FAILED",
    "EVENT_COMMAND_QUEUED",
    "EVENT_COMMAND_RETRYING",
    "EVENT_COMMAND_SENDING",
    "EVENT_COMMAND_SENT",
    "EVENT_CONVERSATION_CREATED",
    "EVENT_ITEM_OFF_SHELF",
    "EVENT_ITEM_PRICE_UPDATED",
    "EVENT_ITEM_PUBLISHED",
    "EVENT_ITEM_UPDATED",
    "EVENT_LOGIN_QRCODE",
    "EVENT_LOGISTICS_UPDATED",
    "EVENT_MEDIA_UPLOADED",
    "EVENT_MESSAGE_ACKED",
    "EVENT_MESSAGE_DELIVERED",
    "EVENT_MESSAGE_FAILED",
    "EVENT_MESSAGE_RECEIVED",
    "EVENT_MESSAGE_SENT",
    "EVENT_ORDER_CANCELLED",
    "EVENT_ORDER_CREATED",
    "EVENT_ORDER_DELIVERED",
    "EVENT_ORDER_PAID",
    "EVENT_ORDER_REFUNDED",
    "EVENT_ORDER_SHIPPED",
    "EVENT_PRODUCT_UPDATED",
    "EVENT_SYSTEM_ERROR",
    "EVENT_SYSTEM_HEALTH_CHECK",
    "EVENT_TOKEN_REFRESHED",
    "EVENT_TRADE_CARD_RECEIVED",
    "FRAME_ACK",
    "FRAME_CONNECTED",
    "FRAME_ERROR",
    "FRAME_MESSAGE",
    "FRAME_PING",
    "FRAME_PONG",
    "FRAME_TOOL_CALL",
    "FRAME_TOOL_CATALOG",
    "FRAME_TOOL_RESULT",
    "FRAME_TYPES",
    "FrameTooLarge",
    "MAX_FRAME_SIZE",
    "MESSAGE_EVENTS",
    "PROTOCOL_VERSION",
    "ProtocolError",
    "SUBPROTOCOL",
    "TOOL_CATEGORY_QUERY_ACTION",
    "TOOL_CATEGORY_QUERY_ONLY",
    "TOOL_ERROR_MESSAGES",
    "TOOL_ERR_BRIDGE_OFFLINE",
    "TOOL_ERR_CONFIRM_REQUIRED",
    "TOOL_ERR_DISABLED",
    "TOOL_ERR_INVALID_ARGS",
    "TOOL_ERR_NOT_FOUND",
    "TOOL_ERR_PERMISSION",
    "TOOL_ERR_TIMEOUT",
    "TOOL_ERR_UPSTREAM",
    "build_ack_frame",
    "build_envelope",
    "build_error_frame",
    "build_message_frame",
    "build_ping_frame",
    "build_pong_frame",
    "build_tool_call_frame",
    "build_tool_catalog_frame",
    "build_tool_result_frame",
    "decode_frame",
    "encode_frame",
    "frame_size",
    "generate_event_id",
    "generate_trace_id",
    "inject_instance_id",
    "is_ecommerce_event",
    "is_frame_too_large_error",
    "now_ms",
    "parse_envelope",
    "require_instance_id",
    "sign_envelope",
    "tool_error_message",
    "verify_envelope",
    "_ECOMMERCE_EVENTS",
]

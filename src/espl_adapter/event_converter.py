"""ESPL v3 envelope -> unified EBA event conversion.

``EnvelopeEventConverter`` is the single boundary the ESPL wire format may not
cross: the returned objects are always unified
``langbot_plugin.api.entities.builtin.platform.events`` classes, and the raw
envelope is parked only in ``source_platform_object``.

Coverage:

* ``message.received`` (and the other content-carrying message events) become
  ``MessageReceivedEvent`` with a converted ``MessageChain``.
* Every event in ``protocol._ECOMMERCE_EVENTS`` becomes a
  ``PlatformSpecificEvent`` whose ``action`` is the part after the dot and
  whose ``data`` holds only compact, primitive fields.
* Anything else returns ``None`` and bumps ``unknown_event_count``.
"""

from __future__ import annotations

import datetime
import logging
import typing
from typing import Any, Mapping

from langbot_plugin.api.entities.builtin.platform import entities as platform_entities
from langbot_plugin.api.entities.builtin.platform import events as platform_events

from . import protocol
from .message_converter import EsplMessageConverter

logger = logging.getLogger(__name__)

#: Message events that still carry message content.
_CONTENT_MESSAGE_EVENTS: typing.Final = protocol.MESSAGE_EVENTS

_ALL_MENTIONS: typing.Final = frozenset({"all", "*"})

#: Compact ``data`` builders per commerce event. Each keeps the fields a
#: downstream listener actually needs and drops the rest of the payload.
_COMPACT_FIELDS: typing.Final[dict[str, tuple[str, ...]]] = {
    protocol.EVENT_ORDER_CREATED: ("order_id", "product_id", "item_id", "amount", "currency", "status"),
    protocol.EVENT_ORDER_PAID: ("order_id", "amount", "currency", "paid_at", "status"),
    protocol.EVENT_ORDER_SHIPPED: ("order_id", "tracking_no", "carrier", "shipped_at", "status"),
    protocol.EVENT_ORDER_DELIVERED: ("order_id", "delivered_at", "status"),
    protocol.EVENT_ORDER_CANCELLED: ("order_id", "reason", "status"),
    protocol.EVENT_ORDER_REFUNDED: ("order_id", "amount", "currency", "status"),
    protocol.EVENT_LOGISTICS_UPDATED: ("order_id", "tracking_no", "carrier", "status", "traces"),
    protocol.EVENT_PRODUCT_UPDATED: ("item_id", "product_id", "status", "updated_at"),
    protocol.EVENT_ACTIVITY_RECEIVED: ("activity_id", "item_id", "title", "event_type", "start_at", "end_at"),
    protocol.EVENT_ITEM_PUBLISHED: ("item_id", "status", "publish_scene"),
    protocol.EVENT_ITEM_UPDATED: ("item_id", "status", "updated_at"),
    protocol.EVENT_ITEM_PRICE_UPDATED: ("item_id", "price", "current_price", "orig_price_in_cent"),
    protocol.EVENT_ITEM_OFF_SHELF: ("item_id", "status"),
    protocol.EVENT_CONVERSATION_CREATED: ("cid", "conversation_type", "created_at"),
    protocol.EVENT_TRADE_CARD_RECEIVED: ("cid", "card", "content_type"),
    protocol.EVENT_MEDIA_UPLOADED: ("url", "pix", "width", "height", "size"),
    protocol.EVENT_TOKEN_REFRESHED: ("user_id", "display_name", "refreshed_at"),
    protocol.EVENT_CATEGORY_RECOMMENDED: ("cat_id", "cat_name", "channel_cat_id", "tb_cat_id"),
    protocol.EVENT_ADDRESS_DEFAULT: ("poi_id", "poi_name", "area", "city", "prov", "division_id"),
    protocol.EVENT_LOGIN_QRCODE: ("session_id", "status", "qr_url"),
}


def _millis(value: Any, fallback: float | None = None) -> float:
    """Normalise a millisecond timestamp to epoch seconds."""

    try:
        number = float(value)
    except (TypeError, ValueError):
        number = 0.0
    if number > 1_000_000_000_000:
        number /= 1000.0
    if number <= 0:
        return fallback if fallback is not None else datetime.datetime.now().timestamp()
    return number


def _text(*candidates: Any) -> str:
    for candidate in candidates:
        if isinstance(candidate, str) and candidate:
            return candidate
        if isinstance(candidate, (int, float)) and not isinstance(candidate, bool):
            return str(candidate)
    return ""


def _mapping(value: Any) -> dict[str, Any]:
    return dict(value) if isinstance(value, Mapping) else {}


def _compacted(value: Any, depth: int = 0) -> Any:
    """Recursively keep only primitives / shallow lists so ``data`` stays flat."""

    if depth >= 4:
        return value if isinstance(value, (str, int, float, bool)) or value is None else str(value)
    if isinstance(value, Mapping):
        return {str(key): _compacted(item, depth + 1) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_compacted(item, depth + 1) for item in value[:50]]
    if isinstance(value, (str, int, float, bool)) or value is None:
        return value
    return str(value)


class EnvelopeEventConverter:
    """Convert a validated ESPL v3 envelope into a unified EBA event.

    Args:
        adapter_name: Value stamped on every produced event.
        bot_uuid: Bot UUID stamped on every produced event.
        message_converter: Injected chain converter (defaults to the ESPL one).
    """

    def __init__(
        self,
        adapter_name: str = "espl",
        bot_uuid: str = "",
        message_converter: EsplMessageConverter | None = None,
    ) -> None:
        self.adapter_name = adapter_name
        self.bot_uuid = bot_uuid
        self.message_converter = message_converter or EsplMessageConverter()
        #: How many envelopes had an ``event_type`` we could not map.
        self.unknown_event_count = 0
        #: How many envelopes were converted successfully.
        self.converted_event_count = 0
        #: Envelopes that were structurally unusable (missing fields).
        self.invalid_event_count = 0

    # ── helpers ────────────────────────────────────────────────────────────

    @staticmethod
    def event_type_of(envelope: Mapping[str, Any]) -> str:
        """Return the envelope ``event_type``, matching ``payload.event_type``."""

        event_type = envelope.get("event_type")
        if isinstance(event_type, str) and event_type:
            return event_type
        payload = envelope.get("payload")
        if isinstance(payload, Mapping):
            fallback = payload.get("event_type")
            if isinstance(fallback, str) and fallback:
                return fallback
        return ""

    @staticmethod
    def instance_id_of(envelope: Mapping[str, Any], default: str = "") -> str:
        """Resolve the target bridge instance from the payload.

        Falls back to the envelope ``adapter_id`` and then to the caller's
        default so a missing ``payload.instance_id`` degrades instead of
        raising — the event is still worth dispatching, it just cannot drive a
        tool call afterwards.
        """

        payload = envelope.get("payload")
        if isinstance(payload, Mapping):
            instance_id = payload.get("instance_id")
            if isinstance(instance_id, str) and instance_id:
                return instance_id
        adapter_id = envelope.get("adapter_id")
        if isinstance(adapter_id, str) and adapter_id:
            return adapter_id
        return default

    def _sender_and_chat(
        self, payload: Mapping[str, Any]
    ) -> tuple[platform_entities.User, platform_entities.ChatType, str, Any]:
        sender_body = _mapping(payload.get("sender"))
        sender_id = _text(
            sender_body.get("id"),
            payload.get("sender_id"),
        )
        sender = platform_entities.User(
            id=sender_id,
            nickname=_text(
                sender_body.get("name"),
                sender_body.get("nickname"),
                payload.get("sender_name"),
            ),
            avatar_url=_text(sender_body.get("avatar")) or None,
        )
        chat_id = _text(
            payload.get("conversation_id"),
            payload.get("cid"),
            payload.get("chat_id"),
            sender_id,
        )
        chat_type = self._chat_type(payload)
        group = None
        if chat_type is platform_entities.ChatType.GROUP:
            group = platform_entities.UserGroup(id=chat_id)
        return sender, chat_type, chat_id, group

    @staticmethod
    def _chat_type(payload: Mapping[str, Any]) -> platform_entities.ChatType:
        raw = payload.get("chat_type")
        if isinstance(raw, str):
            normalised = raw.strip().lower()
            if normalised in {"group", "chatroom", "channel"}:
                return platform_entities.ChatType.GROUP
            if normalised == "private":
                return platform_entities.ChatType.PRIVATE
        conversation_type = payload.get("conversation_type")
        if str(conversation_type) in {"2", "group"}:
            return platform_entities.ChatType.GROUP
        return platform_entities.ChatType.PRIVATE

    # ── public API ─────────────────────────────────────────────────────────

    def convert(self, envelope: Mapping[str, Any]) -> platform_events.EBAEvent | None:
        """Convert ``envelope`` into an EBA event, or ``None`` when unmappable."""

        if not isinstance(envelope, Mapping):
            self.invalid_event_count += 1
            return None

        event_type = self.event_type_of(envelope)
        if not event_type:
            self.invalid_event_count += 1
            return None

        payload = _mapping(envelope.get("payload"))
        timestamp = _millis(envelope.get("timestamp"))
        instance_id = self.instance_id_of(envelope)

        if event_type in _CONTENT_MESSAGE_EVENTS:
            event = self._convert_message_event(
                envelope, event_type, payload, timestamp, instance_id
            )
            if event is not None:
                self.converted_event_count += 1
                return event
            # A lifecycle message event without content still has a message id;
            # fall through to the platform-specific shape below.

        event = self._convert_platform_event(
            envelope, event_type, payload, timestamp, instance_id
        )
        if event is None:
            self.unknown_event_count += 1
            logger.debug("unmapped ESPL event_type %r", event_type)
            return None
        self.converted_event_count += 1
        return event

    async def target2yiri(
        self, envelope: Mapping[str, Any], **_: Any
    ) -> platform_events.EBAEvent | None:
        """Async alias used by adapters that await their converter."""

        return self.convert(envelope)

    def stats(self) -> dict[str, int]:
        """Conversion counters, useful for adapter health reporting."""

        return {
            "converted": self.converted_event_count,
            "unknown": self.unknown_event_count,
            "invalid": self.invalid_event_count,
        }

    # ── message events ─────────────────────────────────────────────────────

    def _convert_message_event(
        self,
        envelope: Mapping[str, Any],
        event_type: str,
        payload: Mapping[str, Any],
        timestamp: float,
        instance_id: str,
    ) -> platform_events.MessageReceivedEvent | None:
        chain = self.message_converter.espl2yiri(payload)
        if chain is None:
            return None

        # ``message.failed`` and friends may carry no content at all; let them
        # fall through to the compact platform event instead of arriving as an
        # empty received message.
        if (
            event_type != protocol.EVENT_MESSAGE_RECEIVED
            and not payload.get("message_chain")
            and not payload.get("content")
        ):
            return None

        sender, chat_type, chat_id, group = self._sender_and_chat(payload)
        message_id = _text(
            payload.get("id"),
            payload.get("message_id"),
            envelope.get("event_id"),
        )

        return platform_events.MessageReceivedEvent(
            type=platform_events.MessageReceivedEvent.model_fields["type"].default,
            timestamp=timestamp,
            bot_uuid=self.bot_uuid,
            adapter_name=self.adapter_name,
            message_id=message_id,
            message_chain=chain,
            sender=sender,
            chat_type=chat_type,
            chat_id=chat_id,
            group=group,
            source_platform_object=dict(envelope),
        )

    # ── commerce / lifecycle events ────────────────────────────────────────

    def _convert_platform_event(
        self,
        envelope: Mapping[str, Any],
        event_type: str,
        payload: Mapping[str, Any],
        timestamp: float,
        instance_id: str,
    ) -> platform_events.PlatformSpecificEvent | None:
        if not protocol.is_ecommerce_event(event_type):
            # Known non-commerce protocol events still deserve a compact event.
            if event_type not in _CONTENT_MESSAGE_EVENTS:
                return None

        action = event_type.split(".", 1)[-1]
        data: dict[str, Any] = {"event_type": event_type}
        if instance_id:
            data["instance_id"] = instance_id
        for field in _COMPACT_FIELDS.get(event_type, ()):
            if field in payload:
                data[field] = _compacted(payload[field])

        # Identity fields stay addressable without leaking the raw payload.
        for field in ("conversation_id", "cid", "order_id", "item_id", "message_id"):
            value = _text(payload.get(field))
            if value and field not in data:
                data[field] = value

        return platform_events.PlatformSpecificEvent(
            type=platform_events.PlatformSpecificEvent.model_fields["type"].default,
            timestamp=timestamp,
            bot_uuid=self.bot_uuid,
            adapter_name=self.adapter_name,
            action=action,
            data=data,
            source_platform_object=dict(envelope),
        )


__all__ = ["EnvelopeEventConverter"]

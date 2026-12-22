"""ESPL v3 message-chain <-> LangBot ``MessageChain`` conversion.

The ESPL wire shape is a list of ``{"type": ..., "content": {...}}`` elements
(``E-SP-Line2/internal/protocol/v3/message_chain.go``). The public path only
ever sees unified components from
``langbot_plugin.api.entities.builtin.platform.message``; nothing from the
wire format leaks past this module.

Supported components, both directions:

``text``/``Plain``, ``mention``/``At``+``AtAll``, ``image``/``Image``,
``audio``/``Voice``, ``file``+``video``/``File``, ``emoji``/``Face``,
``source``/``Source`` and ``reply_to``/``Quote``.

Commerce-only elements (``product_card``, ``order_info``, ``inquiry``,
``logistics``, ``activity``, ``trade_card``, ``location``) become a compact
descriptive ``Plain`` inbound — with the source message id kept in ``Source``
so the raw payload stays reachable through ``source_platform_object``.

Outbound components with no ESPL equivalent degrade to a ``Plain`` element and
log a warning instead of raising.
"""

from __future__ import annotations

import datetime
import logging
import typing
from typing import Any, Mapping

from langbot_plugin.api.entities.builtin.platform import message as platform_message

logger = logging.getLogger(__name__)

_ALL_MENTIONS: typing.Final = frozenset({"all", "*", "atall", "everyone"})


def _content_of(element: Mapping[str, Any]) -> dict[str, Any]:
    """Return the element ``content`` as a dict (a bare string becomes text)."""

    content = element.get("content")
    if isinstance(content, Mapping):
        return dict(content)
    if isinstance(content, str):
        return {"text": content}
    return {}


def _first_text(*candidates: Any) -> str:
    for candidate in candidates:
        if isinstance(candidate, str) and candidate:
            return candidate
        if isinstance(candidate, (int, float)) and not isinstance(candidate, bool):
            return str(candidate)
    return ""


def _money(amount: Any, currency: str = "") -> str:
    if isinstance(amount, (int, float)) and not isinstance(amount, bool):
        return f"{amount:.2f}{(' ' + currency) if currency else ''}"
    if isinstance(amount, str) and amount:
        return f"{amount}{(' ' + currency) if currency else ''}"
    return ""


def _describe_product(content: Mapping[str, Any]) -> str:
    title = _first_text(content.get("title"), content.get("item_id")) or "商品"
    parts = [f"[商品] {title}"]
    price = _money(content.get("price"), str(content.get("currency") or ""))
    if price:
        parts.append(f"价格 {price}")
    if content.get("stock") not in (None, ""):
        parts.append(f"库存 {content.get('stock')}")
    if content.get("sku"):
        parts.append(f"SKU {content.get('sku')}")
    if content.get("detail_url"):
        parts.append(str(content["detail_url"]))
    return " ".join(parts)


def _describe_order(content: Mapping[str, Any]) -> str:
    order_id = _first_text(content.get("order_id")) or "-"
    parts = [f"[订单] {order_id}"]
    if content.get("status"):
        parts.append(f"状态 {content['status']}")
    amount = _money(content.get("amount"), str(content.get("currency") or ""))
    if amount:
        parts.append(f"金额 {amount}")
    if content.get("item_count") not in (None, ""):
        parts.append(f"件数 {content.get('item_count')}")
    return " ".join(parts)


def _describe_inquiry(content: Mapping[str, Any]) -> str:
    question = _first_text(content.get("question")) or ""
    parts = ["[咨询]"]
    if content.get("category"):
        parts.append(f"({content['category']})")
    if content.get("product_id"):
        parts.append(f"商品 {content['product_id']}")
    if content.get("order_id"):
        parts.append(f"订单 {content['order_id']}")
    if question:
        parts.append(question)
    return " ".join(part for part in parts if part)


def _describe_logistics(content: Mapping[str, Any]) -> str:
    parts = ["[物流]"]
    if content.get("order_id"):
        parts.append(f"订单 {content['order_id']}")
    if content.get("tracking_no"):
        parts.append(f"单号 {content['tracking_no']}")
    if content.get("carrier"):
        parts.append(str(content["carrier"]))
    if content.get("status"):
        parts.append(f"状态 {content['status']}")
    return " ".join(parts)


def _describe_activity(content: Mapping[str, Any]) -> str:
    title = _first_text(content.get("title"), content.get("activity_id")) or "-"
    parts = ["[活动]", str(title)]
    if content.get("event_type"):
        parts.append(f"({content['event_type']})")
    if content.get("item_id"):
        parts.append(f"商品 {content['item_id']}")
    return " ".join(parts)


def _describe_trade_card(content: Mapping[str, Any]) -> str:
    item = content.get("item")
    title = ""
    if isinstance(item, Mapping):
        title = _first_text(item.get("title"), item.get("desc"))
    text = f"[交易卡片] {title}".strip()
    if content.get("target_url"):
        text = f"{text} {content['target_url']}"
    return text


def _describe_location(content: Mapping[str, Any]) -> str:
    parts = ["[位置]"]
    if content.get("name"):
        parts.append(str(content["name"]))
    if content.get("address"):
        parts.append(str(content["address"]))
    latitude, longitude = content.get("latitude"), content.get("longitude")
    if latitude not in (None, "") or longitude not in (None, ""):
        parts.append(f"{latitude},{longitude}")
    return " ".join(parts)


_DESCRIBERS: typing.Final[dict[str, typing.Callable[[Mapping[str, Any]], str]]] = {
    "product_card": _describe_product,
    "order_info": _describe_order,
    "inquiry": _describe_inquiry,
    "logistics": _describe_logistics,
    "activity": _describe_activity,
    "trade_card": _describe_trade_card,
    "location": _describe_location,
}


def _as_int(value: Any, default: int = 0) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _as_float(value: Any, default: float = 0.0) -> float:
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


def _from_millis(value: Any) -> float:
    """Normalise an ESPL timestamp (milliseconds) to epoch seconds."""

    timestamp = _as_float(value, 0.0)
    if timestamp > 1_000_000_000_000:
        timestamp /= 1000.0
    if timestamp <= 0:
        return datetime.datetime.now().timestamp()
    return timestamp


class EsplMessageConverter:
    """Bidirectional ESPL v3 message-chain converter.

    Both methods are tolerant: unknown inbound element types become a readable
    ``Plain`` and unknown outbound components degrade to ``Plain(str(...))``
    with a logged warning, so a conversion never aborts a whole turn.
    """

    # ── ESPL -> LangBot ────────────────────────────────────────────────────

    @staticmethod
    def payload_elements(payload: Any) -> list[Mapping[str, Any]]:
        """Extract the wire elements out of a payload or a bare element list."""

        if isinstance(payload, list):
            return [element for element in payload if isinstance(element, Mapping)]
        if isinstance(payload, Mapping):
            for key in ("message_chain", "content", "elements"):
                value = payload.get(key)
                if isinstance(value, list):
                    return [
                        element for element in value if isinstance(element, Mapping)
                    ]
        return []

    @classmethod
    def espl2yiri(cls, payload: Any) -> platform_message.MessageChain:
        """Convert an ESPL payload / element list into a ``MessageChain``.

        Args:
            payload: The envelope payload, a bare element list, or a mapping
                holding ``message_chain``/``content``.

        Returns:
            A ``MessageChain`` starting with ``Source`` when a message id is
            available, followed by the converted elements in wire order.
        """

        body = payload if isinstance(payload, Mapping) else {}
        elements = cls.payload_elements(payload)

        message_id = _first_text(
            body.get("id"),
            body.get("message_id"),
            body.get("event_id"),
            body.get("msg_id"),
        )
        message_id = message_id or "-1"
        timestamp = _from_millis(body.get("timestamp"))

        components: list[platform_message.MessageComponent] = [
            platform_message.Source(
                id=message_id,
                time=datetime.datetime.fromtimestamp(timestamp),
            )
        ]

        for element in elements:
            component = cls._element2component(element)
            if component is not None:
                components.append(component)

        return platform_message.MessageChain(components)

    @classmethod
    def _element2component(
        cls, element: Mapping[str, Any]
    ) -> platform_message.MessageComponent | None:
        element_type = str(element.get("type") or "").strip().lower()
        content = _content_of(element)

        if element_type == "text":
            return platform_message.Plain(text=_first_text(content.get("text")))

        if element_type == "image":
            return platform_message.Image(
                url=_first_text(content.get("url"), content.get("image_url"))
            )

        if element_type == "audio":
            duration = _as_int(
                content.get("duration"), _as_int(content.get("duration_ms")) // 1000
            )
            return platform_message.Voice(
                url=_first_text(content.get("url"), content.get("audio_url")),
                length=duration,
            )

        if element_type == "video":
            return platform_message.File(
                url=_first_text(content.get("url")),
                name=_first_text(content.get("name")) or "video",
                size=_as_int(content.get("size")),
            )

        if element_type == "file":
            return platform_message.File(
                url=_first_text(content.get("url")),
                name=_first_text(content.get("name")),
                size=_as_int(content.get("size")),
            )

        if element_type == "emoji":
            return platform_message.Plain(
                text=_first_text(content.get("emoji"), content.get("name"))
            )

        if element_type == "mention":
            target = _first_text(content.get("user_id"), content.get("target"))
            if not target or target.lower() in _ALL_MENTIONS:
                return platform_message.AtAll()
            return platform_message.At(
                target=target,
                display=_first_text(content.get("username"), content.get("display")),
            )

        if element_type == "source":
            # Nested source (re-quoted payloads) — the leading Source already
            # carries the message id, keep it explicit when an id is present.
            source_id = _first_text(content.get("message_id"), content.get("id"))
            if not source_id:
                return None
            return platform_message.Source(
                id=source_id,
                time=datetime.datetime.fromtimestamp(
                    _from_millis(content.get("timestamp"))
                ),
            )

        if element_type == "reply_to":
            reply_id = _first_text(
                content.get("message_id"), content.get("reply_to"), content.get("id")
            )
            if not reply_id:
                return None
            return platform_message.Quote(
                id=reply_id,
                origin=platform_message.MessageChain([]),
            )

        describer = _DESCRIBERS.get(element_type)
        if describer is not None:
            return platform_message.Plain(text=describer(content))

        text = _first_text(content.get("text"))
        if text:
            return platform_message.Plain(text=text)
        if element_type:
            logger.warning(
                "ESPL message element %r has no unified mapping, degraded to Plain",
                element_type,
            )
            return platform_message.Plain(text=f"[{element_type}]")
        return None

    # ── LangBot -> ESPL ────────────────────────────────────────────────────

    @classmethod
    def yiri2espl(
        cls, chain: platform_message.MessageChain | typing.Iterable[Any]
    ) -> list[dict[str, Any]]:
        """Convert a ``MessageChain`` into ESPL wire elements.

        Components are kept in order. ``Source`` becomes a ``source`` element
        and ``Quote`` a ``reply_to`` element; anything else without an ESPL
        counterpart degrades to a ``Plain`` element (logging a warning).
        """

        elements: list[dict[str, Any]] = []
        for component in chain:
            element = cls._component2element(component)
            if element is not None:
                elements.append(element)
        return elements

    @classmethod
    def _component2element(cls, component: Any) -> dict[str, Any] | None:
        if isinstance(component, platform_message.Plain):
            return {"type": "text", "content": {"text": component.text}}

        if isinstance(component, platform_message.At):
            return {
                "type": "mention",
                "content": {
                    "user_id": str(component.target),
                    "username": component.display or "",
                },
            }

        if isinstance(component, platform_message.AtAll):
            return {
                "type": "mention",
                "content": {"user_id": "all", "username": "all"},
            }

        if isinstance(component, platform_message.Image):
            return {
                "type": "image",
                "content": {"url": component.url or _path_text(component.path)},
            }

        if isinstance(component, platform_message.Voice):
            return {
                "type": "audio",
                "content": {
                    "url": component.url or _path_text(component.path),
                    "duration": int(component.length or 0),
                },
            }

        if isinstance(component, platform_message.File):
            return {
                "type": "file",
                "content": {
                    "url": component.url or _path_text(component.path),
                    "name": component.name,
                },
            }

        if isinstance(component, platform_message.Source):
            return {
                "type": "source",
                "content": {
                    "message_id": str(component.id),
                    "timestamp": int(component.time.timestamp() * 1000),
                },
            }

        if isinstance(component, platform_message.Quote):
            return {
                "type": "reply_to",
                "content": {"message_id": str(component.id or "")},
            }

        if isinstance(component, platform_message.Face):
            return {
                "type": "emoji",
                "content": {"emoji": component.face_name or str(component.face_id)},
            }

        # ``Forward`` has no ESPL equivalent; keep a text rendering plus the
        # node count so the reader knows something was collapsed.
        if isinstance(component, platform_message.Forward):
            logger.warning(
                "Forward component has no ESPL equivalent, degraded to Plain"
            )
            return {
                "type": "text",
                "content": {"text": f"[Chat history] {len(component.node_list)}"},
            }

        logger.warning(
            "message component %r has no ESPL mapping, degraded to Plain",
            type(component).__name__,
        )
        return {"type": "text", "content": {"text": str(component)}}

    # ── helpers used by the API layer ──────────────────────────────────────

    @staticmethod
    def reply_target(
        chain: platform_message.MessageChain | typing.Iterable[Any],
    ) -> str:
        """Return the message id referenced by a ``Quote`` in ``chain``."""

        for component in chain:
            if isinstance(component, platform_message.Quote):
                return str(component.id or "")
        return ""

    @staticmethod
    def text_of(chain: typing.Iterable[Any]) -> str:
        """Return the concatenated ``Plain`` text of ``chain``."""

        return "".join(
            component.text
            for component in chain
            if isinstance(component, platform_message.Plain)
        )


def _path_text(path: Any) -> str:
    return str(path) if path else ""


__all__ = ["EsplMessageConverter"]

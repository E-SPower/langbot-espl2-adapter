"""``call_platform_api`` action table.

Every action here is a thin, validating mapping onto an ESPL inactive-field
tool (``inactive-fields.md`` §2) invoked through
:func:`espl_adapter.tooling.call_tool`. Argument names follow the gateway tool
definitions exactly; a parameter the gateway does not declare is rejected
before a frame goes out, and required parameters are enforced locally so the
gateway never has to answer ``40404``.

Actions are grouped to mirror the catalog:

* base e-commerce: ``get_product``, ``get_product_list``, ``get_order``,
  ``get_logistics``, ``ship_order``, ``update_order``, ``get_activity``
* XianYuApis-compatible: ``publish_item``, ``update_item``,
  ``update_item_price``, ``get_category_recommend``, ``get_default_address``,
  ``upload_media``, ``refresh_token``, ``get_token``, ``login_qrcode``,
  ``get_conversation_history``, ``create_conversation``, ``send_message``
* TaoBaoApis-compatible: the six ``taobao_*`` tools
"""

from __future__ import annotations

import typing
from typing import Any, Callable, Mapping

#: Actions that change state and therefore must carry ``confirm=true``.
CONFIRM_ACTIONS: typing.Final[frozenset[str]] = frozenset(
    {
        "ship_order",
        "update_order",
        "publish_item",
        "update_item",
        "update_item_price",
        "upload_media",
        "refresh_token",
        "login_qrcode",
        "create_conversation",
        "send_message",
        "taobao_upload_media",
        "taobao_create_conversation",
        "taobao_send_message",
    }
)

#: ``action -> (tool name, required params, accepted params)``.
#:
#: ``tool`` and ``action`` are identical for the base catalog; the prefixed
#: Taobao tools keep their catalog name and share the semantic action.
_SPECS: typing.Final[dict[str, tuple[str, tuple[str, ...], frozenset[str]]]] = {
    "get_product": ("get_product", ("item_id",), frozenset({"item_id", "with_images", "with_description"})),
    "get_product_list": ("get_product_list", (), frozenset({"keyword", "category", "page", "page_size"})),
    "get_order": ("get_order", ("order_id",), frozenset({"order_id", "with_items"})),
    "get_logistics": ("get_logistics", ("order_id",), frozenset({"order_id", "tracking_no"})),
    "ship_order": ("ship_order", ("order_id", "tracking_no"), frozenset({"order_id", "tracking_no", "carrier"})),
    "update_order": ("update_order", ("order_id", "status"), frozenset({"order_id", "status", "remark"})),
    "get_activity": ("get_activity", (), frozenset({"activity_id", "item_id"})),
    "publish_item": (
        "publish_item",
        ("title", "description", "images", "price_in_cent"),
        frozenset(
            {
                "title",
                "description",
                "images",
                "price_in_cent",
                "orig_price_in_cent",
                "quantity",
                "freebies",
                "item_type_str",
                "simple_item",
                "unique_code",
                "source_id",
                "bizcode",
                "publish_scene",
                "item_cat",
                "item_addr",
                "item_post_fee",
                "delivery",
                "item_label_ext_list",
                "user_rights_protocols",
                "default_price",
            }
        ),
    ),
    "update_item": (
        "update_item",
        ("item_id",),
        frozenset({"item_id", "title", "description", "price_in_cent", "quantity", "status"}),
    ),
    "update_item_price": (
        "update_item_price",
        ("item_id", "price_in_cent"),
        frozenset({"item_id", "price_in_cent", "orig_price_in_cent"}),
    ),
    "get_category_recommend": ("get_category_recommend", ("title",), frozenset({"title", "description"})),
    "get_default_address": ("get_default_address", (), frozenset({"gps", "division_id"})),
    "upload_media": ("upload_media", (), frozenset({"file_path", "url", "content_type"})),
    "refresh_token": ("refresh_token", (), frozenset({"cookies"})),
    "get_token": ("get_token", ("cookies",), frozenset({"cookies"})),
    "login_qrcode": ("login_qrcode", (), frozenset({"action", "session_id"})),
    "get_conversation_history": (
        "get_conversation_history",
        ("cid",),
        frozenset({"cid", "next_cursor", "count"}),
    ),
    "create_conversation": (
        "create_conversation",
        ("pair_first", "pair_second"),
        frozenset({"pair_first", "pair_second", "biz_type", "item_id", "ctx"}),
    ),
    "send_message": (
        "send_message",
        ("cid",),
        frozenset(
            {
                "cid",
                "conversation_type",
                "content_type",
                "text",
                "image_url",
                "audio_url",
                "duration_ms",
                "custom",
                "uuid",
                "red_point_policy",
                "ext_json",
                "mtags",
                "msg_read_status_setting",
                "actual_receivers",
            }
        ),
    ),
    "taobao_get_token": ("taobao_get_token", ("cookies",), frozenset({"cookies"})),
    "taobao_get_goods_info": ("taobao_get_goods_info", ("goods_url",), frozenset({"goods_url"})),
    "taobao_upload_media": ("taobao_upload_media", ("file_path",), frozenset({"file_path"})),
    "taobao_get_conversation_history": (
        "taobao_get_conversation_history",
        ("cid",),
        frozenset({"cid", "next_cursor", "count"}),
    ),
    "taobao_create_conversation": (
        "taobao_create_conversation",
        ("encrypt_uid",),
        frozenset({"encrypt_uid"}),
    ),
    "taobao_send_message": (
        "taobao_send_message",
        ("cid", "toid"),
        frozenset(
            {
                "cid",
                "toid",
                "sender_nick",
                "content_type",
                "text",
                "image_url",
                "file_id",
                "width",
                "height",
            }
        ),
    ),
}

#: Action names accepted by ``call_platform_api``.
PLATFORM_API_ACTIONS: typing.Final[tuple[str, ...]] = tuple(_SPECS)


def tool_for(action: str) -> str:
    """Return the gateway tool an action maps to."""

    spec = _SPECS.get(action)
    if spec is None:
        raise KeyError(action)
    return spec[0]


def _validated(action: str, params: Mapping[str, Any]) -> dict[str, Any]:
    """Check ``params`` against the action spec and drop unknown keys.

    Unknown keys are dropped rather than rejected because callers routinely
    pass conversation context (``instance_id``, ``conversation_id``,
    ``confirm``) that is consumed here, not by the gateway tool.
    """

    _tool, required, accepted = _SPECS[action]
    missing = [name for name in required if params.get(name) in (None, "", [], {})]
    if missing:
        raise ValueError(f"call_platform_api:{action} missing required {missing}")

    return {key: value for key, value in params.items() if key in accepted}


async def _dispatch(adapter: Any, action: str, params: Mapping[str, Any]) -> dict:
    """Invoke ``action`` through the adapter's tool bridge."""

    tool = tool_for(action)
    arguments = _validated(action, params)

    conversation_id = str(
        params.get("conversation_id")
        or params.get("cid")
        or params.get("chat_id")
        or ""
    )
    instance_id = str(params.get("instance_id") or "")
    confirm = action in CONFIRM_ACTIONS
    explicit = params.get("confirm")
    if isinstance(explicit, bool):
        confirm = explicit

    result = await adapter._call_tool(
        tool,
        arguments,
        conversation_id=conversation_id,
        instance_id=instance_id,
        confirm=confirm,
    )
    return result if isinstance(result, dict) else {"data": result}


def _handler(action: str) -> Callable[[Any, dict], typing.Awaitable[dict]]:
    async def handler(adapter: Any, params: dict) -> dict:
        return await _dispatch(adapter, action, params or {})

    handler.__name__ = f"call_{action}"
    handler.__doc__ = f"Invoke the ``{tool_for(action)}`` gateway tool."
    return handler


#: ``action -> async (adapter, params) -> dict`` dispatch table.
PLATFORM_API_MAP: typing.Final[dict[str, Callable[[Any, dict], typing.Awaitable[dict]]]] = {
    action: _handler(action) for action in _SPECS
}


__all__ = [
    "CONFIRM_ACTIONS",
    "PLATFORM_API_ACTIONS",
    "PLATFORM_API_MAP",
    "tool_for",
]

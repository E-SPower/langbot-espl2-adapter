"""Offline tests for the inactive-field tool bridge (no sockets)."""

from __future__ import annotations

import asyncio
from typing import Any

import pytest

from espl_adapter import protocol, tooling


class FakeConnection:
    """Stands in for an :class:`EsplConnection` without any socket."""

    def __init__(self, *, on_send=None) -> None:
        self.adapter_id = "adapter-1"
        self.instance_id = "instance-1"
        self.logger = None
        self.sent: list[dict[str, Any]] = []
        self._on_send = on_send
        self.tool_bridge = tooling.ToolBridge(self)

    async def send_frame(self, frame: dict[str, Any]) -> None:
        self.sent.append(frame)
        if self._on_send is not None:
            await self._on_send(self, frame)

    def resolve_tool_result(self, call_id: str, result: dict[str, Any]) -> bool:
        return self.tool_bridge.resolve_tool_result(call_id, result)


def test_catalog_has_the_25_documented_tools_split_7_12_6():
    names = tooling.TOOL_NAMES
    assert len(names) == 25
    assert len(set(names)) == 25

    base = {
        "get_product",
        "get_product_list",
        "get_order",
        "get_logistics",
        "ship_order",
        "update_order",
        "get_activity",
    }
    xianyu = {
        "publish_item",
        "update_item",
        "update_item_price",
        "get_category_recommend",
        "get_default_address",
        "upload_media",
        "refresh_token",
        "get_token",
        "login_qrcode",
        "get_conversation_history",
        "create_conversation",
        "send_message",
    }
    taobao = {
        "taobao_get_token",
        "taobao_get_goods_info",
        "taobao_upload_media",
        "taobao_get_conversation_history",
        "taobao_create_conversation",
        "taobao_send_message",
    }

    assert base <= set(names)
    assert xianyu <= set(names)
    assert taobao <= set(names)
    assert base | xianyu | taobao == set(names)


def test_every_definition_has_the_gateway_required_shape():
    for tool in tooling.ESPL_TOOL_DEFINITIONS:
        assert tool["name"]
        assert tool["semantic_id"]
        assert tool["category"] in {
            protocol.TOOL_CATEGORY_QUERY_ONLY,
            protocol.TOOL_CATEGORY_QUERY_ACTION,
        }
        assert isinstance(tool["description"], str) and tool["description"]
        assert tool["enabled"] is True
        assert isinstance(tool["parameters"], list)
        for parameter in tool["parameters"]:
            assert parameter["name"]
            assert parameter["type"] in {
                "string",
                "number",
                "boolean",
                "object",
                "array",
            }


def test_side_effecting_tools_require_confirm_and_taobao_tools_are_tagged():
    for name in ("ship_order", "update_order", "publish_item", "send_message"):
        assert name in tooling.CONFIRM_REQUIRED_TOOLS

    for tool in tooling.ESPL_TOOL_DEFINITIONS:
        if tool["name"].startswith("taobao_"):
            assert tool["platform"] == "taobao"
        if tool["category"] == protocol.TOOL_CATEGORY_QUERY_ACTION:
            assert tool.get("require_confirm") is True


def test_query_only_tools_are_not_marked_for_confirmation():
    query_only = {
        tool["name"]
        for tool in tooling.ESPL_TOOL_DEFINITIONS
        if tool["category"] == "query_only"
    }
    assert query_only
    assert not (query_only & tooling.CONFIRM_REQUIRED_TOOLS)


@pytest.mark.asyncio
async def test_send_catalog_publishes_all_tools_once():
    conn = FakeConnection()
    await conn.tool_bridge.send_catalog()

    assert conn.tool_bridge.catalog_sent is True
    assert len(conn.sent) == 1
    frame = conn.sent[0]
    assert frame["type"] == "tool_catalog"
    assert len(frame["tools"]) == 25
    assert frame["adapter_id"] == "adapter-1"


@pytest.mark.asyncio
async def test_gateway_catalog_is_cached_from_both_spellings():
    conn = FakeConnection()
    bridge = conn.tool_bridge

    assert (
        bridge.remember_gateway_catalog(
            {"type": "tool_catalog", "tools": [{"name": "a"}, {"name": "b"}]}
        )
        == 2
    )
    assert (
        bridge.remember_gateway_catalog(
            {
                "type": "tool_catalog",
                "payload": {
                    "tools": [{"name": "b", "category": "query_action"}, {"name": "c"}]
                },
            }
        )
        == 2
    )

    assert {tool["name"] for tool in bridge.list_gateway_tools()} == {"a", "b", "c"}
    # The later definition for "b" wins.
    assert bridge.get_gateway_tool("b")["category"] == "query_action"
    assert bridge.get_gateway_tool("missing") is None
    assert len(bridge.list_gateway_tools("query_action")) == 1
    assert bridge.remember_gateway_catalog({"tools": "not-a-list"}) == 0


@pytest.mark.asyncio
async def test_call_tool_round_trips_by_call_id():
    async def auto_answer(conn: FakeConnection, frame: dict[str, Any]) -> None:
        if frame["type"] != "tool_call":
            return
        call_id = frame["payload"]["call_id"]
        # Answer on the next loop turn, like a real peer.
        asyncio.get_running_loop().call_soon(
            conn.resolve_tool_result,
            call_id,
            {"call_id": call_id, "success": True, "data": {"order_id": "o1"}},
        )

    conn = FakeConnection(on_send=auto_answer)
    result = await conn.tool_bridge.call_tool(
        "get_order", {"order_id": "o1"}, timeout=2.0
    )

    assert result["success"] is True
    assert result["data"] == {"order_id": "o1"}
    assert len(conn.tool_bridge.pending) == 0

    frame = conn.sent[0]
    assert frame["type"] == "tool_call"
    assert frame["payload"]["instance_id"] == "instance-1"
    assert frame["payload"]["arguments"] == {"order_id": "o1"}
    # get_order is query_only, so no implicit confirmation.
    assert frame["payload"]["confirm"] is False


@pytest.mark.asyncio
async def test_call_tool_sets_confirm_for_side_effecting_tools():
    conn = FakeConnection()
    bridge = conn.tool_bridge
    task = asyncio.ensure_future(
        bridge.call_tool(
            "ship_order", {"order_id": "o1", "tracking_no": "t"}, timeout=2.0
        )
    )
    await asyncio.sleep(0)

    frame = conn.sent[0]
    assert frame["payload"]["confirm"] is True

    bridge.resolve_tool_result(frame["payload"]["call_id"], {"success": True})
    await task


@pytest.mark.asyncio
async def test_call_tool_timeout_raises_and_cleans_pending():
    conn = FakeConnection()

    with pytest.raises(tooling.ToolCallTimeout):
        await conn.tool_bridge.call_tool("get_order", {"order_id": "o1"}, timeout=0.05)

    assert len(conn.tool_bridge.pending) == 0


@pytest.mark.asyncio
async def test_call_tool_failure_can_raise_on_demand():
    async def fail(conn: FakeConnection, frame: dict[str, Any]) -> None:
        if frame["type"] != "tool_call":
            return
        call_id = frame["payload"]["call_id"]
        asyncio.get_running_loop().call_soon(
            conn.resolve_tool_result,
            call_id,
            {
                "call_id": call_id,
                "success": False,
                "error": "nope",
                "error_code": "40406",
            },
        )

    conn = FakeConnection(on_send=fail)

    plain = await conn.tool_bridge.call_tool("get_order", {}, timeout=2.0)
    assert plain["success"] is False

    with pytest.raises(tooling.ToolCallFailed) as excinfo:
        await conn.tool_bridge.call_tool(
            "get_order", {}, timeout=2.0, raise_on_failure=True
        )
    assert excinfo.value.result["error_code"] == "40406"


@pytest.mark.asyncio
async def test_duplicate_call_ids_are_rejected():
    conn = FakeConnection()
    bridge = conn.tool_bridge
    bridge.pending.create("call-1")

    with pytest.raises(tooling.ToolError):
        bridge.pending.create("call-1")


@pytest.mark.asyncio
async def test_fail_pending_fails_every_call():
    conn = FakeConnection()
    bridge = conn.tool_bridge

    tasks = [
        asyncio.ensure_future(bridge.call_tool("get_order", {}, timeout=5.0)),
        asyncio.ensure_future(bridge.call_tool("get_logistics", {}, timeout=5.0)),
    ]
    await asyncio.sleep(0)
    assert len(bridge.pending) == 2

    assert bridge.fail_pending("connection closed") == 2
    assert len(bridge.pending) == 0

    for task in tasks:
        with pytest.raises(tooling.ToolCallAborted):
            await task


@pytest.mark.asyncio
async def test_resolve_tool_result_reports_unknown_and_settles_once():
    conn = FakeConnection()
    bridge = conn.tool_bridge
    future = bridge.pending.create("call-1")

    assert bridge.resolve_tool_result("nope", {}) is False
    assert bridge.resolve_tool_result("call-1", {"success": True}) is True
    await asyncio.sleep(0)
    assert future.result() == {"success": True}
    # Already settled: nothing pending any more.
    assert bridge.resolve_tool_result("call-1", {"success": True}) is False


@pytest.mark.asyncio
async def test_call_tool_requires_a_tool_and_an_instance():
    conn = FakeConnection()
    with pytest.raises(tooling.ToolError):
        await conn.tool_bridge.call_tool("", {})

    conn.instance_id = ""
    with pytest.raises(tooling.ToolError):
        await conn.tool_bridge.call_tool("get_order", {})


@pytest.mark.asyncio
async def test_module_level_call_tool_accepts_an_explicit_connection():
    conn = FakeConnection()
    conn.tool_bridge = None

    task = asyncio.ensure_future(tooling.call_tool(conn, "get_order", timeout=2.0))
    await asyncio.sleep(0)
    conn.resolve_tool_result(conn.sent[0]["payload"]["call_id"], {"success": True})
    await task

    assert isinstance(conn.tool_bridge, tooling.ToolBridge)


@pytest.mark.asyncio
async def test_module_level_call_tool_uses_the_default_connection():
    conn = FakeConnection()
    tooling.set_default_connection(conn)
    try:
        task = asyncio.ensure_future(tooling.call_tool("get_order", {}, timeout=2.0))
        await asyncio.sleep(0)
        conn.resolve_tool_result(conn.sent[0]["payload"]["call_id"], {"success": True})
        assert (await task)["success"] is True
    finally:
        tooling.clear_default_connection(conn)


@pytest.mark.asyncio
async def test_module_level_call_tool_without_a_connection_raises():
    tooling.clear_default_connection()
    with pytest.raises(tooling.ToolError):
        await tooling.call_tool("get_order", {})

    tooling.set_default_connection(FakeConnection())
    try:
        with pytest.raises(tooling.ToolError):
            await tooling.call_tool("", {})
    finally:
        tooling.clear_default_connection()


@pytest.mark.asyncio
async def test_clear_default_connection_only_drops_the_matching_link():
    first, second = FakeConnection(), FakeConnection()
    tooling.set_default_connection(first)
    try:
        tooling.set_default_connection(second)
        tooling.clear_default_connection(first)  # stale close: keeps ``second``
        assert tooling.get_default_connection() is second
        tooling.clear_default_connection(second)
        assert tooling.get_default_connection() is None
    finally:
        tooling.clear_default_connection()

"""Offline tests for the ESPL adapter public API and dispatch surface."""

from __future__ import annotations

import asyncio
from typing import Any

import pytest

from langbot_plugin.api.entities.builtin.platform import entities as platform_entities
from langbot_plugin.api.entities.builtin.platform import events as platform_events
from langbot_plugin.api.entities.builtin.platform import message as platform_message
from langbot_plugin.api.entities.builtin.platform.errors import NotSupportedError

from espl_adapter import platform_api, protocol, tooling
from espl_adapter.adapter import EsplAdapter
from espl_adapter.api_impl import COMMAND_SEND_IMAGE, COMMAND_SEND_TEXT


class FakeLogger:
    """Records LangBot-style async log calls."""

    def __init__(self) -> None:
        self.lines: list[tuple[str, str]] = []

    async def info(self, text: str, **_: Any) -> None:
        self.lines.append(("info", text))

    async def warning(self, text: str, **_: Any) -> None:
        self.lines.append(("warning", text))

    async def error(self, text: str, **_: Any) -> None:
        self.lines.append(("error", text))

    async def debug(self, text: str, **_: Any) -> None:
        self.lines.append(("debug", text))


class FakeConnection:
    """Stands in for :class:`espl_adapter.transport.EsplConnection`."""

    def __init__(self, *, instance_id: str = "instance-1", adapter_id: str = "adapter-1") -> None:
        self.instance_id = instance_id
        self.adapter_id = adapter_id
        self.sent: list[dict[str, Any]] = []

    async def send_frame(self, frame: dict[str, Any]) -> None:
        self.sent.append(dict(frame))

    def resolve_tool_result(self, call_id: str, result: dict[str, Any]) -> bool:
        return False

    async def close(self) -> None:
        return None


class FakeTransport:
    """Minimal transport double: hands out the pre-wired connection."""

    def __init__(self, connections: list[FakeConnection] | None = None) -> None:
        self.connections = list(connections or [])
        self.started = 0
        self.stopped = 0
        self.on_frame: Any = None

    async def start(self) -> None:
        self.started += 1

    async def stop(self) -> None:
        self.stopped += 1

    def first_connection(self) -> FakeConnection | None:
        return self.connections[0] if self.connections else None

    def connection_for(self, instance_id: str = "", adapter_id: str = "") -> FakeConnection | None:
        for connection in self.connections:
            if instance_id and connection.instance_id != instance_id:
                continue
            if adapter_id and connection.adapter_id != adapter_id:
                continue
            return connection
        return None


def make_adapter(
    **config: Any,
) -> tuple[EsplAdapter, FakeConnection, FakeTransport]:
    connection = FakeConnection()
    adapter = EsplAdapter(
        {"host": "127.0.0.1", "port": 8080, "key": "secret", **config}, FakeLogger()
    )
    transport = FakeTransport([connection])
    adapter._transport = transport
    return adapter, connection, transport


def message_source(*, instance_id: str = "instance-1", chat_id: str = "conv-1") -> platform_events.MessageReceivedEvent:
    return platform_events.MessageReceivedEvent(
        message_id="msg-1",
        chat_id=chat_id,
        source_platform_object={"payload": {"instance_id": instance_id}},
    )


# ── configuration validation ───────────────────────────────────────────────


def test_server_config_needs_a_host_and_a_key():
    adapter = EsplAdapter({"host": "0.0.0.0", "port": 9000, "key": "k"}, FakeLogger())

    assert adapter.connection_mode == "server"
    assert adapter.config["port"] == 9000


def test_key_may_be_empty_only_with_allow_empty_key():
    with pytest.raises(ValueError, match="key"):
        EsplAdapter({"host": "127.0.0.1", "port": 8080}, FakeLogger())

    adapter = EsplAdapter(
        {"host": "127.0.0.1", "port": 8080, "allow_empty_key": True}, FakeLogger()
    )
    assert adapter.config["key"] == ""


def test_port_defaults_and_is_validated():
    adapter = EsplAdapter({"key": "k"}, FakeLogger())
    assert adapter.config["port"] == 8080

    for bad in (70000, "abc", True):
        with pytest.raises(ValueError, match="port"):
            EsplAdapter({"port": bad, "key": "k"}, FakeLogger())


def test_port_zero_is_allowed_for_ephemeral_binding():
    assert EsplAdapter({"port": 0, "key": "k"}, FakeLogger()).config["port"] == 0


def test_client_mode_requires_a_target_and_rejects_unknown_modes():
    with pytest.raises(ValueError, match="host"):
        EsplAdapter({"connection_mode": "client", "key": "k"}, FakeLogger())

    adapter = EsplAdapter(
        {"connection_mode": "client", "host": "gw.local", "key": "k"}, FakeLogger()
    )
    assert adapter.connection_mode == "client"

    with pytest.raises(ValueError, match="connection_mode"):
        EsplAdapter({"connection_mode": "peer", "key": "k"}, FakeLogger())


def test_non_mapping_config_is_rejected():
    with pytest.raises(ValueError, match="mapping"):
        EsplAdapter(["nope"], FakeLogger())  # type: ignore[arg-type]


# ── capability declaration ─────────────────────────────────────────────────


def test_supported_events_cover_messages_and_every_commerce_event():
    adapter, _, _ = make_adapter()
    events = adapter.get_supported_events()

    assert "message.received" in events
    assert "platform.specific" in events
    assert set(protocol._ECOMMERCE_EVENTS) <= set(events)


def test_supported_apis_do_not_advertise_unimplemented_calls():
    adapter, _, _ = make_adapter()
    apis = adapter.get_supported_apis()

    assert {"send_message", "reply_message", "reply_message_chunk", "call_platform_api"} <= set(apis)
    assert "edit_message" not in apis


# ── send / reply ───────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_send_message_emits_a_text_frame():
    adapter, connection, _ = make_adapter(instance_id="instance-1")

    result = await adapter.send_message(
        "person", "user-9", platform_message.MessageChain([platform_message.Plain(text="hi")])
    )

    frame = connection.sent[0]
    assert frame["type"] == "message"
    assert frame["payload"]["command_type"] == COMMAND_SEND_TEXT
    assert frame["payload"]["instance_id"] == "instance-1"
    assert frame["payload"]["conversation_id"] == "user-9"
    assert frame["payload"]["message_chain"] == [{"type": "text", "content": {"text": "hi"}}]
    assert frame["payload"]["message_content"] == "hi"
    assert result.raw["command_type"] == COMMAND_SEND_TEXT


@pytest.mark.asyncio
async def test_send_message_uses_the_image_command_for_image_only_chains():
    adapter, connection, _ = make_adapter()

    await adapter.send_message(
        "person",
        "user-9",
        platform_message.MessageChain([platform_message.Image(url="https://i/1.png")]),
    )

    payload = connection.sent[0]["payload"]
    assert payload["command_type"] == COMMAND_SEND_IMAGE
    assert payload["image_url"] == "https://i/1.png"


@pytest.mark.asyncio
async def test_send_message_never_ships_source_or_quote_elements():
    adapter, connection, _ = make_adapter()
    chain = platform_message.MessageChain(
        [
            platform_message.Source(id="m1", time=__import__("datetime").datetime.now()),
            platform_message.Plain(text="hi"),
        ]
    )

    await adapter.send_message("person", "user-9", chain)

    assert [element["type"] for element in connection.sent[0]["payload"]["message_chain"]] == ["text"]


@pytest.mark.asyncio
async def test_send_message_falls_back_to_the_only_live_connection():
    adapter, connection, _ = make_adapter()

    await adapter.send_message(
        "person", "user-9", platform_message.MessageChain([platform_message.Plain(text="x")])
    )

    assert connection.sent[0]["payload"]["instance_id"] == "instance-1"


@pytest.mark.asyncio
async def test_send_message_without_a_connection_raises():
    adapter = EsplAdapter({"key": "k"}, FakeLogger())
    adapter._transport = FakeTransport([])

    with pytest.raises(NotSupportedError, match="no_live_connection"):
        await adapter.send_message(
            "person", "u", platform_message.MessageChain([platform_message.Plain(text="x")])
        )


@pytest.mark.asyncio
async def test_reply_message_targets_the_source_conversation():
    adapter, connection, _ = make_adapter()

    await adapter.reply_message(
        message_source(chat_id="conv-7"),
        platform_message.MessageChain([platform_message.Plain(text="hi")]),
    )

    payload = connection.sent[0]["payload"]
    assert payload["conversation_id"] == "conv-7"
    assert payload["target_id"] == "conv-7"
    assert "reply_to" not in payload


@pytest.mark.asyncio
async def test_reply_message_with_quote_origin_sets_reply_to():
    adapter, connection, _ = make_adapter()

    await adapter.reply_message(
        message_source(),
        platform_message.MessageChain([platform_message.Plain(text="hi")]),
        quote_origin=True,
    )

    assert connection.sent[0]["payload"]["reply_to"] == "msg-1"


@pytest.mark.asyncio
async def test_reply_message_derives_the_instance_from_the_source():
    other = FakeConnection(instance_id="instance-2", adapter_id="adapter-2")
    adapter = EsplAdapter({"host": "127.0.0.1", "port": 8080, "key": "k"}, FakeLogger())
    adapter._transport = FakeTransport([FakeConnection(), other])

    await adapter.reply_message(
        message_source(instance_id="instance-2"),
        platform_message.MessageChain([platform_message.Plain(text="hi")]),
    )

    assert other.sent[0]["payload"]["instance_id"] == "instance-2"


# ── chunked replies ────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_reply_chunk_sends_visible_content_with_sequence_metadata():
    adapter, connection, _ = make_adapter()

    result = await adapter.reply_message_chunk(
        message_source(),
        {"msg_sequence": 3},
        platform_message.MessageChain([platform_message.Plain(text="part")]),
        is_final=True,
    )

    payload = connection.sent[0]["payload"]
    assert payload["msg_sequence"] == 3
    assert payload["is_final"] is True
    assert result is not None


@pytest.mark.asyncio
async def test_reply_chunk_skips_empty_intermediate_chunks():
    adapter, connection, _ = make_adapter()

    assert await adapter.reply_message_chunk(message_source(), {}, platform_message.MessageChain([])) is None
    assert (
        await adapter.reply_message_chunk(
            message_source(),
            {},
            platform_message.MessageChain(
                [platform_message.Source(id="m1", time=__import__("datetime").datetime.now())]
            ),
        )
        is None
    )
    assert connection.sent == []


@pytest.mark.asyncio
async def test_reply_chunk_without_bot_message_still_sends():
    adapter, connection, _ = make_adapter()

    await adapter.reply_message_chunk(
        message_source(),
        {},
        platform_message.MessageChain([platform_message.Plain(text="x")]),
    )

    assert len(connection.sent) == 1


# ── capability probes ──────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_is_muted_and_stream_support_are_explicit_false():
    adapter, _, _ = make_adapter()

    assert await adapter.is_muted(1) is False
    assert await adapter.is_stream_output_supported() is False


# ── unimplemented APIs ─────────────────────────────────────────────────────


@pytest.mark.parametrize(
    ("method", "args"),
    [
        ("edit_message", ("group", "g", "m", platform_message.MessageChain([]))),
        ("delete_message", ("group", "g", "m")),
        ("get_message", ("group", "g", "m")),
        ("get_group_info", ("g",)),
        ("get_group_list", ()),
        ("get_group_member_list", ("g",)),
        ("get_group_member_info", ("g", "u")),
        ("set_group_name", ("g", "n")),
        ("mute_member", ("g", "u")),
        ("unmute_member", ("g", "u")),
        ("kick_member", ("g", "u")),
        ("leave_group", ("g",)),
        ("get_user_info", ("u",)),
        ("get_friend_list", ()),
        ("approve_friend_request", ("r",)),
        ("approve_group_invite", ("r",)),
        ("upload_file", (b"x", "f.txt")),
        ("get_file_url", ("f",)),
    ],
)
@pytest.mark.asyncio
async def test_unimplemented_apis_raise_not_supported(method: str, args: tuple):
    adapter, _, _ = make_adapter()

    with pytest.raises(NotSupportedError) as caught:
        await getattr(adapter, method)(*args)

    assert caught.value.api_name in method


# ── dispatch ───────────────────────────────────────────────────────────────


def _inbound(event_type: str = protocol.EVENT_MESSAGE_RECEIVED) -> dict:
    return protocol.build_envelope(
        event_type,
        {
            "id": "m1",
            "conversation_id": "conv-1",
            "sender": {"id": "u1"},
            "message_chain": [{"type": "text", "content": {"text": "hi"}}],
        },
        instance_id="instance-1",
    )


@pytest.mark.asyncio
async def test_dispatch_delivers_to_the_eba_listener():
    adapter, connection, _ = make_adapter()
    received: list[platform_events.EBAEvent] = []
    adapter.register_listener(platform_events.MessageReceivedEvent, lambda e, a: received.append(e))

    await adapter._dispatch(connection, _inbound())

    assert len(received) == 1
    assert received[0].message_chain.root[1].text == "hi"


@pytest.mark.asyncio
async def test_dispatch_also_calls_the_legacy_listener():
    adapter, connection, _ = make_adapter()
    legacy: list[platform_events.Event] = []
    adapter.register_listener(platform_events.FriendMessage, lambda e, a: legacy.append(e))

    await adapter._dispatch(connection, _inbound())
    await asyncio.sleep(0)

    assert isinstance(legacy[0], platform_events.FriendMessage)


@pytest.mark.asyncio
async def test_dispatch_routes_commerce_events_to_platform_listeners():
    adapter, connection, _ = make_adapter()
    received: list[platform_events.PlatformSpecificEvent] = []
    adapter.register_listener(platform_events.PlatformSpecificEvent, lambda e, a: received.append(e))

    await adapter._dispatch(connection, _inbound(protocol.EVENT_ORDER_PAID))

    assert received[0].action == "paid"


@pytest.mark.asyncio
async def test_dispatch_prefers_the_most_specific_listener():
    adapter, connection, _ = make_adapter()
    calls: list[str] = []
    adapter.register_listener(platform_events.EBAEvent, lambda e, a: calls.append("eba"))
    adapter.register_listener(
        platform_events.MessageReceivedEvent, lambda e, a: calls.append("message")
    )

    await adapter._dispatch(connection, _inbound())

    assert calls == ["message"]


@pytest.mark.asyncio
async def test_dispatch_awaits_async_listeners():
    adapter, connection, _ = make_adapter()
    seen: list[str] = []

    async def listener(event, _adapter):
        await asyncio.sleep(0)
        seen.append(event.type)

    adapter.register_listener(platform_events.MessageReceivedEvent, listener)
    await adapter._dispatch(connection, _inbound())

    assert seen == ["message.received"]


@pytest.mark.asyncio
async def test_dispatch_ignores_control_frames_and_bad_envelopes():
    adapter, connection, _ = make_adapter()
    received: list[Any] = []
    adapter.register_listener(platform_events.Event, lambda e, a: received.append(e))

    await adapter._dispatch(connection, {"type": "connected"})
    await adapter._dispatch(connection, {"protocol_version": "v3", "event_type": "order.paid", "payload": "bad"})
    await adapter._dispatch(connection, _inbound("unknown.event"))

    assert received == []


@pytest.mark.asyncio
async def test_dispatch_fills_a_missing_instance_id_from_the_connection():
    adapter, connection, _ = make_adapter()
    received: list[platform_events.PlatformSpecificEvent] = []
    adapter.register_listener(platform_events.PlatformSpecificEvent, lambda e, a: received.append(e))
    envelope = _inbound(protocol.EVENT_ORDER_PAID)
    del envelope["payload"]["instance_id"]

    await adapter._dispatch(connection, envelope)

    assert received[0].data["instance_id"] == "instance-1"


def test_register_and_unregister_listener():
    adapter, _, _ = make_adapter()
    callback = lambda e, a: None  # noqa: E731

    adapter.register_listener(platform_events.MessageReceivedEvent, callback)
    assert adapter.listeners[platform_events.MessageReceivedEvent] is callback

    adapter.unregister_listener(platform_events.MessageReceivedEvent, lambda e, a: None)
    assert platform_events.MessageReceivedEvent in adapter.listeners

    adapter.unregister_listener(platform_events.MessageReceivedEvent, callback)
    assert platform_events.MessageReceivedEvent not in adapter.listeners


@pytest.mark.asyncio
async def test_kill_stops_the_transport_and_clears_listeners():
    adapter, _, transport = make_adapter()
    adapter.register_listener(platform_events.Event, lambda e, a: None)

    assert await adapter.kill() is True
    assert transport.stopped == 1
    assert adapter.listeners == {}


# ── platform API map ───────────────────────────────────────────────────────


def test_platform_api_map_covers_the_documented_tools():
    actions = set(platform_api.PLATFORM_API_MAP)

    for action in ("get_product", "get_order", "get_logistics", "ship_order", "publish_item"):
        assert action in actions
    assert actions <= set(tooling.TOOL_NAMES)


def test_every_platform_api_action_is_a_real_tool():
    for action, tool in zip(platform_api.PLATFORM_API_MAP, platform_api.PLATFORM_API_MAP):
        assert platform_api.tool_for(action) in tooling.TOOL_NAMES


def test_state_changing_actions_require_confirm():
    assert "ship_order" in platform_api.CONFIRM_ACTIONS
    assert "get_product" not in platform_api.CONFIRM_ACTIONS


@pytest.mark.asyncio
async def test_call_platform_api_dispatches_through_the_tool_bridge(monkeypatch):
    adapter, connection, _ = make_adapter()
    calls: list[dict[str, Any]] = []

    async def fake_call_tool(conn, tool, arguments=None, **kwargs):
        calls.append({"conn": conn, "tool": tool, "arguments": arguments, **kwargs})
        return {"item_id": "i1"}

    monkeypatch.setattr(tooling, "call_tool", fake_call_tool)

    result = await adapter.call_platform_api("get_product", {"item_id": "i1"})

    assert result == {"item_id": "i1"}
    assert calls[0]["conn"] is connection
    assert calls[0]["tool"] == "get_product"
    assert calls[0]["arguments"] == {"item_id": "i1"}
    assert calls[0]["confirm"] is False


@pytest.mark.asyncio
async def test_state_changing_action_passes_confirm_true(monkeypatch):
    adapter, _, _ = make_adapter()
    captured: dict[str, Any] = {}

    async def fake_call_tool(conn, tool, arguments=None, **kwargs):
        captured.update(kwargs)
        return {}

    monkeypatch.setattr(tooling, "call_tool", fake_call_tool)

    await adapter.call_platform_api("ship_order", {"order_id": "o1", "tracking_no": "SF1"})

    assert captured["confirm"] is True


@pytest.mark.asyncio
async def test_call_platform_api_rejects_unknown_actions():
    adapter, _, _ = make_adapter()

    with pytest.raises(NotSupportedError, match="not_a_tool"):
        await adapter.call_platform_api("not_a_tool", {})


@pytest.mark.asyncio
async def test_call_platform_api_enforces_required_parameters():
    adapter, _, _ = make_adapter()

    with pytest.raises(ValueError, match="order_id"):
        await adapter.call_platform_api("get_order", {})


@pytest.mark.asyncio
async def test_call_platform_api_drops_unknown_parameter_names(monkeypatch):
    adapter, _, _ = make_adapter()
    captured: dict[str, Any] = {}

    async def fake_call_tool(conn, tool, arguments=None, **kwargs):
        captured["arguments"] = arguments
        return {}

    monkeypatch.setattr(tooling, "call_tool", fake_call_tool)

    await adapter.call_platform_api("get_order", {"order_id": "o1", "bogus": 1})

    assert captured["arguments"] == {"order_id": "o1"}


@pytest.mark.asyncio
async def test_call_platform_api_needs_a_live_connection():
    adapter = EsplAdapter({"key": "k"}, FakeLogger())
    adapter._transport = FakeTransport([])

    with pytest.raises(NotSupportedError, match="no_live_connection"):
        await adapter.call_platform_api("get_order", {"order_id": "o1"})


@pytest.mark.asyncio
async def test_call_platform_api_forwards_conversation_context(monkeypatch):
    adapter, _, _ = make_adapter()
    captured: dict[str, Any] = {}

    async def fake_call_tool(conn, tool, arguments=None, **kwargs):
        captured.update(kwargs)
        return {}

    monkeypatch.setattr(tooling, "call_tool", fake_call_tool)

    await adapter.call_platform_api("get_order", {"order_id": "o1", "cid": "cid-9"})

    assert captured["conversation_id"] == "cid-9"


# ── self-message filtering ─────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_dispatch_filters_the_bot_own_message():
    adapter, connection, _ = make_adapter()
    adapter.bot_account_id = "u1"
    received: list[Any] = []
    adapter.register_listener(platform_events.MessageReceivedEvent, lambda e, a: received.append(e))

    await adapter._dispatch(connection, _inbound())

    assert received == []


@pytest.mark.asyncio
async def test_dispatch_keeps_other_senders():
    adapter, connection, _ = make_adapter()
    adapter.bot_account_id = "someone-else"
    received: list[Any] = []
    adapter.register_listener(platform_events.MessageReceivedEvent, lambda e, a: received.append(e))

    await adapter._dispatch(connection, _inbound())

    assert len(received) == 1


@pytest.mark.asyncio
async def test_dispatch_does_not_filter_lifecycle_events_from_the_bot():
    adapter, connection, _ = make_adapter()
    adapter.bot_account_id = "u1"
    received: list[Any] = []
    adapter.register_listener(platform_events.PlatformSpecificEvent, lambda e, a: received.append(e))

    await adapter._dispatch(connection, _inbound(protocol.EVENT_ORDER_PAID))

    assert len(received) == 1


@pytest.mark.asyncio
async def test_reply_message_without_a_conversation_raises():
    adapter, _, _ = make_adapter()

    with pytest.raises(NotSupportedError, match="missing_target"):
        await adapter.reply_message(
            platform_events.MessageReceivedEvent(message_id="m1"),
            platform_message.MessageChain([platform_message.Plain(text="x")]),
        )


def test_supported_events_declare_every_converter_target():
    adapter, _, _ = make_adapter()
    events = set(adapter.get_supported_events())

    # Every event the converter maps must be declared, else the manifest lies.
    assert set(protocol._ECOMMERCE_EVENTS) <= events
    assert set(protocol.MESSAGE_EVENTS) <= events
    assert events <= set(protocol.MESSAGE_EVENTS) | set(protocol._ECOMMERCE_EVENTS) | {"platform.specific"}


# ── map / catalog alignment ────────────────────────────────────────────────


def test_every_action_argument_matches_the_tool_definition():
    """``PLATFORM_API_MAP`` must speak exactly the gateway's parameter names."""

    definitions = {
        tool["name"]: tool.get("parameters", [])
        for tool in tooling.ESPL_TOOL_DEFINITIONS
    }

    for action in platform_api.PLATFORM_API_MAP:
        tool = platform_api.tool_for(action)
        declared = {param["name"] for param in definitions[tool]}
        declared_required = {
            param["name"] for param in definitions[tool] if param.get("required")
        }
        spec_tool, required, accepted = platform_api._SPECS[action]

        assert spec_tool == tool
        assert accepted <= declared, (action, sorted(accepted - declared))
        assert set(required) == declared_required, action


def test_every_action_is_listed_in_the_action_tuple():
    assert set(platform_api.PLATFORM_API_ACTIONS) == set(platform_api.PLATFORM_API_MAP)

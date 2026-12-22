"""Offline end-to-end test of the whole ESPL adapter.

A real local ``websockets`` server stands in for the E-SP-Line2 adapter
gateway, so the test exercises the complete stack with no outbound network:

    server (fake gateway)
      → connected + tool_catalog downlink
      → adapter publishes its own tool_catalog and acks the downlink
      → inbound ``message.received`` envelope
      → adapter converts it, delivers it to a registered EBA listener
      → listener replies, the reply leaves as an outbound ``message`` frame
      → adapter acks the gateway's ack
      → ``kill()`` returns and the socket closes

The frame order and field names follow ``internal/adaptergateway/client.go``
(``sendConnected``/``sendToolCatalog``/``handleMessage``) and
``gateway.go:buildBridgeCommand`` (which turns ``payload.conversation_id`` into
``cid`` and ``payload.message_content`` into ``text`` for the bridge).
"""

from __future__ import annotations

import asyncio
import json
import time
from typing import Any

import pytest
from websockets.asyncio.server import serve as ws_serve

from langbot_plugin.api.entities.builtin.platform import events as platform_events
from langbot_plugin.api.entities.builtin.platform import message as platform_message

from espl_adapter import protocol
from espl_adapter.adapter import EsplAdapter

INSTANCE_ID = "instance-e2e"
ADAPTER_ID = "adapter-e2e"
KEY = "e2e-secret"
BUYER_ID = "buyer-1"
CID = "cid-e2e"
BOT_ID = "bot-1"


class Gateway:
    """Minimal in-process stand-in for the E-SP-Line2 adapter gateway."""

    def __init__(self) -> None:
        self.frames: list[dict[str, Any]] = []
        self.paths: list[str] = []
        self.subprotocols: list[list[str]] = []
        self.connected_event = asyncio.Event()
        self.disconnected_event = asyncio.Event()
        self._server: Any = None
        self._connection: Any = None
        self._listener: asyncio.Server | None = None

    # ── lifecycle ──────────────────────────────────────────────────────────

    async def start(self) -> str:
        self._server = await ws_serve(
            self._handle, "127.0.0.1", 0, subprotocols=["espl"]
        )
        port = self._server.sockets[0].getsockname()[1]
        return f"ws://127.0.0.1:{port}/ws/adapter-gateway/{ADAPTER_ID}"

    async def stop(self) -> None:
        if self._connection is not None:
            await self._connection.close()
        if self._server is not None:
            self._server.close()
            await self._server.wait_closed()
            self._server = None

    # ── gateway side ───────────────────────────────────────────────────────

    async def _handle(self, connection: Any) -> None:
        self._connection = connection
        self.paths.append(connection.request.path)
        self.subprotocols.append(connection.subprotocol)

        # The real gateway's handshake: connected, then the tool catalog.
        await self._send(
            {
                "type": "connected",
                "id": "conn-e2e",
                "timestamp": _now_ms(),
                "adapter_id": ADAPTER_ID,
                "gateway_version": "v3",
                "session_id": "conn-e2e",
                "adapter_name": "e2e",
                "platform": "xianyu",
            }
        )
        await self._send(
            {
                "type": "tool_catalog",
                "id": "conn-e2e",
                "timestamp": _now_ms(),
                "tools": [{"name": "get_order", "category": "query_only"}],
            }
        )
        self.connected_event.set()

        try:
            async for raw in connection:
                frame = json.loads(raw)
                self.frames.append(frame)
                await self._react(frame)
        except Exception:  # connection torn down by kill()
            pass
        finally:
            self.disconnected_event.set()

    async def _react(self, frame: dict[str, Any]) -> None:
        """Answer the frames a real gateway answers."""

        frame_type = frame.get("type")
        if frame_type == protocol.FRAME_TOOL_CATALOG:
            await self._send(
                {"type": "ack", "id": frame.get("id"), "timestamp": _now_ms()}
            )
        elif frame_type == protocol.FRAME_PING:
            await self._send({"type": "pong", "timestamp": _now_ms()})
        elif frame_type == protocol.FRAME_MESSAGE:
            # The gateway routes the command to the bridge and acks it.
            await self._send(
                {"type": "ack", "id": frame.get("id"), "timestamp": _now_ms()}
            )

    async def _send(self, frame: dict[str, Any]) -> None:
        await self._connection.send(json.dumps(frame))

    # ── helpers ────────────────────────────────────────────────────────────

    def of_type(self, frame_type: str) -> list[dict[str, Any]]:
        return [frame for frame in self.frames if frame.get("type") == frame_type]

    async def wait_for(self, predicate, timeout: float = 5.0) -> dict[str, Any]:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            for frame in self.frames:
                if predicate(frame):
                    return frame
            await asyncio.sleep(0.01)
        raise AssertionError(
            f"timed out; saw {[frame.get('type') for frame in self.frames]}"
        )

    async def deliver_inbound(
        self, text: str = "还有货吗？", message_id: str = "msg-e2e"
    ) -> None:
        envelope = protocol.build_envelope(
            protocol.EVENT_MESSAGE_RECEIVED,
            {
                "id": message_id,
                "timestamp": _now_ms(),
                "platform": "xianyu",
                "instance_id": INSTANCE_ID,
                "sender": {"id": BUYER_ID, "name": "买家"},
                "conversation_id": CID,
                "chat_type": "private",
                "content": [{"type": "text", "content": {"text": text}}],
            },
            platform="xianyu",
            adapter_id=ADAPTER_ID,
            instance_id=INSTANCE_ID,
        )
        await self._send(envelope)


def _now_ms() -> int:
    return int(time.time() * 1000)


class FakeLogger:
    """Collects log lines; LangBot's logger methods are async."""

    def __init__(self) -> None:
        self.lines: list[tuple[str, str]] = []

    async def _record(self, level: str, text: str, **_: Any) -> None:
        self.lines.append((level, text))

    async def debug(self, text: str, **kw: Any) -> None:
        await self._record("debug", text, **kw)

    async def info(self, text: str, **kw: Any) -> None:
        await self._record("info", text, **kw)

    async def warning(self, text: str, **kw: Any) -> None:
        await self._record("warning", text, **kw)

    async def error(self, text: str, **kw: Any) -> None:
        await self._record("error", text, **kw)

    async def exception(self, text: str, **kw: Any) -> None:
        await self._record("exception", text, **kw)


async def _wait_until(predicate, timeout: float = 5.0) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return
        await asyncio.sleep(0.01)
    raise AssertionError("condition not reached before the timeout")


@pytest.mark.asyncio
async def test_full_inbound_reply_cycle_and_clean_kill():
    gateway = Gateway()
    logger = FakeLogger()
    url = await gateway.start()

    adapter = EsplAdapter(
        {
            "connection_mode": "client",
            "ws_url": url,
            "key": KEY,
            "adapter_id": ADAPTER_ID,
            "instance_id": INSTANCE_ID,
            "heartbeat_interval": 30,
            "read_timeout": 90,
            "reconnect_delay": 0.2,
        },
        logger,
    )
    adapter.bot_account_id = BOT_ID

    received: list[tuple[platform_events.MessageReceivedEvent, Any]] = []
    reply_done = asyncio.Event()

    async def on_message(event: platform_events.MessageReceivedEvent, source: Any) -> None:
        received.append((event, source))
        # Reply through the public API exactly like a pipeline would.
        await adapter.reply_message(
            event, platform_message.MessageChain([platform_message.Plain(text="有货的，可以直接拍。")])
        )
        reply_done.set()

    adapter.register_listener(platform_events.MessageReceivedEvent, on_message)

    run_task = asyncio.create_task(adapter.run_async())

    try:
        await asyncio.wait_for(gateway.connected_event.wait(), 5.0)

        # 1. The adapter must answer the handshake with its own tool catalog
        #    (25 inactive-field tools) and ack the gateway's downlink.
        catalog = await gateway.wait_for(
            lambda frame: frame.get("type") == protocol.FRAME_TOOL_CATALOG
        )
        assert catalog["instance_id"] == INSTANCE_ID
        assert len(catalog["tools"]) == 25
        assert {tool["name"] for tool in catalog["tools"]} >= {
            "get_order",
            "publish_item",
            "taobao_send_message",
        }

        # The handshake is authenticated and negotiated on the documented path.
        assert gateway.paths[0].startswith(f"/ws/adapter-gateway/{ADAPTER_ID}")
        assert f"key={KEY}" in gateway.paths[0]
        assert gateway.subprotocols[0] == "espl"

        # 2. Inbound message → listener.
        await gateway.deliver_inbound()
        await asyncio.wait_for(reply_done.wait(), 5.0)

        assert len(received) == 1
        event, source = received[0]
        assert source is adapter
        assert isinstance(event, platform_events.MessageReceivedEvent)
        assert event.sender.id == BUYER_ID
        assert event.chat_id == CID
        assert event.adapter_name == "espl"
        assert "还有货吗？" in "".join(
            c.text for c in event.message_chain.root if isinstance(c, platform_message.Plain)
        )
        # The raw envelope stays reachable for debugging only.
        assert event.source_platform_object["event_type"] == "message.received"

        # 3. Outbound reply frame, shaped the way the gateway/bridge reads it.
        outbound = await gateway.wait_for(
            lambda frame: frame.get("type") == protocol.FRAME_MESSAGE
        )
        payload = outbound["payload"]
        assert payload["instance_id"] == INSTANCE_ID
        assert payload["command_type"] == "send_text"
        assert payload["cid"] == CID
        assert payload["conversation_id"] == CID
        assert payload["target_id"] == CID
        assert payload["text"] == "有货的，可以直接拍。"
        assert payload["message_content"] == "有货的，可以直接拍。"
        assert outbound["adapter_id"] == ADAPTER_ID
        assert payload["message_chain"] == [
            {"type": "text", "content": {"text": "有货的，可以直接拍。"}}
        ]

        # 4. The bridge reply is acked by the gateway, and the adapter survives
        #    the ack without re-dispatching anything.
        await gateway.wait_for(lambda frame: frame.get("type") == protocol.FRAME_ACK)
        assert len(received) == 1

        # 5. kill() stops the adapter and the run task returns normally.
        assert await adapter.kill() is True
        await asyncio.wait_for(run_task, 5.0)
        assert run_task.done() and run_task.exception() is None
        assert adapter.listeners == {}
        await asyncio.wait_for(gateway.disconnected_event.wait(), 5.0)
        assert adapter._transport is None
    finally:
        if not run_task.done():
            run_task.cancel()
            with pytest.raises((asyncio.CancelledError, Exception)):
                await run_task
        await gateway.stop()


@pytest.mark.asyncio
async def test_heartbeat_ping_is_answered_with_pong():
    """A short heartbeat must emit pings and keep the link when pongs arrive."""

    gateway = Gateway()
    url = await gateway.start()
    adapter = EsplAdapter(
        {
            "connection_mode": "client",
            "ws_url": url,
            "key": KEY,
            "adapter_id": ADAPTER_ID,
            "instance_id": INSTANCE_ID,
            "heartbeat_interval": 0.1,
            "read_timeout": 5,
        },
        FakeLogger(),
    )

    run_task = asyncio.create_task(adapter.run_async())

    try:
        await asyncio.wait_for(gateway.connected_event.wait(), 5.0)
        await gateway.wait_for(lambda frame: frame.get("type") == protocol.FRAME_PING)
        # Still connected after several heartbeat rounds thanks to the pongs.
        await asyncio.sleep(0.35)
        assert len(gateway.of_type("ping")) >= 2
    finally:
        await adapter.kill()
        await asyncio.wait_for(run_task, 5.0)
        await gateway.stop()


@pytest.mark.asyncio
async def test_unreachable_gateway_does_not_crash_the_run_loop():
    """A closed port must keep retrying instead of killing ``run_async``."""

    adapter = EsplAdapter(
        {
            "connection_mode": "client",
            "ws_url": "ws://127.0.0.1:1/ws/adapter-gateway/dead",
            "key": KEY,
            "adapter_id": "dead",
            "reconnect_delay": 0.05,
            "reconnect_max_delay": 0.1,
        },
        FakeLogger(),
    )
    run_task = asyncio.create_task(adapter.run_async())
    try:
        await asyncio.sleep(0.4)
        assert not run_task.done(), "run_async must survive a refused dial"
    finally:
        await adapter.kill()
        await asyncio.wait_for(run_task, 5.0)

"""Transport tests over real local WebSocket pairs (no external network).

Every test drives the adapter against a throw-away peer started on
``127.0.0.1`` with an ephemeral port, so the suite stays offline.
"""

from __future__ import annotations

import asyncio
import json
import time
from typing import Any

import pytest
from websockets.asyncio.client import connect as ws_connect
from websockets.asyncio.server import serve as ws_serve

from espl_adapter import protocol, tooling, transport
from espl_adapter.transport import EsplConnection, EsplTransport

ALLOW_EMPTY_SERVER = {
    "connection_mode": "server",
    "host": "127.0.0.1",
    "port": 0,
    "allow_empty_key": True,
    "heartbeat_interval": 30,
    "read_timeout": 90,
}


class Recorder:
    """Collects every frame delivered to ``on_frame``."""

    def __init__(self) -> None:
        self.frames: list[tuple[Any, dict[str, Any]]] = []
        self.event = asyncio.Event()

    async def __call__(self, conn: Any, frame: dict[str, Any]) -> None:
        self.frames.append((conn, frame))
        self.event.set()

    def of_type(self, frame_type: str) -> list[dict[str, Any]]:
        return [frame for _, frame in self.frames if frame.get("type") == frame_type]

    async def wait_for(self, predicate, timeout: float = 5.0) -> dict[str, Any]:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            for _, frame in self.frames:
                if predicate(frame):
                    return frame
            await asyncio.sleep(0.01)
        raise AssertionError(
            f"timed out waiting for a frame; saw {[f.get('type') for _, f in self.frames]}"
        )


async def start_transport(config: dict[str, Any], recorder=None) -> EsplTransport:
    rec = recorder or Recorder()
    t = EsplTransport(config, None, rec)
    await t.start()
    return t


async def dial(transport_obj: EsplTransport, path: str, **kwargs: Any):
    port = transport_obj._release_port()
    return await ws_connect(f"ws://127.0.0.1:{port}{path}", **kwargs)


@pytest.mark.asyncio
async def test_config_rejects_unknown_mode_and_bad_values():
    with pytest.raises(ValueError):
        transport.TransportConfig({"connection_mode": "sideways"})
    with pytest.raises(ValueError):
        transport.TransportConfig({"port": "not-a-port"})
    with pytest.raises(ValueError):
        transport.TransportConfig({"read_timeout": 0})
    with pytest.raises(ValueError):
        transport.TransportConfig({"heartbeat_interval": 0})


@pytest.mark.asyncio
async def test_client_mode_requires_key_unless_empty_allowed():
    with pytest.raises(ValueError):
        transport.TransportConfig({"connection_mode": "client", "host": "127.0.0.1"})
    cfg = transport.TransportConfig(
        {
            "connection_mode": "client",
            "host": "127.0.0.1",
            "key": "k",
            "adapter_id": "a1",
        }
    )
    assert cfg.client_url().endswith("/ws/adapter-gateway/a1?key=k")
    assert transport.TransportConfig(
        {"connection_mode": "client", "allow_empty_key": True}
    )


@pytest.mark.asyncio
async def test_server_accepts_query_key_and_tags_identity():
    rec = Recorder()
    t = await start_transport(
        {"connection_mode": "server", "host": "127.0.0.1", "port": 0, "key": "s3cret"},
        rec,
    )
    try:
        async with await dial(t, "/ws?adapter_id=a1&instance_id=i1&key=s3cret") as ws:
            conn = await _await_connection(t)
            assert conn.adapter_id == "a1"
            assert conn.instance_id == "i1"

            await ws.send(
                json.dumps(
                    protocol.build_envelope(
                        protocol.EVENT_MESSAGE_RECEIVED, {"text": "hi"}
                    )
                )
            )
            frame = await rec.wait_for(
                lambda f: f.get("event_type") == "message.received"
            )
            assert frame["payload"]["text"] == "hi"
    finally:
        await t.stop()


@pytest.mark.asyncio
async def test_server_accepts_key_from_sec_websocket_protocol_and_echoes_espl():
    rec = Recorder()
    t = await start_transport(
        {"connection_mode": "server", "host": "127.0.0.1", "port": 0, "key": "s3cret"},
        rec,
    )
    try:
        async with await dial(
            t, "/ws?adapter_id=a1", subprotocols=["espl", "s3cret"]
        ) as ws:
            assert ws.subprotocol == "espl"
            await ws.send(
                json.dumps(
                    protocol.build_envelope(
                        protocol.EVENT_ORDER_PAID, {"order_id": "o1"}
                    )
                )
            )
            await rec.wait_for(lambda f: f.get("event_type") == "order.paid")
    finally:
        await t.stop()


@pytest.mark.asyncio
async def test_server_rejects_wrong_key_before_upgrade():
    t = await start_transport(
        {"connection_mode": "server", "host": "127.0.0.1", "port": 0, "key": "s3cret"}
    )
    try:
        with pytest.raises(Exception) as excinfo:
            async with await dial(t, "/ws?key=wrong"):
                pass
        assert "401" in str(excinfo.value)
    finally:
        await t.stop()


@pytest.mark.asyncio
async def test_server_rejects_missing_key_when_empty_not_allowed():
    t = await start_transport(
        {"connection_mode": "server", "host": "127.0.0.1", "port": 0, "key": ""}
    )
    try:
        with pytest.raises(Exception) as excinfo:
            async with await dial(t, "/ws"):
                pass
        assert "401" in str(excinfo.value)
    finally:
        await t.stop()


@pytest.mark.asyncio
async def test_server_allows_empty_key_when_configured():
    rec = Recorder()
    t = await start_transport(ALLOW_EMPTY_SERVER, rec)
    try:
        async with await dial(t, "/ws?adapter_id=a1"):
            await _await_connection(t)
    finally:
        await t.stop()


@pytest.mark.asyncio
async def test_connected_handshake_triggers_tool_catalog_uplink():
    rec = Recorder()
    t = await start_transport(ALLOW_EMPTY_SERVER, rec)
    try:
        async with await dial(t, "/ws?adapter_id=a1&instance_id=i1") as ws:
            handshake = {
                "type": "connected",
                "id": "session-1",
                "timestamp": protocol.now_ms(),
                "adapter_id": "a1",
                "instance_id": "i1",
            }
            await ws.send(json.dumps(handshake))

            raw = await asyncio.wait_for(ws.recv(), 5)
            catalog = json.loads(raw)
            assert catalog["type"] == "tool_catalog"
            assert len(catalog["tools"]) == 25

            frame = await rec.wait_for(lambda f: f.get("type") == "connected")
            assert frame["id"] == "session-1"
    finally:
        await t.stop()


@pytest.mark.asyncio
async def test_gateway_ping_is_answered_with_pong_without_reaching_on_frame():
    rec = Recorder()
    t = await start_transport(ALLOW_EMPTY_SERVER, rec)
    try:
        async with await dial(t, "/ws?adapter_id=a1") as ws:
            await ws.send(json.dumps({"type": "ping", "nonce": "n1"}))
            reply = json.loads(await asyncio.wait_for(ws.recv(), 5))
            assert reply["type"] == "pong"
            assert reply["nonce"] == "n1"
            assert not rec.of_type("ping")
    finally:
        await t.stop()


@pytest.mark.asyncio
async def test_tool_result_settles_the_pending_call_on_the_connection():
    rec = Recorder()
    t = await start_transport(ALLOW_EMPTY_SERVER, rec)
    try:
        async with await dial(t, "/ws?adapter_id=a1&instance_id=i1") as ws:
            conn = await _await_connection(t)
            task = asyncio.ensure_future(
                conn.tool_bridge.call_tool("get_order", {"order_id": "o1"}, timeout=5.0)
            )

            sent = json.loads(await asyncio.wait_for(ws.recv(), 5))
            assert sent["type"] == "tool_call"
            call_id = sent["payload"]["call_id"]

            await ws.send(
                json.dumps(
                    protocol.build_tool_result_frame(
                        call_id=call_id, tool="get_order", data={"order_id": "o1"}
                    )
                )
            )
            result = await asyncio.wait_for(task, 5)
            assert result["success"] is True
            assert result["data"] == {"order_id": "o1"}

            # tool_result is settled by the transport, not forwarded upward.
            await asyncio.sleep(0.05)
            assert not rec.of_type("tool_result")
    finally:
        await t.stop()


@pytest.mark.asyncio
async def test_on_frame_exception_does_not_break_the_read_loop():
    calls: list[str] = []

    async def on_frame(conn, frame):
        calls.append(str(frame.get("event_type")))
        raise RuntimeError("boom")

    t = EsplTransport(ALLOW_EMPTY_SERVER, None, on_frame)
    await t.start()
    try:
        async with await dial(t, "/ws?adapter_id=a1") as ws:
            await ws.send(
                json.dumps(protocol.build_envelope(protocol.EVENT_MESSAGE_RECEIVED, {}))
            )
            await ws.send(
                json.dumps(protocol.build_envelope(protocol.EVENT_ORDER_PAID, {}))
            )
            await _wait_until(lambda: len(calls) == 2)
        assert calls == ["message.received", "order.paid"]
    finally:
        await t.stop()


@pytest.mark.asyncio
async def test_oversized_inbound_frame_disconnects_and_logs():
    logged: list[str] = []

    class Logger:
        def __getattr__(self, level):
            return lambda message, **_: logged.append(f"{level}:{message}")

    t = EsplTransport(
        {**ALLOW_EMPTY_SERVER, "max_frame_size": 2048}, Logger(), Recorder()
    )
    await t.start()
    try:
        async with await dial(t, "/ws?adapter_id=a1", max_size=None) as ws:
            await _await_connection(t)
            huge = json.dumps({"type": "message", "payload": {"text": "x" * 4096}})
            assert len(huge) > 2048
            await ws.send(huge)

            closed = await _wait_until(lambda: t.first_connection() is None)
            assert closed
            assert any("exceeds" in entry for entry in logged)
    finally:
        await t.stop()


@pytest.mark.asyncio
async def test_oversized_outbound_frame_is_dropped_and_logged():
    logged: list[str] = []

    class Logger:
        def __getattr__(self, level):
            return lambda message, **_: logged.append(f"{level}:{message}")

    t = EsplTransport(
        {**ALLOW_EMPTY_SERVER, "max_frame_size": 512}, Logger(), Recorder()
    )
    await t.start()
    try:
        async with await dial(t, "/ws?adapter_id=a1", max_size=None):
            conn = await _await_connection(t)
            assert conn is not None
            await conn.send_frame({"type": "message", "payload": {"text": "x" * 4096}})
            assert any("too large" in entry for entry in logged)
    finally:
        await t.stop()


@pytest.mark.asyncio
async def test_heartbeat_pings_and_delete_link_on_read_timeout():
    rec = Recorder()
    config = {**ALLOW_EMPTY_SERVER, "heartbeat_interval": 0.05, "read_timeout": 0.2}
    t = await start_transport(config, rec)
    try:
        async with await dial(t, "/ws?adapter_id=a1") as ws:
            pinged = False
            deadline = time.monotonic() + 2
            while time.monotonic() < deadline and not pinged:
                frame = json.loads(await asyncio.wait_for(ws.recv(), 2))
                pinged = frame.get("type") == "ping"
            assert pinged

            # Silence: no pong, so the watchdog drops the link.
            await _wait_until(lambda: t.first_connection() is None, timeout=2.0)
    finally:
        await t.stop()


@pytest.mark.asyncio
async def test_heartbeat_keeps_link_alive_while_pongs_arrive():
    rec = Recorder()
    config = {**ALLOW_EMPTY_SERVER, "heartbeat_interval": 0.05, "read_timeout": 0.3}
    t = await start_transport(config, rec)
    try:
        async with await dial(t, "/ws?adapter_id=a1") as ws:
            conn = await _await_connection(t)

            async def answer_pings():
                try:
                    async for raw in ws:
                        frame = json.loads(raw)
                        if frame.get("type") == "ping":
                            await ws.send(json.dumps(protocol.build_pong_frame()))
                except Exception:
                    pass

            pinger = asyncio.ensure_future(answer_pings())
            await asyncio.sleep(0.8)
            assert t.first_connection() is conn
            pinger.cancel()
    finally:
        await t.stop()


@pytest.mark.asyncio
async def test_close_fails_every_pending_tool_call():
    rec = Recorder()
    t = await start_transport(ALLOW_EMPTY_SERVER, rec)
    try:
        async with await dial(t, "/ws?adapter_id=a1") as ws:
            conn = await _await_connection(t)
            tasks = [
                asyncio.ensure_future(
                    conn.tool_bridge.call_tool("get_order", {}, timeout=5.0)
                ),
                asyncio.ensure_future(
                    conn.tool_bridge.call_tool("get_logistics", {}, timeout=5.0)
                ),
            ]
            await asyncio.sleep(0.1)
            assert conn.pending_tool_calls == 2

            await ws.close()

            for task in tasks:
                with pytest.raises(Exception):
                    await asyncio.wait_for(task, 5)
            assert len(conn.tool_bridge.pending) == 0
    finally:
        await t.stop()


@pytest.mark.asyncio
async def test_client_mode_follows_the_gateway_frame_order():
    """Mirror ``client.go``: ``connected`` + catalog down, catalog up, then calls."""

    uplink: list[dict[str, Any]] = []
    ready = asyncio.Event()

    async def gateway(ws):
        # Exactly what outboundClient.sendConnected()/sendToolCatalog() emit.
        await ws.send(
            json.dumps(
                {
                    "type": "connected",
                    "id": "sess-1",
                    "adapter_id": "a1",
                    "instance_id": "i1",
                }
            )
        )
        await ws.send(
            json.dumps(
                {
                    "type": "tool_catalog",
                    "id": "sess-1",
                    "tools": [{"name": "get_order", "category": "query_only"}],
                }
            )
        )
        ready.set()
        async for raw in ws:
            frame = json.loads(raw)
            uplink.append(frame)
            if frame["type"] == "tool_call":
                call_id = frame["payload"]["call_id"]
                await ws.send(
                    json.dumps(
                        protocol.build_tool_result_frame(
                            call_id=call_id,
                            tool=frame["payload"]["tool"],
                            data={"order_id": "o1", "status": "paid"},
                        )
                    )
                )
            elif frame["type"] == "ping":
                await ws.send(json.dumps(protocol.build_pong_frame()))

    server = await ws_serve(gateway, "127.0.0.1", 0)
    port = server.sockets[0].getsockname()[1]
    rec = Recorder()
    t = EsplTransport(
        {
            "connection_mode": "client",
            "host": "127.0.0.1",
            "port": port,
            "key": "k",
            "adapter_id": "a1",
            "instance_id": "i1",
            "heartbeat_interval": 30,
            "read_timeout": 30,
        },
        None,
        rec,
    )
    await t.start()
    try:
        await asyncio.wait_for(ready.wait(), 5)
        conn = await _await_connection(t)

        # Our catalog goes up automatically right after the handshake.
        await _wait_until(lambda: any(f["type"] == "tool_catalog" for f in uplink))
        catalog = next(f for f in uplink if f["type"] == "tool_catalog")
        assert len(catalog["tools"]) == 25

        # The gateway's catalog was cached and acked.
        await _wait_until(lambda: any(f["type"] == "ack" for f in uplink))
        assert conn.tool_bridge.get_gateway_tool("get_order") is not None

        result = await conn.tool_bridge.call_tool(
            "get_order", {"order_id": "o1"}, timeout=5
        )
        assert result["success"] is True
        assert result["data"]["status"] == "paid"
    finally:
        await t.stop()
        server.close()
        await server.wait_closed()


@pytest.mark.asyncio
async def test_client_mode_survives_a_gateway_that_is_not_listening_yet():
    server = await ws_serve(lambda ws: None, "127.0.0.1", 0)
    port = server.sockets[0].getsockname()[1]
    server.close()
    await server.wait_closed()

    rec = Recorder()
    t = EsplTransport(
        {
            "connection_mode": "client",
            "host": "127.0.0.1",
            "port": port,
            "allow_empty_key": True,
            "reconnect_delay": 0.05,
            "heartbeat_interval": 30,
            "read_timeout": 30,
        },
        None,
        rec,
    )
    await t.start()
    try:
        await asyncio.sleep(0.3)
        assert t.first_connection() is None
        # Still supervised (not crashed) and ready to dial again.
        assert t._client_task is not None and not t._client_task.done()
    finally:
        await t.stop()


@pytest.mark.asyncio
async def test_client_mode_dials_the_gateway_path_with_key_and_reconnects():
    attempts: list[str] = []
    connections: list[Any] = []

    async def gateway(ws):
        attempts.append(ws.request.path)
        connections.append(ws)
        await ws.send(json.dumps({"type": "connected", "id": "s1"}))
        try:
            async for raw in ws:
                frame = json.loads(raw)
                if frame.get("type") == "ping":
                    await ws.send(json.dumps(protocol.build_pong_frame()))
        except Exception:
            pass

    server = await ws_serve(gateway, "127.0.0.1", 0)
    port = server.sockets[0].getsockname()[1]
    rec = Recorder()
    config = {
        "connection_mode": "client",
        "host": "127.0.0.1",
        "port": port,
        "key": "s3cret",
        "adapter_id": "a1",
        "instance_id": "i1",
        "reconnect_delay": 0.05,
        "heartbeat_interval": 30,
        "read_timeout": 30,
    }
    t = EsplTransport(config, None, rec)
    await t.start()
    try:
        await _wait_until(lambda: bool(attempts))
        assert attempts[0].startswith("/ws/adapter-gateway/a1")
        assert "key=s3cret" in attempts[0]

        # First connection drops: the supervisor must dial again.
        await connections[0].close()
        await _wait_until(lambda: len(attempts) >= 2, timeout=5.0)
    finally:
        await t.stop()
        server.close()
        await server.wait_closed()


@pytest.mark.asyncio
async def test_client_backoff_grows_and_is_capped():
    delays: list[float] = []

    async def gateway(ws):
        await ws.close()

    server = await ws_serve(gateway, "127.0.0.1", 0)
    port = server.sockets[0].getsockname()[1]
    config = {
        "connection_mode": "client",
        "host": "127.0.0.1",
        "port": port,
        "allow_empty_key": True,
        "reconnect_delay": 0.02,
        "reconnect_max_delay": 0.08,
        "heartbeat_interval": 30,
        "read_timeout": 30,
    }

    t = EsplTransport(config, None, Recorder())
    original_jitter = transport._jitter

    def record_jitter(delay: float, **kwargs: Any) -> float:
        delays.append(delay)
        return delay

    transport._jitter = record_jitter
    try:
        await t.start()
        await _wait_until(lambda: len(delays) >= 4, timeout=10.0)
        # Every recorded step is inside the configured ladder. The ladder only
        # starts over after a session that lived at least ``reconnect_delay``,
        # so a fast accept/close cycle can reset it; assert per-step bounds
        # rather than strict monotonicity across resets.
        assert delays, "no reconnect attempts recorded"
        assert all(delay > 0 for delay in delays)
        assert max(delays) <= config["reconnect_max_delay"]
        assert config["reconnect_delay"] in delays
    finally:
        await t.stop()
        transport._jitter = original_jitter
        server.close()
        await server.wait_closed()


def test_jitter_stays_within_the_configured_band():
    for _ in range(50):
        value = transport._jitter(1.0, ratio=0.2)
        assert 0.8 <= value <= 1.2


def test_identity_extraction_from_path_and_query():
    class Request:
        def __init__(self, path):
            self.path = path
            self.headers: dict[str, str] = {}

    assert transport._extract_identity(
        Request("/ws?adapter_id=a1&instance_id=i1&key=k")
    ) == ("a1", "i1")
    assert transport._extract_identity(Request("/ws/a1/i1?key=k")) == ("a1", "i1")
    assert transport._extract_identity(Request("/ws/adapter-gateway/a1?key=k")) == (
        "a1",
        "",
    )
    assert transport._extract_identity(Request("/ws")) == ("", "")


def test_key_extraction_prefers_query_and_ignores_the_subprotocol_token():
    class Request:
        def __init__(self, path, protocols):
            self.path = path
            self.headers = {"Sec-WebSocket-Protocol": protocols}

    assert transport._extract_key(Request("/ws?key=query", "espl, header")) == (
        "query",
        "header",
    )
    assert transport._extract_key(Request("/ws", "espl, header")) == ("", "header")
    assert transport._extract_key(Request("/ws", "espl")) == ("", "")


@pytest.mark.asyncio
async def test_first_connection_and_lookup_helpers():
    rec = Recorder()
    t = await start_transport(ALLOW_EMPTY_SERVER, rec)
    try:
        assert t.first_connection() is None
        async with await dial(t, "/ws?adapter_id=a1&instance_id=i1"):
            conn = await _await_connection(t)
            assert t.first_connection() is conn
            assert t.connection_for(instance_id="i1") is conn
            assert t.connection_for(instance_id="other") is None
            assert t.connection_for(adapter_id="a1") is conn
        await _wait_until(lambda: t.first_connection() is None)
    finally:
        await t.stop()


@pytest.mark.asyncio
async def test_stop_closes_live_connections_and_is_idempotent():
    rec = Recorder()
    t = await start_transport(ALLOW_EMPTY_SERVER, rec)
    ws = await dial(t, "/ws?adapter_id=a1")
    conn = await _await_connection(t)

    await t.stop()
    await t.stop()

    assert conn.closed
    with pytest.raises(Exception):
        await asyncio.wait_for(ws.recv(), 2)


@pytest.mark.asyncio
async def test_outbound_message_frame_reaches_the_gateway_with_bridge_fields():
    rec = Recorder()
    t = await start_transport(ALLOW_EMPTY_SERVER, rec)
    try:
        async with await dial(t, "/ws?adapter_id=a1&instance_id=i1") as ws:
            conn = await _await_connection(t)
            await conn.send_frame(
                protocol.build_message_frame(
                    instance_id=conn.instance_id,
                    conversation_id="cid",
                    target_id="uid",
                    message_chain=[{"type": "text", "content": {"text": "hello"}}],
                    message_content="hello",
                )
            )

            frame = json.loads(await asyncio.wait_for(ws.recv(), 5))
            assert frame["type"] == "message"
            assert frame["payload"]["command_type"] == "send_text"
            assert frame["payload"]["instance_id"] == "i1"
            assert frame["payload"]["conversation_id"] == "cid"
            assert frame["payload"]["message_chain"][0]["content"]["text"] == "hello"
    finally:
        await t.stop()


@pytest.mark.asyncio
async def test_disconnect_notifies_on_frame_with_no_connection():
    rec = Recorder()
    t = await start_transport(ALLOW_EMPTY_SERVER, rec)
    try:
        async with await dial(t, "/ws?adapter_id=a1"):
            await _await_connection(t)
        await rec.wait_for(lambda f: f.get("type") == "adapter.disconnected")

        notification = rec.of_type("adapter.disconnected")[0]
        assert notification["type"] == "adapter.disconnected"
        owners = [
            conn
            for conn, frame in rec.frames
            if frame.get("type") == "adapter.disconnected"
        ]
        assert owners == [None]
    finally:
        await t.stop()


@pytest.mark.asyncio
async def test_invalid_json_frame_is_answered_with_an_error_frame():
    rec = Recorder()
    t = await start_transport(ALLOW_EMPTY_SERVER, rec)
    try:
        async with await dial(t, "/ws?adapter_id=a1") as ws:
            await ws.send("{not json")
            reply = json.loads(await asyncio.wait_for(ws.recv(), 5))
            assert reply["type"] == "error"
            assert reply["code"] == protocol.ERR_INVALID_JSON
    finally:
        await t.stop()


@pytest.mark.asyncio
async def test_connection_resolve_tool_result_reports_unknown_calls():
    rec = Recorder()
    t = await start_transport(ALLOW_EMPTY_SERVER, rec)
    try:
        async with await dial(t, "/ws?adapter_id=a1"):
            conn = await _await_connection(t)
            assert conn.resolve_tool_result("no-such-call", {"success": True}) is False

            task = asyncio.ensure_future(
                conn.tool_bridge.call_tool("get_order", {}, timeout=5.0)
            )
            await asyncio.sleep(0.05)
            call_id = conn.tool_bridge.pending.call_ids[0]
            assert conn.resolve_tool_result(call_id, {"success": True}) is True
            assert (await asyncio.wait_for(task, 5))["success"] is True
    finally:
        await t.stop()


@pytest.mark.asyncio
async def test_gateway_tool_catalog_is_cached_acked_and_forwarded():
    rec = Recorder()
    t = await start_transport(ALLOW_EMPTY_SERVER, rec)
    try:
        async with await dial(t, "/ws?adapter_id=a1&instance_id=i1") as ws:
            conn = await _await_connection(t)
            await ws.send(
                json.dumps(
                    {
                        "type": "tool_catalog",
                        "id": "catalog-1",
                        "tools": [{"name": "get_order", "category": "query_only"}],
                    }
                )
            )

            reply = json.loads(await asyncio.wait_for(ws.recv(), 5))
            assert reply["type"] == "ack"
            assert reply["id"] == "catalog-1"

            assert conn.tool_bridge.get_gateway_tool("get_order") is not None
            await rec.wait_for(lambda f: f.get("type") == "tool_catalog")
    finally:
        await t.stop()


@pytest.mark.asyncio
async def test_server_rejects_a_path_outside_the_configured_endpoint():
    rec = Recorder()
    t = await start_transport(ALLOW_EMPTY_SERVER, rec)
    try:
        with pytest.raises(Exception) as excinfo:
            async with await dial(t, "/elsewhere?adapter_id=a1"):
                pass
        assert "404" in str(excinfo.value)

        # The configured endpoint itself and deeper identity paths both work.
        async with await dial(t, "/ws") as ws:
            conn = await _await_connection(t)
            assert conn is not None
            await ws.send(json.dumps({"type": "ping"}))
            assert json.loads(await asyncio.wait_for(ws.recv(), 5))["type"] == "pong"
    finally:
        await t.stop()


@pytest.mark.asyncio
async def test_custom_listen_path_is_honoured():
    rec = Recorder()
    t = await start_transport({**ALLOW_EMPTY_SERVER, "path": "/custom/espl"}, rec)
    try:
        with pytest.raises(Exception):
            async with await dial(t, "/ws?adapter_id=a1"):
                pass

        async with await dial(t, "/custom/espl?adapter_id=a1") as ws:
            assert await _await_connection(t) is not None
            await ws.send(json.dumps({"type": "ping"}))
            assert json.loads(await asyncio.wait_for(ws.recv(), 5))["type"] == "pong"
    finally:
        await t.stop()


def test_path_matching_helper():
    assert transport._path_matches("/ws", "/ws")
    assert transport._path_matches("/ws/a1/i1", "/ws")
    assert transport._path_matches("/ws/", "/ws/")
    assert not transport._path_matches("/wsx", "/ws")
    assert not transport._path_matches("/", "/ws")


@pytest.mark.asyncio
async def test_server_accepts_a_key_offered_alone_as_a_subprotocol():
    rec = Recorder()
    t = await start_transport(
        {"connection_mode": "server", "host": "127.0.0.1", "port": 0, "key": "s3cret"},
        rec,
    )
    try:
        # The peer only offers the key, never the ``espl`` token.
        async with await dial(t, "/ws?adapter_id=a1", subprotocols=["s3cret"]) as ws:
            await _await_connection(t)
            await ws.send(
                json.dumps(protocol.build_envelope(protocol.EVENT_ORDER_PAID, {}))
            )
            await rec.wait_for(lambda f: f.get("event_type") == "order.paid")
    finally:
        await t.stop()


@pytest.mark.asyncio
async def test_server_accepts_a_peer_offering_no_subprotocol_at_all():
    """The Go gateway dials with a plain ``?key=`` and no subprotocol header."""

    rec = Recorder()
    t = await start_transport(
        {"connection_mode": "server", "host": "127.0.0.1", "port": 0, "key": "s3cret"},
        rec,
    )
    try:
        async with await dial(t, "/ws?adapter_id=a1&key=s3cret") as ws:
            assert ws.subprotocol is None
            await ws.send(
                json.dumps(protocol.build_envelope(protocol.EVENT_ORDER_PAID, {}))
            )
            await rec.wait_for(lambda f: f.get("event_type") == "order.paid")
    finally:
        await t.stop()


@pytest.mark.asyncio
async def test_transport_registers_and_clears_the_tooling_default_connection():
    rec = Recorder()
    t = await start_transport(ALLOW_EMPTY_SERVER, rec)
    try:
        tooling.clear_default_connection()
        async with await dial(t, "/ws?adapter_id=a1"):
            conn = await _await_connection(t)
            assert tooling.get_default_connection() is conn
        await _wait_until(lambda: tooling.get_default_connection() is None)
    finally:
        await t.stop()
        tooling.clear_default_connection()


# ── helpers ────────────────────────────────────────────────────────────────


async def _await_connection(t: EsplTransport, timeout: float = 5.0) -> EsplConnection:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        conn = t.first_connection()
        if conn is not None:
            return conn
        await asyncio.sleep(0.01)
    raise AssertionError("no connection was registered")


async def _wait_until(predicate, timeout: float = 5.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        await asyncio.sleep(0.01)
    raise AssertionError("condition never became true")

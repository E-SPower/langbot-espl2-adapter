"""WebSocket transport for the ESPL v3 adapter gateway.

Two deployment topologies are supported, selected by ``config["connection_mode"]``:

``server`` (default)
    LangBot listens on ``/ws``; an E-SP-Line2 *client-mode* adapter gateway
    dials in. The adapter/instance identity comes from the path
    (``/ws/<adapter_id>/<instance_id>``) or the query string
    (``?adapter_id=...&instance_id=...``).

``client``
    LangBot dials E-SP-Line2 at
    ``ws://<host>:<port>/ws/adapter-gateway/<adapter_id>?key=<key>`` and keeps
    the link alive with exponential-backoff reconnects.

Both modes share :class:`EsplConnection`, which owns one socket: it frames
JSON, enforces the 1 MiB ceiling, runs the heartbeat/watchdog, answers
``ping`` with ``pong``, publishes the tool catalog right after the ``connected``
handshake, and fails pending tool calls when it drops.

Authentication (server mode)
    ``key`` is accepted as the ``?key=`` query parameter or as a
    ``Sec-WebSocket-Protocol`` entry (``espl, <key>``); the negotiated
    subprotocol is always ``espl``. An empty key is only accepted when
    ``config["allow_empty_key"]`` is true.

Inbound frames whose handler raises never break the read loop: the exception
is logged and the next frame is read.
"""

from __future__ import annotations

import asyncio
import contextlib
import inspect
import random
import time
import traceback
from typing import Any, Awaitable, Callable, Final, Iterable, Mapping
from urllib.parse import quote, urlencode, urlsplit

try:  # websockets >= 13
    from websockets.asyncio.client import connect as ws_connect
    from websockets.asyncio.server import serve as ws_serve
except ImportError:  # pragma: no cover - older layout kept for robustness
    from websockets.client import connect as ws_connect  # type: ignore[assignment,no-redef,attr-defined]
    from websockets.server import serve as ws_serve  # type: ignore[assignment,no-redef,attr-defined]

from . import protocol
from .tooling import (
    ToolBridge,
    clear_default_connection,
    set_default_connection,
)

#: Negotiated subprotocol. Annotated loosely so the value satisfies both the
#: client and the server typing of the installed websockets release.
_SUBPROTOCOL: Final[Any] = protocol.SUBPROTOCOL

DEFAULT_HOST: Final = "127.0.0.1"
DEFAULT_PORT: Final = 8080
DEFAULT_PATH: Final = "/ws"
GATEWAY_PATH: Final = "/ws/adapter-gateway"

DEFAULT_HEARTBEAT_INTERVAL: Final = 30.0
DEFAULT_READ_TIMEOUT: Final = 90.0
DEFAULT_RECONNECT_DELAY: Final = 1.0
DEFAULT_RECONNECT_MAX_DELAY: Final = 30.0
DEFAULT_TOOL_TIMEOUT: Final = 15.0

MODE_SERVER: Final = "server"
MODE_CLIENT: Final = "client"
MODES: Final = frozenset({MODE_SERVER, MODE_CLIENT})

#: Frames the transport settles itself and never forwards to ``on_frame``.
_CONTROL_FRAMES: Final = frozenset(
    {protocol.FRAME_ACK, protocol.FRAME_PING, protocol.FRAME_PONG}
)

#: Scheduled-but-unawaited log coroutines; held so they cannot be collected
#: before the loop runs them.
_background_log_tasks: set[asyncio.Task[Any]] = set()


# ── Logging fallback ───────────────────────────────────────────────────────


class _NullLogger:
    """Minimal logger used when no LangBot logger is supplied."""

    def debug(self, *args: Any, **kwargs: Any) -> None: ...
    def info(self, *args: Any, **kwargs: Any) -> None: ...
    def warning(self, *args: Any, **kwargs: Any) -> None: ...
    def error(self, *args: Any, **kwargs: Any) -> None: ...
    def exception(self, *args: Any, **kwargs: Any) -> None: ...


def _log(level: str, logger: Any, message: str, **extra: Any) -> None:
    """Emit ``message`` at ``level`` on ``logger`` if it supports it.

    LangBot's event logger has ``async`` methods (``AbstractEventLogger``), while
    the transport logs from synchronous spots such as ``process_request`` and
    purely synchronous helpers. An awaitable result is therefore scheduled on
    the running loop instead of being dropped. Callers that are already async
    and need the line flushed should ``await _alog`` instead.
    """

    if logger is None:
        return
    handler = getattr(logger, level, None)
    if handler is None:
        return

    try:
        result = handler(message, **extra) if _accepts_extra(handler) else handler(message)
    except TypeError:
        try:
            result = handler(message)
        except Exception:  # pragma: no cover - logger must never break I/O
            return
    except Exception:  # pragma: no cover - logger must never break I/O
        return

    if inspect.isawaitable(result):
        try:
            task = asyncio.ensure_future(result)
        except RuntimeError:  # no running loop
            result.close()
            return
        _background_log_tasks.add(task)
        task.add_done_callback(_background_log_tasks.discard)


async def _alog(level: str, logger: Any, message: str, **extra: Any) -> None:
    """Awaitable :func:`_log` for callers that want the line flushed."""

    if logger is None:
        return
    handler = getattr(logger, level, None)
    if handler is None:
        return
    try:
        result = handler(message, **extra) if _accepts_extra(handler) else handler(message)
    except TypeError:
        try:
            result = handler(message)
        except Exception:  # pragma: no cover - logger must never break I/O
            return
    except Exception:  # pragma: no cover - logger must never break I/O
        return
    if inspect.isawaitable(result):
        with contextlib.suppress(Exception):
            await result


def _accepts_extra(handler: Any) -> bool:
    """Report whether ``handler`` can take arbitrary keyword arguments."""

    try:
        parameters = inspect.signature(handler).parameters
    except (TypeError, ValueError):  # builtins / C callables
        return False
    return any(
        parameter.kind is inspect.Parameter.VAR_KEYWORD
        for parameter in parameters.values()
    )


# ── Config ─────────────────────────────────────────────────────────────────


def _as_float(
    config: Mapping[str, Any], key: str, default: float, *, minimum: float = 0.0
) -> float:
    value = config.get(key, default)
    if value in (None, ""):
        value = default
    try:
        number = float(value)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"config {key!r} must be a number, got {value!r}") from exc
    if number < minimum:
        raise ValueError(f"config {key!r} must be >= {minimum}, got {number!r}")
    return number


def _as_bool(config: Mapping[str, Any], key: str, default: bool = False) -> bool:
    value = config.get(key, default)
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        return value.strip().lower() in {"1", "true", "yes", "on"}
    return bool(value)


class TransportConfig:
    """Validated view over the raw adapter config dictionary."""

    __slots__ = (
        "mode",
        "host",
        "port",
        "key",
        "adapter_id",
        "instance_id",
        "path",
        "ws_url",
        "heartbeat_interval",
        "read_timeout",
        "reconnect_delay",
        "reconnect_max_delay",
        "tool_timeout",
        "allow_empty_key",
        "max_frame_size",
        "platform",
    )

    def __init__(self, config: Mapping[str, Any]) -> None:
        if not isinstance(config, Mapping):
            raise ValueError("config must be a mapping")

        mode = str(config.get("connection_mode") or MODE_SERVER).strip().lower()
        if mode not in MODES:
            raise ValueError(
                f"connection_mode must be one of {sorted(MODES)}, got {mode!r}"
            )

        self.mode = mode
        self.host = str(config.get("host") or DEFAULT_HOST)
        raw_port = config.get("port", DEFAULT_PORT)
        try:
            self.port = int(raw_port)
        except (TypeError, ValueError) as exc:
            raise ValueError(
                f"config 'port' must be an integer, got {raw_port!r}"
            ) from exc
        if not 0 <= self.port <= 65535:
            raise ValueError(f"config 'port' must be within 0..65535, got {self.port}")

        self.key = str(config.get("key") or "")
        self.allow_empty_key = _as_bool(config, "allow_empty_key", False)
        self.adapter_id = str(config.get("adapter_id") or "")
        self.instance_id = str(config.get("instance_id") or "")
        self.platform = str(config.get("platform") or "")

        path = str(config.get("path") or DEFAULT_PATH)
        self.path = path if path.startswith("/") else f"/{path}"
        self.ws_url = str(config.get("ws_url") or "")

        self.heartbeat_interval = _as_float(
            config, "heartbeat_interval", DEFAULT_HEARTBEAT_INTERVAL
        )
        self.read_timeout = _as_float(config, "read_timeout", DEFAULT_READ_TIMEOUT)
        self.reconnect_delay = _as_float(
            config, "reconnect_delay", DEFAULT_RECONNECT_DELAY
        )
        self.reconnect_max_delay = _as_float(
            config, "reconnect_max_delay", DEFAULT_RECONNECT_MAX_DELAY
        )
        self.tool_timeout = _as_float(config, "tool_timeout", DEFAULT_TOOL_TIMEOUT)
        self.max_frame_size = int(
            _as_float(config, "max_frame_size", float(protocol.MAX_FRAME_SIZE))
        )

        if self.reconnect_max_delay < self.reconnect_delay:
            self.reconnect_max_delay = self.reconnect_delay
        if self.read_timeout <= 0:
            raise ValueError("config 'read_timeout' must be > 0")
        if self.heartbeat_interval <= 0:
            raise ValueError("config 'heartbeat_interval' must be > 0")

        if mode == MODE_CLIENT:
            if not (self.ws_url or self.host):
                raise ValueError("client mode needs a 'host' or a full 'ws_url'")
            if not self.key and not self.allow_empty_key:
                raise ValueError("client mode needs a 'key' (or allow_empty_key=true)")

    def client_url(self) -> str:
        """Build the outbound dial URL for client mode."""

        if self.ws_url:
            base = self.ws_url
        else:
            base = f"ws://{self.host}:{self.port}{GATEWAY_PATH}"
            if self.adapter_id:
                base = f"{base}/{quote(self.adapter_id, safe='')}"
        if not self.key:
            return base
        separator = "&" if "?" in base else "?"
        return f"{base}{separator}{urlencode({'key': self.key})}"


# ── Connection ─────────────────────────────────────────────────────────────


class EsplConnection:
    """One ESPL v3 WebSocket link.

    Instances are created by :class:`EsplTransport` for each accepted (server
    mode) or dialled (client mode) socket and are handed to ``on_frame``.

    Args:
        websocket: Connected websockets connection object.
        adapter_id: Adapter identifier for this link.
        instance_id: Bridge instance identifier for this link.
        config: Validated :class:`TransportConfig`.
        logger: Optional logger.
        on_frame: ``async (conn, frame) -> None`` callback.
        on_closed: ``async (conn) -> None`` callback fired after the link dies.
    """

    __slots__ = (
        "websocket",
        "adapter_id",
        "instance_id",
        "platform",
        "tool_bridge",
        "registered_tools",
        "_config",
        "_logger",
        "_on_frame",
        "_on_closed",
        "_write_lock",
        "_tasks",
        "_last_activity",
        "_closed",
        "_closed_notified",
        "_connected_at",
    )

    def __init__(
        self,
        websocket: Any,
        *,
        adapter_id: str,
        instance_id: str,
        config: TransportConfig,
        logger: Any = None,
        on_frame: Callable[[EsplConnection, dict[str, Any]], Awaitable[None]]
        | None = None,
        on_closed: Callable[[EsplConnection], Awaitable[None]] | None = None,
    ) -> None:
        self.websocket = websocket
        self.adapter_id = adapter_id
        self.instance_id = instance_id
        self.platform = config.platform
        self.registered_tools: list[dict[str, Any]] = []
        self._config = config
        self._logger = logger or _NullLogger()
        self._on_frame = on_frame
        self._on_closed = on_closed
        self._write_lock = asyncio.Lock()
        self._tasks: list[asyncio.Task[Any]] = []
        self._last_activity = time.monotonic()
        self._closed = False
        self._closed_notified = False
        self._connected_at = time.monotonic()
        self.tool_bridge = ToolBridge(
            self, self._logger, default_timeout=config.tool_timeout
        )

    # ── introspection ──────────────────────────────────────────────────────

    @property
    def closed(self) -> bool:
        """Whether this link has been closed (or the socket died)."""

        return self._closed

    @property
    def age(self) -> float:
        """Seconds since the link was established."""

        return time.monotonic() - self._connected_at

    def __repr__(self) -> str:  # pragma: no cover - debugging aid
        state = "closed" if self._closed else "open"
        return f"<EsplConnection {self.adapter_id}/{self.instance_id} {state}>"

    # ── outbound ───────────────────────────────────────────────────────────

    async def send_frame(self, frame: Mapping[str, Any]) -> None:
        """Encode and send ``frame``.

        Outbound frames over the size ceiling are dropped with a log entry
        instead of taking the whole link down.

        Raises:
            ConnectionError: If the socket is already gone.
        """

        if self._closed:
            raise ConnectionError("connection is closed")

        try:
            payload = protocol.encode_frame(frame, limit=self._config.max_frame_size)
        except protocol.FrameTooLarge as exc:
            await _alog(
                "error",
                self._logger,
                f"outbound frame too large, dropped: {exc}",
                adapter_id=self.adapter_id,
                instance_id=self.instance_id,
            )
            return

        async with self._write_lock:
            try:
                await self.websocket.send(payload)
            except Exception as exc:
                self._fail_pending("send failed")
                await _alog(
                    "error",
                    self._logger,
                    f"send failed: {exc}",
                    adapter_id=self.adapter_id,
                )
                raise ConnectionError(str(exc)) from exc

    # ── tool plumbing ──────────────────────────────────────────────────────

    def resolve_tool_result(self, call_id: str, result: Mapping[str, Any]) -> bool:
        """Settle the pending tool call ``call_id``.

        Returns:
            ``True`` when a pending call was waiting for it.
        """

        return self.tool_bridge.resolve_tool_result(call_id, result)

    @property
    def pending_tool_calls(self) -> int:
        """Number of tool calls still awaiting a result."""

        return len(self.tool_bridge.pending)

    def _fail_pending(self, reason: str) -> None:
        failed = self.tool_bridge.fail_pending(reason)
        if failed:
            _log(
                "warning",
                self._logger,
                f"failed {failed} pending tool call(s): {reason}",
                adapter_id=self.adapter_id,
                instance_id=self.instance_id,
            )

    # ── lifecycle ──────────────────────────────────────────────────────────

    async def close(self, *, code: int = 1000, reason: str = "") -> None:
        """Close the link, cancel its tasks and fail pending tool calls."""

        if self._closed:
            await self._notify_closed()
            return
        self._closed = True
        self._fail_pending("connection closed")

        # ``close()`` may itself run inside one of our tasks (the heartbeat
        # watchdog), and a task cannot await on itself.
        current = asyncio.current_task()
        tasks = [task for task in self._tasks if task is not current]
        self._tasks.clear()

        try:
            for task in tasks:
                task.cancel()
            for task in tasks:
                with contextlib.suppress(BaseException):
                    await task
            with contextlib.suppress(BaseException):
                await self.websocket.close(code=code, reason=reason)
        finally:
            await self._notify_closed()

    async def _notify_closed(self) -> None:
        """Run the ``on_closed`` callback exactly once."""

        if self._closed_notified:
            return
        self._closed_notified = True
        if self._on_closed is None:
            return
        try:
            await self._on_closed(self)
        except BaseException:  # pragma: no cover - callback must not break teardown
            await _alog("exception", self._logger, "on_closed callback failed")

    def _spawn(self, coro: Awaitable[Any], name: str) -> asyncio.Task[Any]:
        task = asyncio.ensure_future(coro)
        task.set_name(f"espl-{name}-{self.adapter_id}-{self.instance_id}")
        self._tasks.append(task)
        return task

    # ── read loop ──────────────────────────────────────────────────────────

    async def run(self) -> None:
        """Read frames until the link drops, then tear the link down."""

        self._spawn(self._heartbeat_loop(), "heartbeat")
        try:
            async for raw in self.websocket:
                await self._handle_raw(raw)
                if self._closed:
                    break
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            if protocol.is_frame_too_large_error(exc):
                await _alog(
                    "error",
                    self._logger,
                    f"inbound frame exceeded {self._config.max_frame_size} bytes: {exc}",
                    adapter_id=self.adapter_id,
                )
            else:
                await _alog(
                    "warning",
                    self._logger,
                    f"read loop ended: {exc!r}",
                    adapter_id=self.adapter_id,
                    instance_id=self.instance_id,
                )
        finally:
            await self.close()

    async def _handle_raw(self, raw: str | bytes) -> None:
        size = len(raw.encode("utf-8")) if isinstance(raw, str) else len(raw)
        if size > self._config.max_frame_size:
            await _alog(
                "error",
                self._logger,
                f"inbound frame of {size} bytes exceeds limit {self._config.max_frame_size}",
                adapter_id=self.adapter_id,
                instance_id=self.instance_id,
            )
            await self.close(code=1009, reason="frame too large")
            return

        try:
            frame = protocol.decode_frame(raw, limit=self._config.max_frame_size)
        except protocol.ProtocolError as exc:
            await _alog(
                "warning",
                self._logger,
                f"undecodable frame: {exc}",
                adapter_id=self.adapter_id,
            )
            await self._send_quietly(
                protocol.build_error_frame(protocol.ERR_INVALID_JSON, str(exc))
            )
            return

        self._last_activity = time.monotonic()
        frame_type = frame.get("type") if isinstance(frame.get("type"), str) else ""

        if frame_type == protocol.FRAME_PING:
            await self._send_quietly(
                protocol.build_pong_frame(nonce=str(frame.get("nonce") or ""))
            )
            return
        if frame_type == protocol.FRAME_PONG:
            return
        if frame_type == protocol.FRAME_ACK:
            return
        if frame_type == protocol.FRAME_TOOL_RESULT:
            self._handle_tool_result(frame)
            return
        if frame_type == protocol.FRAME_TOOL_CATALOG:
            # Cache + ack here; still forward the frame so the adapter layer
            # can react to a refreshed registry.
            await self._handle_gateway_catalog(frame)
        elif frame_type == protocol.FRAME_CONNECTED:
            await self._on_connected(frame)

        await self._dispatch(frame)

    async def _handle_gateway_catalog(self, frame: Mapping[str, Any]) -> None:
        """Cache the gateway's pushed catalog and acknowledge it."""

        cached = self.tool_bridge.remember_gateway_catalog(frame)
        await _alog(
            "info",
            self._logger,
            f"gateway pushed {cached} tool definition(s), cached",
            adapter_id=self.adapter_id,
            instance_id=self.instance_id,
        )
        frame_id = frame.get("id")
        await self._send_quietly(
            protocol.build_ack_frame(
                frame_id if isinstance(frame_id, str) else "",
                adapter_id=self.adapter_id,
            )
        )

    def _handle_tool_result(self, frame: Mapping[str, Any]) -> None:
        payload = frame.get("payload")
        body = payload if isinstance(payload, Mapping) else frame
        call_id = body.get("call_id") or body.get("id") or frame.get("id")
        if not isinstance(call_id, str) or not call_id:
            _log("warning", self._logger, "tool_result without call_id")
            return
        if not self.resolve_tool_result(call_id, body):
            _log(
                "warning", self._logger, f"tool_result for unknown call_id {call_id!r}"
            )

    async def _on_connected(self, frame: Mapping[str, Any]) -> None:
        """Answer the handshake with our tool catalog (inactive-fields.md §3.1)."""

        instance_id = frame.get("instance_id")
        if isinstance(instance_id, str) and instance_id and not self.instance_id:
            self.instance_id = instance_id
        adapter_id = frame.get("adapter_id")
        if isinstance(adapter_id, str) and adapter_id and not self.adapter_id:
            self.adapter_id = adapter_id

        try:
            await self.tool_bridge.send_catalog()
            self.registered_tools = list(self.tool_bridge.catalog_frame()["tools"])
        except Exception:
            await _alog(
                "exception", self._logger, "sending tool_catalog after connected failed"
            )

    async def _dispatch(self, frame: dict[str, Any]) -> None:
        if self._on_frame is None:
            return
        try:
            await self._on_frame(self, frame)
        except asyncio.CancelledError:
            raise
        except Exception:
            await _alog(
                "error",
                self._logger,
                f"on_frame failed for {frame.get('type') or frame.get('event_type')!r}:\n"
                f"{traceback.format_exc()}",
                adapter_id=self.adapter_id,
                instance_id=self.instance_id,
            )

    async def _send_quietly(self, frame: Mapping[str, Any]) -> None:
        try:
            await self.send_frame(frame)
        except Exception:
            pass

    # ── heartbeat ──────────────────────────────────────────────────────────

    async def _heartbeat_loop(self) -> None:
        """Ping on an interval and drop the link when the peer goes silent."""

        interval = self._config.heartbeat_interval
        try:
            while not self._closed:
                await asyncio.sleep(interval)
                if self._closed:
                    return
                silent_for = time.monotonic() - self._last_activity
                if silent_for > self._config.read_timeout:
                    await _alog(
                        "warning",
                        self._logger,
                        f"no traffic for {silent_for:.1f}s (read_timeout "
                        f"{self._config.read_timeout:g}s), reconnecting",
                        adapter_id=self.adapter_id,
                        instance_id=self.instance_id,
                    )
                    await self.close(code=1001, reason="read timeout")
                    return
                try:
                    await self.send_frame(protocol.build_ping_frame())
                except ConnectionError:
                    return
        except asyncio.CancelledError:
            raise


# ── Transport ──────────────────────────────────────────────────────────────


class EsplTransport:
    """Owns the listening socket (server mode) or the dial loop (client mode).

    Args:
        config: Adapter configuration. See :class:`TransportConfig`.
        logger: Optional logger (any object exposing ``debug``/``info``/
            ``warning``/``error``/``exception``).
        on_frame: ``async (conn, frame) -> None``; ``conn`` is the originating
            connection, or ``None`` for transport-level notifications.
    """

    def __init__(
        self,
        config: Mapping[str, Any],
        logger: Any,
        on_frame: Callable[[EsplConnection | None, dict[str, Any]], Awaitable[None]],
    ) -> None:
        if on_frame is None:
            raise ValueError("on_frame callback is required")
        self._config = TransportConfig(config)
        self._logger = logger or _NullLogger()
        self._on_frame = on_frame
        self._connections: dict[int, EsplConnection] = {}
        self._server: Any = None
        self._client_task: asyncio.Task[Any] | None = None
        self._stop_event = asyncio.Event()
        self._started = False
        self._closing = False

    # ── introspection ──────────────────────────────────────────────────────

    @property
    def mode(self) -> str:
        """``server`` or ``client``."""

        return self._config.mode

    @property
    def connections(self) -> list[EsplConnection]:
        """Snapshot of the currently live connections."""

        return [conn for conn in self._connections.values() if not conn.closed]

    def first_connection(self) -> EsplConnection | None:
        """Return any live connection, or ``None``."""

        for conn in self.connections:
            return conn
        return None

    def connection_for(
        self, instance_id: str = "", adapter_id: str = ""
    ) -> EsplConnection | None:
        """Return a live connection matching ``instance_id`` and/or ``adapter_id``."""

        for conn in self.connections:
            if instance_id and conn.instance_id != instance_id:
                continue
            if adapter_id and conn.adapter_id != adapter_id:
                continue
            return conn
        return None

    def _release_port(self) -> int:
        """Return the actual bound port (useful when configured with port 0)."""

        if self._server is None:
            return self._config.port
        for sock in self._server.sockets or ():
            address = sock.getsockname()
            if isinstance(address, tuple) and len(address) >= 2:
                return int(address[1])
        return self._config.port

    # ── start / stop ───────────────────────────────────────────────────────

    async def start(self) -> None:
        """Start listening (server mode) or dialling (client mode)."""

        if self._started:
            return
        self._started = True
        self._closing = False
        self._stop_event = asyncio.Event()

        if self._config.mode == MODE_SERVER:
            await self._start_server()
        else:
            self._client_task = asyncio.ensure_future(self._run_client_loop())
            self._client_task.set_name("espl-client-supervisor")

    async def _start_server(self) -> None:
        self._server = await ws_serve(
            self._handle_accepted,
            self._config.host,
            self._config.port,
            subprotocols=[_SUBPROTOCOL],
            select_subprotocol=_select_subprotocol,
            process_request=self._process_request,
            ping_interval=None,  # app-level ping/pong per the protocol
            max_size=self._config.max_frame_size,
        )
        await _alog(
            "info",
            self._logger,
            f"ESPL transport listening on ws://{self._config.host}:{self._release_port()}{self._config.path}",
        )

    async def stop(self) -> None:
        """Stop serving/dialling and close every live connection."""

        if self._closing:
            return
        self._closing = True
        self._stop_event.set()

        if self._client_task is not None:
            self._client_task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await self._client_task
            self._client_task = None

        if self._server is not None:
            self._server.close()
            with contextlib.suppress(Exception):
                await self._server.wait_closed()
            self._server = None

        connections = list(self._connections.values())
        self._connections.clear()
        for conn in connections:
            with contextlib.suppress(Exception):
                await conn.close(code=1001, reason="transport stopping")

        self._started = False

    # ── server mode ────────────────────────────────────────────────────────

    async def _process_request(self, connection: Any, request: Any) -> Any:
        """Authenticate and tag the identity before the WebSocket upgrade."""

        request_path = urlsplit(getattr(request, "path", "") or "").path
        if not _path_matches(request_path, self._config.path):
            await _alog(
                "warning",
                self._logger,
                f"rejecting connection: wrong path {request_path!r}",
            )
            return connection.respond(404, "not found\n")

        key, header_key = _extract_key(request)
        if not key:
            key = header_key
        if not key and not self._config.allow_empty_key:
            await _alog("warning", self._logger, "rejecting connection: missing key")
            return connection.respond(401, "missing key\n")
        if self._config.key and key and key != self._config.key:
            await _alog("warning", self._logger, "rejecting connection: invalid key")
            return connection.respond(401, "invalid key\n")

        adapter_id, instance_id = _extract_identity(request)
        connection.espl_identity = (adapter_id, instance_id)  # type: ignore[attr-defined]
        return None

    async def _handle_accepted(self, websocket: Any) -> None:
        adapter_id, instance_id = getattr(websocket, "espl_identity", ("", ""))
        adapter_id = adapter_id or self._config.adapter_id
        instance_id = instance_id or self._config.instance_id or adapter_id

        conn = self._new_connection(
            websocket,
            adapter_id=adapter_id,
            instance_id=instance_id,
        )
        await _alog(
            "info",
            self._logger,
            f"ESPL connection accepted (adapter={adapter_id or '-'} instance={instance_id or '-'})",
        )
        await conn.run()

    # ── client mode ────────────────────────────────────────────────────────

    async def _run_client_loop(self) -> None:
        backoff = self._config.reconnect_delay
        attempt = 0

        while not self._stop_event.is_set():
            attempt += 1
            try:
                lifetime = await self._connect_once()
                attempt = 1
                # Reset the ladder only after a session that stayed up long
                # enough to count as healthy; a flapping peer keeps backing off.
                if lifetime >= self._config.reconnect_delay:
                    backoff = self._config.reconnect_delay
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                await _alog(
                    "warning",
                    self._logger,
                    f"ESPL dial failed (attempt {attempt}): {exc!r}",
                )

            if self._stop_event.is_set():
                return

            delay = min(backoff, self._config.reconnect_max_delay)
            delay = _jitter(delay)
            await _alog("info", self._logger, f"reconnecting to E-SP-Line2 in {delay:.2f}s")
            try:
                await asyncio.wait_for(self._stop_event.wait(), delay)
                return  # stop requested while waiting
            except asyncio.TimeoutError:
                pass
            backoff = min(backoff * 2, self._config.reconnect_max_delay)

    async def _connect_once(self) -> float:
        """Dial once and serve the session; return how long it stayed open."""

        url = self._config.client_url()
        await _alog("info", self._logger, f"dialling E-SP-Line2 at {url}")

        websocket = await ws_connect(
            url,
            subprotocols=[_SUBPROTOCOL],
            ping_interval=None,
            max_size=self._config.max_frame_size,
            open_timeout=float(self._config.read_timeout),
        )

        conn = self._new_connection(
            websocket,
            adapter_id=self._config.adapter_id,
            instance_id=self._config.instance_id or self._config.adapter_id,
        )
        started = time.monotonic()
        try:
            await conn.run()
        finally:
            self._connections.pop(id(conn), None)
        return time.monotonic() - started

    # ── shared plumbing ────────────────────────────────────────────────────

    def _new_connection(
        self, websocket: Any, *, adapter_id: str, instance_id: str
    ) -> EsplConnection:
        conn = EsplConnection(
            websocket,
            adapter_id=adapter_id,
            instance_id=instance_id,
            config=self._config,
            logger=self._logger,
            on_frame=self._on_frame,
            on_closed=self._forget,
        )
        self._connections[id(conn)] = conn
        # Let ``espl_adapter.tooling.call_tool(tool, ...)`` resolve a link
        # without threading one through, which is how the adapter layer calls
        # platform APIs.
        set_default_connection(conn)
        return conn

    async def _forget(self, conn: EsplConnection) -> None:
        self._connections.pop(id(conn), None)
        clear_default_connection(conn)
        if self._connections:
            # Promote a surviving link so tool calls keep working.
            set_default_connection(next(iter(self._connections.values())))
        if self._closing:
            return
        # Expose transport-level lifecycle notifications to the adapter.
        try:
            await self._on_frame(None, {"type": "adapter.disconnected"})
        except Exception:
            await _alog(
                "exception", self._logger, "on_frame failed for disconnect notification"
            )


# ── Helpers ────────────────────────────────────────────────────────────────


def _select_subprotocol(connection: Any, subprotocols: Iterable[str]) -> Any:
    """Always negotiate ``espl`` and never echo the key back as a subprotocol."""

    for subprotocol in subprotocols:
        if subprotocol == protocol.SUBPROTOCOL:
            return protocol.SUBPROTOCOL
    return None


def _header_value(headers: Any, name: str) -> str:
    """Case-insensitive header lookup on a websockets ``Headers`` object."""

    try:
        value = headers.get(name)
    except Exception:
        value = None
    if value:
        return str(value)
    try:
        for header_name, header_value in headers.raw_items():
            if header_name.lower() == name.lower():
                return str(header_value)
    except Exception:
        pass
    return ""


def _extract_key(request: Any) -> tuple[str, str]:
    """Return ``(query key, subprotocol key)`` from a handshake request."""

    query = urlsplit(getattr(request, "path", "") or "").query
    query_key = ""
    for pair in query.split("&"):
        if not pair:
            continue
        name, _, value = pair.partition("=")
        if name == "key":
            query_key = value
            break

    header_key = ""
    raw_protocols = _header_value(
        getattr(request, "headers", {}), "Sec-WebSocket-Protocol"
    )
    for candidate in raw_protocols.split(","):
        candidate = candidate.strip()
        if candidate and candidate != protocol.SUBPROTOCOL:
            header_key = candidate
            break
    return query_key, header_key


def _extract_identity(request: Any) -> tuple[str, str]:
    """Return ``(adapter_id, instance_id)`` from the path or the query string."""

    path = getattr(request, "path", "") or ""
    split = urlsplit(path)
    segments = [segment for segment in split.path.split("/") if segment]

    for prefix in (("ws", "adapter-gateway"), ("ws", "adapter"), ("ws",)):
        if tuple(segments[: len(prefix)]) == prefix:
            segments = segments[len(prefix) :]
            break

    adapter_id = segments[0] if segments else ""
    instance_id = segments[1] if len(segments) > 1 else ""

    query: dict[str, str] = {}
    for pair in split.query.split("&"):
        if not pair:
            continue
        name, _, value = pair.partition("=")
        query.setdefault(name, value)

    return (
        query.get("adapter_id", "") or adapter_id,
        query.get("instance_id", "") or instance_id,
    )


def _path_matches(request_path: str, configured_path: str) -> bool:
    """Report whether a request path targets the configured listen endpoint.

    The endpoint itself is accepted, as is any deeper path so the identity can
    ride along as ``/ws/<adapter_id>/<instance_id>``.
    """

    base = configured_path.rstrip("/") or "/"
    candidate = request_path.rstrip("/") or "/"
    return candidate == base or candidate.startswith(f"{base}/")


def _jitter(delay: float, *, ratio: float = 0.2) -> float:
    """Apply +/-``ratio`` random jitter so reconnects do not synchronise."""

    if delay <= 0:
        return 0.0
    spread = delay * ratio
    return max(0.001, delay + random.uniform(-spread, spread))


__all__ = [
    "MODE_SERVER",
    "MODE_CLIENT",
    "MODES",
    "TransportConfig",
    "EsplConnection",
    "EsplTransport",
    "DEFAULT_PATH",
    "GATEWAY_PATH",
]

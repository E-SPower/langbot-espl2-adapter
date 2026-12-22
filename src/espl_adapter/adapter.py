"""ESPL v3 platform adapter.

Wires the transport (:mod:`espl_adapter.transport`) to the unified EBA surface:
inbound envelopes are converted by :class:`EnvelopeEventConverter` and routed
to registered listeners, outbound chains go back out as ESPL ``message`` frames
through :class:`EsplAPIMixin`.

Transport and protocol details stay behind this module — nothing outside
``espl_adapter`` sees a frame.
"""

from __future__ import annotations

import asyncio
import logging
import traceback
import typing
from typing import Any, Mapping

import pydantic

import langbot_plugin.api.definition.abstract.platform.adapter as abstract_platform_adapter
from langbot_plugin.api.entities.builtin.platform import events as platform_events
from langbot_plugin.api.entities.builtin.platform.errors import NotSupportedError

from . import protocol, tooling
from .api_impl import EsplAPIMixin, _log
from .event_converter import EnvelopeEventConverter

logger = logging.getLogger(__name__)

ADAPTER_NAME: typing.Final = "espl"
ADAPTER_VERSION: typing.Final = "0.1.0"

#: Enough of a default for local gateway runs; the manifest overrides it.
DEFAULT_HOST: typing.Final = "127.0.0.1"
DEFAULT_PORT: typing.Final = 8080

#: Event types the converter can produce an event for. The manifest must
#: declare exactly this list (``tests/test_manifest.py`` in ESPL-12 enforces it).
SUPPORTED_EVENTS: typing.Final[tuple[str, ...]] = (
    *sorted(protocol.MESSAGE_EVENTS),
    *sorted(protocol._ECOMMERCE_EVENTS),
    "platform.specific",
)

_WS_SCHEMES: typing.Final = ("ws://", "wss://")


def _coerce_port(value: Any) -> int:
    if isinstance(value, bool):
        raise ValueError(f"config 'port' must be an integer, got {value!r}")
    try:
        port = int(value)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"config 'port' must be an integer, got {value!r}") from exc
    if not 0 <= port <= 65535:
        raise ValueError(f"config 'port' must be within 0..65535, got {port}")
    return port


class EsplAdapter(EsplAPIMixin, abstract_platform_adapter.AbstractPlatformAdapter):
    """E-SP-Line2 ESPL v3 adapter.

    Args:
        config: Adapter configuration. ``host``/``port``/``key`` are validated
            eagerly: server mode needs a bindable host/port pair, client mode a
            dial target, and either mode a non-empty ``key`` unless
            ``allow_empty_key`` is set.
        logger: LangBot event logger.
    """

    config: dict
    logger: typing.Any = pydantic.Field(default=None, exclude=True)

    listeners: dict[
        typing.Type[platform_events.Event],
        typing.Callable[
            [platform_events.Event, abstract_platform_adapter.AbstractMessagePlatformAdapter],
            typing.Any,
        ],
    ] = {}

    bot_uuid: str | None = None
    connection_mode: str = "server"

    _transport: Any = pydantic.PrivateAttr(default=None)
    _converter: EnvelopeEventConverter = pydantic.PrivateAttr(default=None)
    _run_task: asyncio.Task | None = pydantic.PrivateAttr(default=None)
    _stopped: bool = pydantic.PrivateAttr(default=False)

    class Config:
        arbitrary_types_allowed = True

    def __init__(self, config: dict, logger: Any = None, **kwargs: Any):
        if not isinstance(config, Mapping):
            raise ValueError("config must be a mapping")
        config = dict(config)

        mode = str(config.get("connection_mode") or "server").strip().lower()
        if mode not in {"server", "client"}:
            raise ValueError(
                f"config 'connection_mode' must be 'server' or 'client', got {mode!r}"
            )

        host = str(config.get("host") or (DEFAULT_HOST if mode == "server" else "")).strip()
        ws_url = str(config.get("ws_url") or "").strip()
        if mode == "server" and not host:
            raise ValueError("config 'host' is required in server mode")
        if mode == "client" and not (host or ws_url):
            raise ValueError("config 'host' (or 'ws_url') is required in client mode")
        if ws_url and not ws_url.startswith(_WS_SCHEMES):
            raise ValueError(
                f"config 'ws_url' must start with ws:// or wss://, got {ws_url!r}"
            )

        raw_port = config.get("port")
        port = DEFAULT_PORT if raw_port in (None, "") else _coerce_port(raw_port)
        if mode == "client" and ws_url and not port:
            port = DEFAULT_PORT

        allow_empty_key = bool(config.get("allow_empty_key", False))
        key = str(config.get("key") or "")
        if not key and not allow_empty_key:
            raise ValueError(
                "config 'key' is required (set allow_empty_key=true to accept unauthenticated peers)"
            )

        config.update(
            {
                "connection_mode": mode,
                "host": host,
                "port": port,
                "key": key,
            }
        )

        super().__init__(config=config, logger=logger, listeners={}, **kwargs)

        self.connection_mode = mode
        self._converter = EnvelopeEventConverter(
            adapter_name=ADAPTER_NAME, bot_uuid=""
        )
        self._transport = None
        self._run_task = None
        self._stopped = False

    # ── identity / capabilities ────────────────────────────────────────────

    def set_bot_uuid(self, bot_uuid: str) -> None:
        """Record the LangBot bot UUID stamped on every produced event."""

        self.bot_uuid = bot_uuid
        if self._converter is not None:
            self._converter.bot_uuid = bot_uuid

    def get_supported_events(self) -> list[str]:
        """Event types this adapter can emit."""

        return list(SUPPORTED_EVENTS)

    def get_supported_apis(self) -> list[str]:
        """Common APIs this adapter serves (plus the pass-through API)."""

        return super().get_supported_apis()

    # ── listeners ──────────────────────────────────────────────────────────

    def register_listener(
        self,
        event_type: typing.Type[platform_events.Event],
        callback: typing.Callable[
            [platform_events.Event, abstract_platform_adapter.AbstractMessagePlatformAdapter],
            typing.Any,
        ],
    ) -> None:
        self.listeners[event_type] = callback

    def unregister_listener(
        self,
        event_type: typing.Type[platform_events.Event],
        callback: typing.Callable[
            [platform_events.Event, abstract_platform_adapter.AbstractMessagePlatformAdapter],
            typing.Any,
        ],
    ) -> None:
        if self.listeners.get(event_type) is callback:
            self.listeners.pop(event_type, None)

    # ── transport plumbing ─────────────────────────────────────────────────

    def _default_instance(self) -> str:
        """Instance id used for sends that carry no explicit target."""

        instance_id = str(self.config.get("instance_id") or "")
        if instance_id:
            return instance_id
        transport = self._transport
        connection = transport.first_connection() if transport is not None else None
        return str(getattr(connection, "instance_id", "") or "")

    def _connection_for(self, instance_id: str = "") -> Any:
        """Live connection for ``instance_id``, falling back to any link."""

        transport = self._transport
        if transport is None:
            return None
        if instance_id:
            conn = transport.connection_for(instance_id=instance_id)
            if conn is not None:
                return conn
        return transport.first_connection()

    async def _call_tool(
        self,
        tool: str,
        arguments: Mapping[str, Any] | None = None,
        *,
        conversation_id: str = "",
        instance_id: str = "",
        confirm: bool | None = None,
    ) -> dict:
        """Invoke a gateway tool on the connection owning ``instance_id``."""

        connection = self._connection_for(instance_id)
        if connection is None:
            raise NotSupportedError("call_platform_api:no_live_connection")
        return await tooling.call_tool(
            connection,
            tool,
            arguments,
            conversation_id=conversation_id,
            instance_id=instance_id or str(getattr(connection, "instance_id", "")),
            timeout=float(self.config.get("tool_timeout") or 15.0),
            confirm=confirm,
        )

    # ── dispatch ───────────────────────────────────────────────────────────

    async def _dispatch(self, conn: Any, frame: Mapping[str, Any]) -> None:
        """Handle one inbound frame: convert, then fan out to listeners."""

        if not isinstance(frame, Mapping):
            return

        event_type = frame.get("event_type")
        if not isinstance(event_type, str) or not event_type:
            # Transport-level notifications (``connected``, ``tool_catalog``,
            # ``adapter.disconnected``) are settled by the transport itself.
            return

        try:
            envelope = protocol.parse_envelope(
                {**frame, "protocol_version": frame.get("protocol_version") or "v3"}
            )
        except protocol.ProtocolError as exc:
            await _log(self, "warning", f"espl dropped malformed envelope: {exc}")
            return

        if conn is not None and getattr(conn, "instance_id", ""):
            envelope.setdefault("payload", {})
            envelope["payload"].setdefault("instance_id", conn.instance_id)

        event = self._converter.convert(envelope)
        if event is None:
            return
        if self._is_own_message(event):
            return

        await self._dispatch_event(event)

    def _is_own_message(self, event: platform_events.EBAEvent) -> bool:
        """Whether ``event`` is the bot's own message (send loops).

        Only ``message.received`` is filtered: lifecycle events about bot-owned
        messages are still useful downstream.
        """

        if not isinstance(event, platform_events.MessageReceivedEvent):
            return False
        bot_id = str(self.bot_account_id or "")
        if not bot_id:
            return False
        return str(event.sender.id) == bot_id

    async def _dispatch_event(self, event: platform_events.EBAEvent) -> None:
        """Deliver ``event`` to the legacy and unified listeners in turn."""

        if isinstance(event, platform_events.MessageReceivedEvent):
            self._dispatch_legacy(event)

        await self._dispatch_eba_event(event)

    def _dispatch_legacy(self, event: platform_events.MessageReceivedEvent) -> None:
        """Call a ``FriendMessage``/``GroupMessage`` listener when registered.

        Legacy listeners are synchronous callbacks in LangBot, so the legacy
        delivery does not await; exceptions are logged instead of aborting the
        EBA fan-out that follows.
        """

        try:
            legacy_event = event.to_legacy_event()
        except Exception:
            logger.warning("espl legacy event build failed:\n%s", traceback.format_exc())
            return

        callback = self.listeners.get(type(legacy_event))
        if callback is None:
            return
        result = callback(legacy_event, self)
        if asyncio.iscoroutine(result):
            asyncio.ensure_future(result)

    async def _dispatch_eba_event(self, event: platform_events.EBAEvent) -> None:
        """Call the most specific registered EBA listener."""

        for event_type in (
            type(event),
            platform_events.EBAEvent,
            platform_events.Event,
        ):
            callback = self.listeners.get(event_type)
            if callback is None:
                continue
            result = callback(event, self)
            if asyncio.iscoroutine(result):
                await result
            return

    # ── lifecycle ──────────────────────────────────────────────────────────

    async def run_async(self) -> None:
        """Start the ESPL transport and serve until :meth:`kill`."""

        from .transport import EsplTransport

        if self._transport is not None:
            await _log(self, "warning", "espl adapter already running")
            return

        transport = EsplTransport(self.config, self.logger, self._dispatch)
        self._transport = transport
        self._stopped = False
        # ``kill`` may run from another task (LangBot hot-reload); remember this
        # one so it can be cancelled instead of parking forever.
        self._run_task = asyncio.current_task()
        await transport.start()
        await _log(
            self,
            "info",
            f"espl adapter listening ({self.connection_mode}) on "
            f"{self.config.get('host')}:{self.config.get('port')}",
        )

        try:
            # The transport owns its own background tasks; this coroutine simply
            # parks until the adapter is killed.
            while not self._stopped:
                await asyncio.sleep(0.25)
        except asyncio.CancelledError:
            raise
        finally:
            await self._shutdown()

    async def _shutdown(self) -> None:
        transport = self._transport
        self._transport = None
        if transport is None:
            return
        try:
            await transport.stop()
        except Exception:
            await _log(
                self, "error", f"espl transport stop failed:\n{traceback.format_exc()}"
            )

    async def kill(self) -> bool:
        """Stop the transport and drop every listener.

        The parking loop in :meth:`run_async` is asked to exit rather than
        cancelled, so a caller awaiting ``run_async`` sees a normal return.
        """

        self._stopped = True
        task = self._run_task
        if task is not None and task is not asyncio.current_task() and not task.done():
            try:
                await asyncio.wait_for(asyncio.shield(task), 5.0)
            except asyncio.TimeoutError:
                task.cancel()
            except asyncio.CancelledError:
                pass
        await self._shutdown()
        self.listeners.clear()
        return True


__all__ = ["ADAPTER_NAME", "ADAPTER_VERSION", "EsplAdapter", "SUPPORTED_EVENTS"]

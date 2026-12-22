"""Public message API surface of the ESPL adapter.

ESPL v3 is a command-oriented bridge protocol: the adapter sends ``message``
frames carrying a ``message_chain`` and the bridge turns them into a platform
send. There is no message-edit primitive, which is why the streaming path here
degrades to one message per chunk.

Every public API that has no ESPL equivalent raises
:class:`NotSupportedError` with the API name — never a silent no-op.
"""

from __future__ import annotations

import inspect
import logging
import typing
from typing import Any, Mapping

from langbot_plugin.api.entities.builtin.platform import entities as platform_entities
from langbot_plugin.api.entities.builtin.platform import events as platform_events
from langbot_plugin.api.entities.builtin.platform import message as platform_message
from langbot_plugin.api.entities.builtin.platform.errors import NotSupportedError

from . import protocol
from .message_converter import EsplMessageConverter

logger = logging.getLogger(__name__)

#: Commands the E-SP-Line2 bridge understands (``adapters/xianyu/main.py``).
COMMAND_SEND_TEXT: typing.Final = "send_text"
COMMAND_SEND_IMAGE: typing.Final = "send_image"

#: Public APIs this mixin actually serves.
SUPPORTED_APIS: typing.Final[tuple[str, ...]] = (
    "send_message",
    "reply_message",
    "reply_message_chunk",
    "call_platform_api",
)


def _command_for(elements: list[Mapping[str, Any]]) -> str:
    """Choose the bridge command that can carry ``elements``.

    The bridge only exposes ``send_text`` and ``send_image``; a chain that is
    purely images uses the image command, anything else rides on ``send_text``
    with the full chain attached.
    """

    kinds = {str(element.get("type") or "") for element in elements}
    if kinds and kinds <= {"image", "source", "reply_to"} and "image" in kinds:
        return COMMAND_SEND_IMAGE
    return COMMAND_SEND_TEXT


def _first_image_url(elements: typing.Iterable[Mapping[str, Any]]) -> str:
    for element in elements:
        if str(element.get("type") or "") != "image":
            continue
        content = element.get("content")
        if isinstance(content, Mapping):
            url = content.get("url")
            if isinstance(url, str) and url:
                return url
    return ""


async def _log(host: Any, level: str, text: str) -> None:
    """Log through LangBot's async event logger, tolerating plain loggers."""

    target = getattr(host, "logger", None)
    handler = getattr(target, level, None) if target is not None else None
    if handler is None:
        (logger.info if level == "info" else logger.warning)(text)
        return
    try:
        result = handler(text)
    except TypeError:
        handler(text)
        return
    if inspect.isawaitable(result):
        await result


class EsplAPIMixin:
    """Send / reply APIs implemented on top of the ESPL transport.

    The mixin relies on the host class providing:

    ``logger``
        A logger with async ``info``/``warning``/``error`` methods.
    ``_connection_for(instance_id)``
        Returns a live :class:`~espl_adapter.transport.EsplConnection` or
        ``None``.
    ``bot_account_id``
        Optional sender id stamped on outbound frames.
    """

    logger: Any
    bot_account_id: str

    def _connection_for(self, instance_id: str = "") -> Any:
        raise NotImplementedError  # pragma: no cover - provided by the adapter

    # ── target resolution ──────────────────────────────────────────────────

    @staticmethod
    def _instance_of(message_source: Any) -> str:
        """Best-effort instance id for ``message_source``."""

        if message_source is None:
            return ""
        for attribute in ("instance_id", "adapter_id"):
            value = getattr(message_source, attribute, "")
            if isinstance(value, str) and value:
                return value
        raw = getattr(message_source, "source_platform_object", None)
        if isinstance(raw, Mapping):
            payload = raw.get("payload")
            if isinstance(payload, Mapping):
                value = payload.get("instance_id")
                if isinstance(value, str) and value:
                    return value
            value = raw.get("adapter_id")
            if isinstance(value, str):
                return value
        return ""

    @staticmethod
    def _chat_id_of(message_source: Any) -> str:
        chat_id = getattr(message_source, "chat_id", "")
        if isinstance(chat_id, (str, int)) and str(chat_id):
            return str(chat_id)
        raw = getattr(message_source, "source_platform_object", None)
        if isinstance(raw, Mapping):
            payload = raw.get("payload")
            body = payload if isinstance(payload, Mapping) else raw
            for key in ("conversation_id", "cid", "chat_id"):
                value = body.get(key)
                if isinstance(value, str) and value:
                    return value
        return ""

    # ── frame emission ─────────────────────────────────────────────────────

    async def _emit(
        self,
        *,
        instance_id: str,
        target_id: str,
        chain: platform_message.MessageChain,
        command_type: str = "",
        reply_to: str = "",
        extra: Mapping[str, Any] | None = None,
    ) -> platform_events.MessageResult:
        """Convert ``chain`` and send one ``message`` frame."""

        connection = self._connection_for(instance_id)
        if connection is None:
            raise NotSupportedError("send_message:no_live_connection")

        instance_id = instance_id or str(getattr(connection, "instance_id", "") or "")
        if not instance_id:
            # The gateway rejects outbound frames without a routable instance.
            raise NotSupportedError("send_message:missing_instance_id")
        if not target_id:
            # The bridge drops commands without a conversation/target.
            raise NotSupportedError("send_message:missing_target")

        elements = EsplMessageConverter.yiri2espl(chain)
        # ``Source``/``Quote`` are envelope-level facts, not wire elements the
        # bridge renders; strip them from the chain it receives.
        wire = [
            element
            for element in elements
            if str(element.get("type") or "") not in {"source", "reply_to"}
        ]
        command = command_type or _command_for(wire)

        frame = protocol.build_message_frame(
            instance_id=instance_id,
            command_type=command,
            conversation_id=target_id,
            target_id=target_id,
            sender_id=str(self.bot_account_id or ""),
            message_chain=wire,
            message_content=EsplMessageConverter.text_of(chain),
            adapter_id=getattr(connection, "adapter_id", ""),
        )
        payload = frame["payload"]
        if reply_to:
            payload["reply_to"] = reply_to
        if command == COMMAND_SEND_IMAGE:
            url = _first_image_url(wire)
            if url:
                payload["image_url"] = url
        if extra:
            payload.update(dict(extra))

        await connection.send_frame(frame)
        await _log(
            self, "info", f"espl sent {command} to {target_id} on instance {instance_id}"
        )
        return platform_events.MessageResult(
            raw={
                "frame_id": frame.get("id", ""),
                "command_type": command,
                "target_id": target_id,
                "instance_id": instance_id,
            }
        )

    # ── common API ─────────────────────────────────────────────────────────

    async def send_message(
        self,
        target_type: str,
        target_id: str,
        message: platform_message.MessageChain,
        instance_id: str = "",
    ) -> platform_events.MessageResult:
        """Send ``message`` to ``target_id`` proactively."""

        instance = instance_id or self._default_instance()
        return await self._emit(
            instance_id=instance,
            target_id=str(target_id),
            chain=message,
        )

    async def reply_message(
        self,
        message_source: platform_events.MessageEvent,
        message: platform_message.MessageChain,
        quote_origin: bool = False,
    ) -> platform_events.MessageResult:
        """Reply into the conversation ``message_source`` came from.

        ``quote_origin`` sets ``payload.reply_to`` to the source message id.
        """

        return await self._emit(
            instance_id=self._instance_of(message_source),
            target_id=self._chat_id_of(message_source),
            chain=message,
            reply_to=str(getattr(message_source, "message_id", "") or "")
            if quote_origin
            else "",
        )

    async def reply_message_chunk(
        self,
        message_source: platform_events.MessageEvent,
        bot_message: dict,
        message: platform_message.MessageChain,
        quote_origin: bool = False,
        is_final: bool = False,
    ) -> platform_events.MessageResult | None:
        """Deliver a streaming chunk.

        The bridge has no edit primitive, so each non-empty chunk is sent as its
        own message. The returned ``MessageResult`` is ``None`` for empty
        intermediate chunks.
        """

        if len(message) == 0:
            return None

        elements = EsplMessageConverter.yiri2espl(message)
        visible = [
            element
            for element in elements
            if str(element.get("type") or "") not in {"source", "reply_to"}
        ]
        if not visible:
            return None

        bot_message = bot_message if isinstance(bot_message, dict) else {}
        extra: dict[str, Any] = {}
        for key in ("msg_sequence", "sequence", "stream_id"):
            value = bot_message.get(key)
            if value not in (None, ""):
                extra[key] = value
        if is_final:
            extra["is_final"] = True

        return await self._emit(
            instance_id=self._instance_of(message_source),
            target_id=self._chat_id_of(message_source),
            chain=message,
            reply_to=str(getattr(message_source, "message_id", "") or "")
            if quote_origin
            else "",
            extra=extra,
        )

    # ── capability probes ──────────────────────────────────────────────────

    async def is_muted(self, group_id: int | str | None = None) -> bool:
        """ESPL exposes no mute state, so the bot is never reported muted."""

        return False

    async def is_stream_output_supported(self) -> bool:
        """No edit API, so streaming is chunked sends rather than in-place edits."""

        return False

    def get_supported_apis(self) -> list[str]:
        """APIs this adapter serves."""

        return list(SUPPORTED_APIS)

    # ── explicit non-support ───────────────────────────────────────────────

    async def edit_message(
        self,
        chat_type: str,
        chat_id: typing.Union[int, str],
        message_id: typing.Union[int, str],
        new_content: platform_message.MessageChain,
    ) -> None:
        raise NotSupportedError("edit_message")

    async def delete_message(
        self,
        chat_type: str,
        chat_id: typing.Union[int, str],
        message_id: typing.Union[int, str],
    ) -> None:
        raise NotSupportedError("delete_message")

    async def forward_message(
        self,
        from_chat_type: str,
        from_chat_id: typing.Union[int, str],
        message_id: typing.Union[int, str],
        to_chat_type: str,
        to_chat_id: typing.Union[int, str],
    ) -> platform_events.MessageResult:
        raise NotSupportedError("forward_message")

    async def get_message(
        self,
        chat_type: str,
        chat_id: typing.Union[int, str],
        message_id: typing.Union[int, str],
    ) -> platform_events.MessageReceivedEvent:
        raise NotSupportedError("get_message")

    async def get_group_info(
        self, group_id: typing.Union[int, str]
    ) -> platform_entities.UserGroup:
        raise NotSupportedError("get_group_info")

    async def get_group_list(self) -> list[platform_entities.UserGroup]:
        raise NotSupportedError("get_group_list")

    async def get_group_member_list(
        self, group_id: typing.Union[int, str]
    ) -> list[platform_entities.UserGroupMember]:
        raise NotSupportedError("get_group_member_list")

    async def get_group_member_info(
        self,
        group_id: typing.Union[int, str],
        user_id: typing.Union[int, str],
    ) -> platform_entities.UserGroupMember:
        raise NotSupportedError("get_group_member_info")

    async def set_group_name(
        self, group_id: typing.Union[int, str], name: str
    ) -> None:
        raise NotSupportedError("set_group_name")

    async def mute_member(
        self,
        group_id: typing.Union[int, str],
        user_id: typing.Union[int, str],
        duration: int = 0,
    ) -> None:
        raise NotSupportedError("mute_member")

    async def unmute_member(
        self, group_id: typing.Union[int, str], user_id: typing.Union[int, str]
    ) -> None:
        raise NotSupportedError("unmute_member")

    async def kick_member(
        self, group_id: typing.Union[int, str], user_id: typing.Union[int, str]
    ) -> None:
        raise NotSupportedError("kick_member")

    async def leave_group(self, group_id: typing.Union[int, str]) -> None:
        raise NotSupportedError("leave_group")

    async def get_user_info(
        self, user_id: typing.Union[int, str]
    ) -> platform_entities.User:
        raise NotSupportedError("get_user_info")

    async def get_friend_list(self) -> list[platform_entities.User]:
        raise NotSupportedError("get_friend_list")

    async def approve_friend_request(
        self,
        request_id: typing.Union[int, str],
        approve: bool = True,
        remark: typing.Optional[str] = None,
    ) -> None:
        raise NotSupportedError("approve_friend_request")

    async def approve_group_invite(
        self, request_id: typing.Union[int, str], approve: bool = True
    ) -> None:
        raise NotSupportedError("approve_group_invite")

    async def upload_file(self, file_data: bytes, filename: str) -> str:
        raise NotSupportedError("upload_file")

    async def get_file_url(self, file_id: str) -> str:
        raise NotSupportedError("get_file_url")

    # ── pass-through ───────────────────────────────────────────────────────

    async def call_platform_api(self, action: str, params: dict = {}) -> dict:
        """Dispatch a platform-specific action through ``PLATFORM_API_MAP``."""

        from .platform_api import PLATFORM_API_MAP

        handler = PLATFORM_API_MAP.get(action)
        if handler is None:
            raise NotSupportedError(f"call_platform_api:{action}")
        return await handler(self, dict(params or {}))


__all__ = ["COMMAND_SEND_IMAGE", "COMMAND_SEND_TEXT", "EsplAPIMixin", "SUPPORTED_APIS"]

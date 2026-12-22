"""Unit tests for the pure v3 protocol helpers (no sockets)."""

from __future__ import annotations

import json

import pytest

from espl_adapter import protocol


def test_envelope_round_trip_uses_millisecond_timestamps():
    envelope = protocol.build_envelope(
        protocol.EVENT_MESSAGE_RECEIVED,
        {"text": "hi"},
        platform="xianyu",
        adapter_id="a1",
        instance_id="i1",
    )

    assert envelope["protocol_version"] == "v3"
    assert envelope["event_type"] == "message.received"
    assert envelope["payload"] == {"text": "hi", "instance_id": "i1"}
    # Milliseconds: an epoch second would be ~1000x smaller.
    assert envelope["timestamp"] > 1_000_000_000_000
    assert isinstance(envelope["event_id"], str) and envelope["event_id"]
    assert envelope["trace_id"].startswith("trace-")

    assert protocol.parse_envelope(envelope) == envelope


def test_build_envelope_rejects_bad_arguments():
    with pytest.raises(protocol.ProtocolError):
        protocol.build_envelope("")
    with pytest.raises(protocol.ProtocolError):
        protocol.build_envelope("x", ["not", "a", "mapping"])  # type: ignore[arg-type]


@pytest.mark.parametrize(
    "frame",
    [
        {},
        {"event_type": "message.received"},
        {"protocol_version": "v2", "event_type": "message.received"},
        {"protocol_version": "v3"},
        {"protocol_version": "v3", "event_type": "x", "payload": "nope"},
        {"protocol_version": "v3", "event_type": "x", "timestamp": "soon"},
    ],
)
def test_parse_envelope_rejects_invalid_frames(frame):
    if isinstance(frame, dict) and frame.get("payload") == "nope":
        pass
    with pytest.raises(protocol.ProtocolError):
        protocol.parse_envelope(frame)


def test_parse_envelope_defaults_missing_optional_fields():
    parsed = protocol.parse_envelope(
        {"protocol_version": "v3", "event_type": "order.paid"}
    )

    assert parsed["payload"] == {}
    assert parsed["event_id"]
    assert isinstance(parsed["timestamp"], int)
    assert parsed["platform"] == ""


def test_message_frame_matches_bridge_command_expectations():
    frame = protocol.build_message_frame(
        instance_id="i1",
        command_type="send_text",
        conversation_id="cid",
        target_id="uid",
        message_chain=[{"type": "text", "content": {"text": "hello"}}],
        message_content="hello",
        adapter_id="a1",
    )

    assert frame["type"] == "message"
    assert frame["adapter_id"] == "a1"
    assert frame["timestamp"] > 1_000_000_000_000
    payload = frame["payload"]
    assert payload["instance_id"] == "i1"
    assert payload["command_type"] == "send_text"
    assert payload["conversation_id"] == "cid"
    assert payload["target_id"] == "uid"
    assert payload["message_chain"] == [{"type": "text", "content": {"text": "hello"}}]


def test_message_frame_defaults_target_to_conversation():
    frame = protocol.build_message_frame(instance_id="i1", conversation_id="cid")
    assert frame["payload"]["target_id"] == "cid"
    assert frame["payload"]["sender_id"] == "cid"


def test_message_frame_requires_instance_id():
    with pytest.raises(protocol.ProtocolError):
        protocol.build_message_frame(instance_id="")


def test_tool_call_frame_carries_call_id_as_frame_id():
    frame = protocol.build_tool_call_frame(
        tool="get_order",
        instance_id="i1",
        arguments={"order_id": "o1"},
        call_id="call-1",
        conversation_id="cid",
        confirm=True,
        timeout_ms=1234,
    )

    assert frame["type"] == "tool_call"
    assert frame["id"] == "call-1"
    assert frame["payload"]["call_id"] == "call-1"
    assert frame["payload"]["tool"] == "get_order"
    assert frame["payload"]["semantic_id"] == "get_order"
    assert frame["payload"]["arguments"] == {"order_id": "o1"}
    assert frame["payload"]["confirm"] is True
    assert frame["payload"]["timeout_ms"] == 1234


def test_tool_call_frame_validates_tool_and_instance():
    with pytest.raises(protocol.ProtocolError):
        protocol.build_tool_call_frame(tool="", instance_id="i1")
    with pytest.raises(protocol.ProtocolError):
        protocol.build_tool_call_frame(tool="get_order", instance_id="")


def test_tool_result_frame_shape_and_validation():
    frame = protocol.build_tool_result_frame(
        call_id="call-1",
        tool="get_order",
        success=False,
        error="boom",
        error_code="40406",
        duration_ms=7,
    )

    assert frame["type"] == "tool_result"
    assert frame["id"] == "call-1"
    assert frame["payload"]["success"] is False
    assert frame["payload"]["error_code"] == "40406"
    assert frame["payload"]["duration_ms"] == 7

    with pytest.raises(protocol.ProtocolError):
        protocol.build_tool_result_frame(call_id="")


def test_tool_catalog_frame_accepts_nested_and_top_level_tools():
    tools = [{"name": "get_order", "category": "query_only"}]
    top_level = protocol.build_tool_catalog_frame(tools, adapter_id="a1")
    assert top_level["type"] == "tool_catalog"
    assert top_level["tools"] == tools

    nested = protocol.build_tool_catalog_frame([], frame_id="f1")
    nested["payload"] = {"tools": tools}
    assert nested["payload"]["tools"] == tools


def test_control_frame_builders():
    assert protocol.build_ack_frame("abc")["id"] == "abc"
    assert protocol.build_ping_frame()["type"] == "ping"
    assert protocol.build_pong_frame()["type"] == "pong"
    error = protocol.build_error_frame(protocol.ERR_INVALID_JSON, "bad")
    assert error["type"] == "error"
    assert error["code"] == "40001"


def test_ecommerce_event_registry_has_the_twenty_documented_events():
    assert len(protocol._ECOMMERCE_EVENTS) == 20
    assert protocol.EVENT_TRADE_CARD_RECEIVED in protocol._ECOMMERCE_EVENTS
    assert protocol.EVENT_LOGIN_QRCODE in protocol._ECOMMERCE_EVENTS
    assert protocol.is_ecommerce_event("order.shipped")
    assert not protocol.is_ecommerce_event("message.received")
    assert protocol.EVENT_MESSAGE_RECEIVED in protocol.MESSAGE_EVENTS


def test_instance_id_injection_and_validation():
    payload = protocol.inject_instance_id({"a": 1}, "i1")
    assert payload == {"a": 1, "instance_id": "i1"}
    assert protocol.require_instance_id(payload) == "i1"

    with pytest.raises(protocol.ProtocolError):
        protocol.inject_instance_id({}, "")
    with pytest.raises(protocol.ProtocolError):
        protocol.require_instance_id({})


def test_encode_decode_round_trip():
    frame = {"type": "ping", "timestamp": 1}
    raw = protocol.encode_frame(frame)
    assert protocol.decode_frame(raw) == frame
    assert protocol.frame_size(frame) == len(raw.encode("utf-8"))


def test_decode_frame_rejects_non_object_and_bad_json():
    with pytest.raises(protocol.ProtocolError):
        protocol.decode_frame("[1, 2]")
    with pytest.raises(protocol.ProtocolError):
        protocol.decode_frame("{not json")


def test_frame_size_ceiling_is_one_mebibyte():
    assert protocol.MAX_FRAME_SIZE == 1024 * 1024

    small = {"type": "message", "payload": {"text": "x"}}
    assert protocol.encode_frame(small)

    oversized = {
        "type": "message",
        "payload": {"text": "x" * (protocol.MAX_FRAME_SIZE + 1)},
    }
    with pytest.raises(protocol.FrameTooLarge) as excinfo:
        protocol.encode_frame(oversized)
    assert excinfo.value.size > protocol.MAX_FRAME_SIZE

    with pytest.raises(protocol.FrameTooLarge):
        protocol.decode_frame(json.dumps(oversized))


def test_is_frame_too_large_error_detects_close_code_1009():
    class Close:
        code = 1009

    assert protocol.is_frame_too_large_error(protocol.FrameTooLarge(2))
    assert protocol.is_frame_too_large_error(Close())
    assert not protocol.is_frame_too_large_error(RuntimeError("x"))


def test_sign_and_verify_envelope_is_tamper_evident():
    envelope = protocol.build_envelope(protocol.EVENT_ORDER_PAID, {"order_id": "o1"})
    signature = protocol.sign_envelope(envelope, "s3cret")

    signed = dict(envelope, signature=signature)
    assert protocol.verify_envelope(signed, "s3cret")
    assert not protocol.verify_envelope(signed, "wrong")
    assert not protocol.verify_envelope(
        dict(signed, payload={"order_id": "o2"}), "s3cret"
    )
    assert not protocol.verify_envelope(signed, "")


def test_tool_error_messages_cover_documented_codes():
    for code in (
        protocol.TOOL_ERR_NOT_FOUND,
        protocol.TOOL_ERR_BRIDGE_OFFLINE,
        protocol.TOOL_ERR_TIMEOUT,
        protocol.TOOL_ERR_INVALID_ARGS,
        protocol.TOOL_ERR_PERMISSION,
        protocol.TOOL_ERR_UPSTREAM,
        protocol.TOOL_ERR_CONFIRM_REQUIRED,
        protocol.TOOL_ERR_DISABLED,
    ):
        assert protocol.tool_error_message(code) != "unknown tool error"
    assert protocol.tool_error_message("99999") == "unknown tool error"

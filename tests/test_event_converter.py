"""Offline tests for the ESPL envelope -> EBA event converter."""

from __future__ import annotations

import pytest

from langbot_plugin.api.entities.builtin.platform import entities as platform_entities
from langbot_plugin.api.entities.builtin.platform import events as platform_events
from langbot_plugin.api.entities.builtin.platform import message as platform_message

from espl_adapter import protocol
from espl_adapter.event_converter import EnvelopeEventConverter


def _converter(**kwargs) -> EnvelopeEventConverter:
    return EnvelopeEventConverter(adapter_name="espl-test", bot_uuid="bot-1", **kwargs)


def _envelope(event_type: str, payload: dict) -> dict:
    return protocol.build_envelope(
        event_type,
        payload,
        platform="xianyu",
        adapter_id="adapter-1",
        instance_id="instance-1",
    )


# ── message events ─────────────────────────────────────────────────────────


def test_message_received_maps_to_unified_message_event():
    event = _converter().convert(
        _envelope(
            protocol.EVENT_MESSAGE_RECEIVED,
            {
                "id": "msg-1",
                "conversation_id": "conv-1",
                "sender": {"id": "user-1", "name": "买家A"},
                "message_chain": [
                    {"type": "text", "content": {"text": "还有货吗？"}},
                    {"type": "image", "content": {"url": "https://img/1.png"}},
                ],
            },
        )
    )

    assert isinstance(event, platform_events.MessageReceivedEvent)
    assert event.type == "message.received"
    assert event.adapter_name == "espl-test"
    assert event.bot_uuid == "bot-1"
    assert event.message_id == "msg-1"
    assert event.chat_id == "conv-1"
    assert event.chat_type is platform_entities.ChatType.PRIVATE
    assert event.sender.id == "user-1"
    assert event.sender.nickname == "买家A"

    components = event.message_chain.root
    assert isinstance(components[0], platform_message.Source)
    assert components[0].id == "msg-1"
    assert [type(c) for c in components[1:]] == [platform_message.Plain, platform_message.Image]
    assert components[1].text == "还有货吗？"


def test_message_received_keeps_the_raw_envelope_out_of_the_public_path():
    envelope = _envelope(
        protocol.EVENT_MESSAGE_RECEIVED,
        {"id": "m1", "message_chain": [{"type": "text", "content": {"text": "x"}}]},
    )
    event = _converter().convert(envelope)

    assert event.source_platform_object["payload"]["message_chain"][0]["type"] == "text"
    # The wire element dict must not be the object handed to listeners.
    assert event.message_chain.root[1].type == "Plain"


def test_group_chat_type_carries_a_group_entity():
    event = _converter().convert(
        _envelope(
            protocol.EVENT_MESSAGE_RECEIVED,
            {
                "chat_type": "group",
                "conversation_id": "g-1",
                "sender": {"id": "u1"},
                "message_chain": [{"type": "text", "content": {"text": "hi"}}],
            },
        )
    )

    assert event.chat_type is platform_entities.ChatType.GROUP
    assert isinstance(event.group, platform_entities.UserGroup)
    assert event.group.id == "g-1"


def test_message_without_a_conversation_falls_back_to_the_sender_id():
    event = _converter().convert(
        _envelope(
            protocol.EVENT_MESSAGE_RECEIVED,
            {"sender": {"id": "u1"}, "message_chain": [{"type": "text", "content": {"text": "x"}}]},
        )
    )

    assert event.chat_id == "u1"


def test_empty_message_received_still_produces_an_event():
    event = _converter().convert(_envelope(protocol.EVENT_MESSAGE_RECEIVED, {}))

    assert isinstance(event, platform_events.MessageReceivedEvent)
    assert len(event.message_chain.root) == 1  # Source only


# ── commerce events ────────────────────────────────────────────────────────


@pytest.mark.parametrize("event_type", sorted(protocol._ECOMMERCE_EVENTS))
def test_every_commerce_event_maps_to_a_platform_specific_event(event_type):
    event = _converter().convert(
        _envelope(event_type, {"order_id": "o-1", "item_id": "i-1"})
    )

    assert isinstance(event, platform_events.PlatformSpecificEvent)
    assert event.type == "platform.specific"
    assert event.action == event_type.split(".", 1)[1]
    assert event.data["event_type"] == event_type
    assert event.source_platform_object["event_type"] == event_type


@pytest.mark.parametrize("event_type", sorted(protocol._ECOMMERCE_EVENTS))
def test_commerce_event_data_stays_compact(event_type):
    payload = {
        "order_id": "o-1",
        "tracking_no": "SF123",
        "nested": {"deep": {"deeper": {"deepest": {"x": 1}}}},
        "huge": list(range(200)),
    }
    event = _converter().convert(_envelope(event_type, payload))

    assert "nested" not in event.data
    assert event.data["instance_id"] == "instance-1"
    for key, value in event.data.items():
        assert isinstance(value, (str, int, float, bool, list, dict, type(None))), key


def test_order_paid_keeps_the_documented_fields():
    event = _converter().convert(
        _envelope(
            protocol.EVENT_ORDER_PAID,
            {"order_id": "o-1", "amount": 79.9, "currency": "CNY", "status": "paid"},
        )
    )

    assert event.action == "paid"
    assert event.data == {
        "event_type": "order.paid",
        "instance_id": "instance-1",
        "order_id": "o-1",
        "amount": 79.9,
        "currency": "CNY",
        "status": "paid",
    }


def test_trade_card_event_carries_the_card_payload():
    event = _converter().convert(
        _envelope(
            protocol.EVENT_TRADE_CARD_RECEIVED,
            {
                "cid": "cid-1",
                "card": {"content_type": 26, "target_url": "fleamarket://order_detail?id=1"},
            },
        )
    )

    assert event.action == "card.received"
    assert event.data["cid"] == "cid-1"
    assert event.data["card"]["target_url"] == "fleamarket://order_detail?id=1"


def test_lifecycle_message_event_without_content_degrades_to_platform_event():
    event = _converter().convert(
        _envelope(protocol.EVENT_MESSAGE_FAILED, {"message_id": "m1", "reason": "offline"})
    )

    assert isinstance(event, platform_events.PlatformSpecificEvent)
    assert event.action == "failed"


def test_lifecycle_message_event_with_content_still_uses_the_message_path():
    event = _converter().convert(
        _envelope(
            protocol.EVENT_MESSAGE_SENT,
            {"id": "m1", "message_chain": [{"type": "text", "content": {"text": "x"}}]},
        )
    )

    assert isinstance(event, platform_events.MessageReceivedEvent)


# ── unmappable / helper behaviour ──────────────────────────────────────────


def test_unknown_event_type_returns_none_and_counts():
    converter = _converter()

    assert converter.convert(_envelope("nope.unknown", {})) is None
    assert converter.convert(_envelope("nope.unknown", {})) is None
    assert converter.unknown_event_count == 2
    assert converter.converted_event_count == 0
    assert converter.stats() == {"converted": 0, "unknown": 2, "invalid": 0}


def test_malformed_envelopes_are_counted_as_invalid():
    converter = _converter()

    assert converter.convert({}) is None
    assert converter.convert({"event_type": ""}) is None
    assert converter.invalid_event_count == 2
    assert converter.unknown_event_count == 0


def test_unknown_event_type_counter_resets_between_instances():
    first = _converter()
    first.convert(_envelope("nope.unknown", {}))

    assert _converter().unknown_event_count == 0


def test_instance_helper_reads_payload_instance_id():
    envelope = _envelope(protocol.EVENT_ORDER_PAID, {"order_id": "o1"})

    assert EnvelopeEventConverter.instance_id_of(envelope) == "instance-1"


def test_instance_helper_degrades_to_adapter_id():
    envelope = _envelope(protocol.EVENT_ORDER_PAID, {"order_id": "o1"})
    del envelope["payload"]["instance_id"]

    assert EnvelopeEventConverter.instance_id_of(envelope) == "adapter-1"


def test_instance_helper_degrades_to_the_caller_fallback():
    envelope = {"event_type": "order.paid", "payload": {}, "adapter_id": ""}

    assert EnvelopeEventConverter.instance_id_of(envelope, "fallback") == "fallback"


def test_commerce_event_survives_a_missing_instance_id():
    envelope = _envelope(protocol.EVENT_ORDER_PAID, {"order_id": "o1"})
    del envelope["payload"]["instance_id"]
    envelope["adapter_id"] = ""

    event = _converter().convert(envelope)

    assert isinstance(event, platform_events.PlatformSpecificEvent)
    assert "instance_id" not in event.data
    assert event.data["order_id"] == "o1"


def test_event_type_falls_back_to_payload_event_type():
    envelope = {"event_type": "", "payload": {"event_type": "order.paid"}}

    assert EnvelopeEventConverter.event_type_of(envelope) == "order.paid"
    assert isinstance(_converter().convert(envelope), platform_events.PlatformSpecificEvent)


def test_converter_stamps_the_configured_identity():
    converter = _converter()
    event = converter.convert(_envelope(protocol.EVENT_ITEM_OFF_SHELF, {"item_id": "i1"}))

    assert event.adapter_name == "espl-test"
    assert event.bot_uuid == "bot-1"


@pytest.mark.asyncio
async def test_async_alias_matches_the_sync_convert():
    converter = _converter()
    envelope = _envelope(protocol.EVENT_ADDRESS_DEFAULT, {"poi_id": "p1"})

    event = await converter.target2yiri(envelope)

    assert event.action == "default"
    assert event.data["poi_id"] == "p1"

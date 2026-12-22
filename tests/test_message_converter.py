"""Offline tests for the bidirectional ESPL message converter."""

from __future__ import annotations

import datetime
import logging

import pytest

from langbot_plugin.api.entities.builtin.platform import message as platform_message

from espl_adapter.message_converter import EsplMessageConverter


def _payload(*elements, **extra):
    return {"id": "msg-1", "timestamp": 1730000000000, "message_chain": list(elements), **extra}


def _element(element_type: str, **content):
    return {"type": element_type, "content": content}


# ── ESPL -> LangBot ────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    ("element", "expected"),
    [
        (_element("text", text="hi"), platform_message.Plain),
        (_element("image", url="https://img/1.png"), platform_message.Image),
        (_element("audio", url="https://cdn/a.mp3"), platform_message.Voice),
        (_element("video", url="https://cdn/v.mp4"), platform_message.File),
        (_element("file", url="https://cdn/f.pdf", name="f.pdf"), platform_message.File),
        (_element("emoji", emoji="😀"), platform_message.Plain),
        (_element("mention", user_id="u9", username="B"), platform_message.At),
        (_element("mention", user_id="all"), platform_message.AtAll),
        (_element("product_card", item_id="i1", title="键盘"), platform_message.Plain),
        (_element("order_info", order_id="o1"), platform_message.Plain),
        (_element("inquiry", question="有货吗"), platform_message.Plain),
        (_element("logistics", order_id="o1", tracking_no="SF1"), platform_message.Plain),
        (_element("activity", activity_id="a1"), platform_message.Plain),
        (_element("trade_card", target_url="fleamarket://x"), platform_message.Plain),
        (_element("location", name="仓库"), platform_message.Plain),
        (_element("unknown_thing", text=""), platform_message.Plain),
    ],
)
def test_every_inbound_element_type_maps_to_a_public_component(element, expected):
    chain = EsplMessageConverter.espl2yiri(_payload(element))

    assert isinstance(chain.root[0], platform_message.Source)
    assert isinstance(chain.root[1], expected)


def test_source_leads_the_chain_and_carries_the_message_id():
    chain = EsplMessageConverter.espl2yiri(
        _payload(_element("text", text="hi"), _element("image", url="https://i/1.png"))
    )

    assert isinstance(chain.root[0], platform_message.Source)
    assert chain.root[0].id == "msg-1"
    assert isinstance(chain.root[0].time, datetime.datetime)
    assert chain.message_id == "msg-1"


def test_source_timestamp_is_normalised_from_milliseconds():
    chain = EsplMessageConverter.espl2yiri(_payload(_element("text", text="hi")))

    assert chain.root[0].time.year == 2024


def test_source_time_falls_back_to_now_when_absent():
    chain = EsplMessageConverter.espl2yiri({"id": "m1", "message_chain": []})

    assert (datetime.datetime.now() - chain.root[0].time).total_seconds() < 60


def test_chain_order_is_preserved():
    chain = EsplMessageConverter.espl2yiri(
        _payload(
            _element("text", text="a"),
            _element("image", url="https://i/1.png"),
            _element("mention", user_id="u1"),
            _element("text", text="b"),
        )
    )

    assert [type(c).__name__ for c in chain] == ["Source", "Plain", "Image", "At", "Plain"]
    assert chain.root[1].text == "a"
    assert chain.root[4].text == "b"


def test_audio_maps_duration_seconds_and_accepts_xianyu_field_names():
    chain = EsplMessageConverter.espl2yiri(
        _payload(_element("audio", audio_url="https://cdn/a.mp3", duration_ms=4200))
    )

    voice = chain.root[1]
    assert isinstance(voice, platform_message.Voice)
    assert voice.url == "https://cdn/a.mp3"
    assert voice.length == 4


def test_at_all_variants_are_recognised():
    for marker in ("all", "*", "AtAll"):
        chain = EsplMessageConverter.espl2yiri(_payload(_element("mention", user_id=marker)))
        assert isinstance(chain.root[1], platform_message.AtAll)


def test_mention_without_a_target_becomes_at_all():
    chain = EsplMessageConverter.espl2yiri(_payload(_element("mention")))

    assert isinstance(chain.root[1], platform_message.AtAll)


def test_product_card_description_keeps_title_price_and_url():
    chain = EsplMessageConverter.espl2yiri(
        _payload(
            _element(
                "product_card",
                item_id="i1",
                title="机械键盘",
                price=199.0,
                currency="CNY",
                stock=3,
                detail_url="https://item/1",
            )
        )
    )

    text = chain.root[1].text
    assert "机械键盘" in text
    assert "199.0" in text
    assert "库存 3" in text
    assert "https://item/1" in text


def test_order_info_description_keeps_status_and_amount():
    chain = EsplMessageConverter.espl2yiri(_payload(_element("order_info", order_id="o1", status="paid", amount=12.5)))

    text = chain.root[1].text
    assert "o1" in text and "paid" in text and "12.5" in text


def test_nested_source_and_reply_to_elements_are_kept():
    chain = EsplMessageConverter.espl2yiri(
        _payload(
            _element("source", message_id="orig-1"),
            _element("reply_to", message_id="orig-2"),
        )
    )

    assert [type(c).__name__ for c in chain] == ["Source", "Source", "Quote"]
    assert chain.root[2].id == "orig-2"


def test_unknown_element_with_text_content_keeps_the_text():
    chain = EsplMessageConverter.espl2yiri(_payload(_element("mystery", text="raw")))

    assert chain.root[1].text == "raw"


def test_payload_may_be_a_bare_element_list():
    chain = EsplMessageConverter.espl2yiri([_element("text", text="hi")])

    assert chain.root[0].id == "-1"
    assert isinstance(chain.root[1], platform_message.Plain)


def test_bare_string_content_is_treated_as_text():
    chain = EsplMessageConverter.espl2yiri({"id": "m1", "message_chain": [{"type": "text", "content": "hi"}]})

    assert chain.root[1].text == "hi"


# ── LangBot -> ESPL ────────────────────────────────────────────────────────


def _chain(*components):
    return platform_message.MessageChain(list(components))


@pytest.mark.parametrize(
    ("component", "element_type"),
    [
        (platform_message.Plain(text="hi"), "text"),
        (platform_message.At(target="u1", display="B"), "mention"),
        (platform_message.AtAll(), "mention"),
        (platform_message.Image(url="https://i/1.png"), "image"),
        (platform_message.Voice(url="https://cdn/a.mp3"), "audio"),
        (platform_message.File(url="https://cdn/f.pdf", name="f.pdf"), "file"),
        (
            platform_message.Source(id="m1", time=datetime.datetime.fromtimestamp(1730000000)),
            "source",
        ),
        (
            platform_message.Quote(id="m0", origin=platform_message.MessageChain([])),
            "reply_to",
        ),
        (platform_message.Face(face_name="笑"), "emoji"),
    ],
)
def test_every_outbound_component_maps_to_a_wire_element(component, element_type):
    elements = EsplMessageConverter.yiri2espl(_chain(component))

    assert len(elements) == 1
    assert elements[0]["type"] == element_type


def test_at_round_trips_both_directions():
    elements = EsplMessageConverter.yiri2espl(_chain(platform_message.At(target="u1", display="B")))

    assert elements[0]["content"] == {"user_id": "u1", "username": "B"}
    assert isinstance(EsplMessageConverter.espl2yiri(_payload(elements[0])).root[1], platform_message.At)


def test_at_all_round_trips_both_directions():
    elements = EsplMessageConverter.yiri2espl(_chain(platform_message.AtAll()))

    assert elements[0]["content"]["user_id"] == "all"
    assert isinstance(
        EsplMessageConverter.espl2yiri(_payload(elements[0])).root[1],
        platform_message.AtAll,
    )


def test_quote_becomes_reply_to():
    element = EsplMessageConverter.yiri2espl(
        _chain(platform_message.Quote(id="m0", origin=platform_message.MessageChain([])))
    )[0]

    assert element == {"type": "reply_to", "content": {"message_id": "m0"}}


def test_face_becomes_emoji():
    element = EsplMessageConverter.yiri2espl(_chain(platform_message.Face(face_name="微笑")))[0]

    assert element == {"type": "emoji", "content": {"emoji": "微笑"}}


def test_outbound_order_is_preserved():
    elements = EsplMessageConverter.yiri2espl(
        _chain(
            platform_message.Plain(text="a"),
            platform_message.Image(url="https://i/1.png"),
            platform_message.Plain(text="b"),
            platform_message.At(target="u1"),
        )
    )

    assert [element["type"] for element in elements] == ["text", "image", "text", "mention"]


def test_mixed_chain_round_trips_the_visible_components():
    original = _chain(
        platform_message.Plain(text="你好"),
        platform_message.Image(url="https://i/1.png"),
        platform_message.AtAll(),
    )

    back = EsplMessageConverter.espl2yiri(
        {"id": "m1", "message_chain": EsplMessageConverter.yiri2espl(original)}
    )

    assert [type(c).__name__ for c in back] == ["Source", "Plain", "Image", "AtAll"]
    assert back.root[1].text == "你好"


def test_forward_degrades_to_plain_without_raising(caplog):
    forward = platform_message.Forward(
        node_list=[platform_message.ForwardMessageNode(sender_name="A")]
    )
    with caplog.at_level(logging.WARNING):
        elements = EsplMessageConverter.yiri2espl(_chain(forward))

    assert elements[0]["type"] == "text"
    assert "Chat history" in elements[0]["content"]["text"]
    assert any("Forward" in record.message for record in caplog.records)


def test_unsupported_component_degrades_to_plain_and_warns(caplog):
    unknown = platform_message.Unknown(text="??")
    with caplog.at_level(logging.WARNING):
        elements = EsplMessageConverter.yiri2espl(_chain(unknown))

    assert elements == [{"type": "text", "content": {"text": str(unknown)}}]
    assert any("no ESPL mapping" in record.message for record in caplog.records)


def test_local_paths_are_accepted_instead_of_urls():
    elements = EsplMessageConverter.yiri2espl(_chain(platform_message.Image(path="/tmp/a.png")))

    assert elements[0]["content"]["url"] == "/tmp/a.png"


# ── helpers ────────────────────────────────────────────────────────────────


def test_reply_target_reads_the_quote():
    chain = _chain(
        platform_message.Plain(text="x"),
        platform_message.Quote(id="m0", origin=platform_message.MessageChain([])),
    )

    assert EsplMessageConverter.reply_target(chain) == "m0"
    assert EsplMessageConverter.reply_target(_chain(platform_message.Plain(text="x"))) == ""


def test_text_of_concatenates_plain_components_only():
    chain = _chain(
        platform_message.Plain(text="a"),
        platform_message.Image(url="https://i/1.png"),
        platform_message.Plain(text="b"),
    )

    assert EsplMessageConverter.text_of(chain) == "ab"

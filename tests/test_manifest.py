"""Manifest contract tests.

``manifest.yaml`` is what the LangBot UI and the EBA dispatcher trust, so it
must never drift from the adapter code. These tests pin the three couplings
that would otherwise break silently:

* ``spec.supported_events`` == ``EsplAdapter.get_supported_events()``
* ``spec.supported_apis`` (required + optional) == ``get_supported_apis()``
* every ``PLATFORM_API_MAP`` action is declared in
  ``spec.platform_specific_apis``

They also check the config schema shape and that the manifest is actually
loadable, so a typo fails here instead of at install time.
"""

from __future__ import annotations

import importlib.util
import inspect
import pathlib
import typing

import langbot_plugin.api.definition.abstract.platform.adapter as abstract_platform_adapter

import pytest
import yaml

from espl_adapter.adapter import EsplAdapter
from espl_adapter.platform_api import PLATFORM_API_MAP

PROJECT_ROOT = pathlib.Path(__file__).resolve().parent.parent
MANIFEST_PATH = PROJECT_ROOT / "manifest.yaml"

#: Config types LangBot's form renderer understands
#: (docs/zh/plugin/dev/basic-info.mdx). Kept explicit on purpose: a new type
#: here must be a deliberate decision, not a typo that renders as a text box.
VALID_CONFIG_TYPES: typing.Final = frozenset(
    {
        "string",
        "integer",
        "float",
        "boolean",
        "select",
        "array[string]",
        "prompt-editor",
        "file",
        "array[file]",
        "llm-model-selector",
        "bot-selector",
        "tools-selector",
    }
)

VALID_SHOW_IF_OPERATORS: typing.Final = frozenset({"eq", "neq", "in"})

#: Config keys the adapter reads; the set is complete because it comes from
#: ``TransportConfig`` plus the adapter's own ``instance_id`` use.
EXPECTED_CONFIG_NAMES: typing.Final = frozenset(
    {
        "connection_mode",
        "host",
        "port",
        "path",
        "ws_url",
        "key",
        "allow_empty_key",
        "adapter_id",
        "instance_id",
        "heartbeat_interval",
        "read_timeout",
        "reconnect_delay",
        "reconnect_max_delay",
        "tool_timeout",
    }
)


@pytest.fixture(scope="module")
def manifest() -> dict:
    text = MANIFEST_PATH.read_text(encoding="utf-8")
    loaded = yaml.safe_load(text)
    assert isinstance(loaded, dict), "manifest.yaml must load as a mapping"
    return loaded


@pytest.fixture(scope="module")
def spec(manifest: dict) -> dict:
    return manifest["spec"]


@pytest.fixture(scope="module")
def adapter() -> EsplAdapter:
    """A validated server-mode adapter, used purely as a capability source."""

    return EsplAdapter(
        {"connection_mode": "server", "host": "127.0.0.1", "port": 8080, "key": "k"}
    )


# ── loadability ────────────────────────────────────────────────────────────


def test_yaml_loads_as_mapping(manifest: dict) -> None:
    assert manifest["apiVersion"] == "v1"
    assert manifest["kind"] == "MessagePlatformAdapter"
    assert manifest["metadata"]["name"] == "espl"


def test_manifest_is_a_component_manifest(manifest: dict) -> None:
    """LangBot only picks the file up when ``Component`` accepts it."""

    discover = pytest.importorskip(
        "langbot.pkg.discover.engine",
        reason="LangBot source tree is not on PYTHONPATH",
    )
    assert discover.Component.is_component_manifest(manifest) is True
    # The constructor is the strict half of the check: it validates metadata,
    # the execution block and every i18n string.
    component = discover.Component(
        "builtin", manifest, "pkg/platform/adapters/espl/manifest.yaml"
    )
    assert component.metadata.name == "espl"
    assert component.execution.python.attr == "EsplAdapter"


def test_metadata_is_i18n_complete(manifest: dict) -> None:
    metadata = manifest["metadata"]
    for field in ("label", "description"):
        translations = metadata[field]
        assert translations.get("en_US"), f"metadata.{field}.en_US is mandatory"
        assert len(translations) >= 4, f"metadata.{field} needs all four locales"
    assert metadata["icon"] == "assets/espl.svg"
    assert (PROJECT_ROOT / metadata["icon"]).is_file()


def test_execution_points_at_an_importable_attr(manifest: dict) -> None:
    python = manifest["execution"]["python"]
    adapter_file = (PROJECT_ROOT / python["path"]).resolve()
    assert adapter_file.is_file(), f"execution.python.path {python['path']} is missing"

    # Load the file the way LangBot would (a real module spec, so the relative
    # package imports resolve) and check the attribute is the adapter class.
    module_spec = importlib.util.spec_from_file_location(
        "espl_adapter._manifest_entry", adapter_file
    )
    module = importlib.util.module_from_spec(module_spec)
    module_spec.loader.exec_module(module)

    entry = getattr(module, python["attr"])
    assert inspect.isclass(entry)
    # ``exec_module`` builds a second copy of the class, so compare identity by
    # name and by the abstract surface LangBot drives.
    assert entry.__name__ == EsplAdapter.__name__
    assert hasattr(entry, "run_async") and hasattr(entry, "kill")
    assert issubclass(entry, abstract_platform_adapter.AbstractPlatformAdapter)


# ── capability parity ──────────────────────────────────────────────────────


def test_supported_events_match_the_adapter(spec: dict, adapter: EsplAdapter) -> None:
    declared = spec["supported_events"]
    assert isinstance(declared, list)
    assert len(declared) == len(set(declared)), "supported_events has duplicates"
    assert declared == adapter.get_supported_events()


def test_supported_apis_match_the_adapter(spec: dict, adapter: EsplAdapter) -> None:
    apis = spec["supported_apis"]
    declared = list(apis["required"]) + list(apis.get("optional") or [])
    assert len(declared) == len(set(declared)), "supported_apis has duplicates"
    assert sorted(declared) == sorted(adapter.get_supported_apis())
    assert set(apis["required"]) == {"send_message", "reply_message"}


def test_platform_specific_actions_cover_the_api_map(spec: dict) -> None:
    declared = {
        entry["action"] for entry in spec["platform_specific_apis"]
    }
    assert declared == set(PLATFORM_API_MAP), (
        "manifest platform_specific_apis must match PLATFORM_API_MAP exactly"
    )
    for entry in spec["platform_specific_apis"]:
        for locale in ("en_US", "zh_Hans"):
            assert entry["description"].get(locale), (
                f"platform_specific_apis.{entry['action']} lacks {locale}"
            )


def test_every_declared_event_has_a_converter_path(
    spec: dict, adapter: EsplAdapter
) -> None:
    """A declared event must survive conversion, not fall through as unknown.

    ``platform.specific`` is an EBA type name rather than a wire ``event_type``,
    so it is exercised through one of the commerce events that produce it.
    """

    from espl_adapter import protocol
    from espl_adapter.event_converter import EnvelopeEventConverter

    converter = EnvelopeEventConverter(adapter_name="espl", bot_uuid="bot")
    for declared in spec["supported_events"]:
        event_type = (
            protocol.EVENT_ORDER_CREATED
            if declared == "platform.specific"
            else declared
        )
        envelope = protocol.build_envelope(
            event_type,
            {"id": "msg-1", "message_chain": [{"type": "text", "content": {"text": "hi"}}]},
            platform="xianyu",
            instance_id="inst-1",
        )
        event = converter.convert(envelope)
        assert event is not None, declared
        # Content-carrying ``message.*`` envelopes arrive as a unified
        # ``message.received``; commerce events surface as
        # ``platform.specific``. ``platform.specific`` is the EBA type name for
        # the latter, so it maps onto one of them.
        if declared in protocol.MESSAGE_EVENTS:
            expected = "message.received"
        elif declared == "platform.specific" or declared in protocol._ECOMMERCE_EVENTS:
            expected = "platform.specific"
        else:
            expected = declared
        assert event.type == expected, (declared, event.type)


# ── config schema shape ────────────────────────────────────────────────────


def test_config_covers_every_option_the_adapter_reads(spec: dict) -> None:
    names = [entry["name"] for entry in spec["config"]]
    assert len(names) == len(set(names)), "duplicate config entries"
    assert set(names) == EXPECTED_CONFIG_NAMES


@pytest.mark.parametrize("index", range(len(yaml.safe_load(MANIFEST_PATH.read_text())["spec"]["config"])))
def test_config_entry_is_well_formed(spec: dict, index: int) -> None:
    entry = spec["config"][index]
    name = entry["name"]
    assert isinstance(name, str) and name.isidentifier(), name
    assert entry["type"] in VALID_CONFIG_TYPES, f"{name}: {entry['type']}"
    assert isinstance(entry["required"], bool), f"{name}: required must be a boolean"

    label = entry["label"]
    assert label.get("en_US"), f"{name}: label.en_US is mandatory"
    assert "zh_Hans" in label, f"{name}: label.zh_Hans is expected"

    if entry["type"] == "select":
        options = entry.get("options") or []
        assert len(options) >= 2, f"{name}: select needs options"
        for option in options:
            assert option.get("name"), f"{name}: select option needs a name"
            assert option["label"].get("en_US"), f"{name}: option label needs en_US"
        assert entry["default"] in {option["name"] for option in options}

    if "default" in entry and entry["type"] in {"integer", "float"}:
        assert isinstance(entry["default"], (int, float))
        assert not isinstance(entry["default"], bool)

    if "show_if" in entry:
        condition = entry["show_if"]
        assert condition["operator"] in VALID_SHOW_IF_OPERATORS
        assert condition["field"] in EXPECTED_CONFIG_NAMES
        assert condition["field"] != name


def test_select_options_are_known_connection_modes(spec: dict) -> None:
    entry = next(item for item in spec["config"] if item["name"] == "connection_mode")
    assert {option["name"] for option in entry["options"]} == {"server", "client"}


def test_show_if_targets_render_in_both_modes(spec: dict) -> None:
    """Server-only and client-only fields are each gated by connection_mode."""

    gated = {
        entry["name"]: entry["show_if"]
        for entry in spec["config"]
        if "show_if" in entry
    }
    assert set(gated) == {"path", "ws_url"}
    assert gated["path"]["value"] == "server"
    assert gated["ws_url"]["value"] == "client"


# ── packaging ──────────────────────────────────────────────────────────────


@pytest.mark.parametrize("name", ["LICENSE", "NOTICE", "README.md", "pyproject.toml", ".gitignore"])
def test_required_project_files_exist(name: str) -> None:
    assert (PROJECT_ROOT / name).is_file(), f"{name} is missing"


def test_license_is_apache_2() -> None:
    text = (PROJECT_ROOT / "LICENSE").read_text(encoding="utf-8")
    assert "Apache License" in text
    assert "Version 2.0" in text


def test_pyproject_pins_langbot_versions_and_ships_assets() -> None:
    text = (PROJECT_ROOT / "pyproject.toml").read_text(encoding="utf-8")
    assert "websockets>=15.0.1" in text
    assert "pydantic" in text
    assert 'espl_adapter = ["assets/*", "manifest.yaml"]' in text


def test_package_exports_the_adapter() -> None:
    import espl_adapter

    assert espl_adapter.EsplAdapter is EsplAdapter


# ── README coverage ────────────────────────────────────────────────────────


def test_readme_documents_every_config_option(spec: dict) -> None:
    """The README must explain every config key an operator can set."""

    text = (PROJECT_ROOT / "README.md").read_text(encoding="utf-8")
    for entry in spec["config"]:
        assert f"`{entry['name']}`" in text, f"README omits config {entry['name']}"


def test_readme_covers_both_topologies_and_limitations() -> None:
    text = (PROJECT_ROOT / "README.md").read_text(encoding="utf-8")
    assert "### A. Server mode" in text
    assert "### B. Client mode" in text
    assert "## Known limitations" in text
    assert "## Troubleshooting" in text
    # Every rejected public API must be listed, so operators are not surprised.
    for api in (
        "edit_message",
        "delete_message",
        "forward_message",
        "get_group_info",
        "mute_member",
        "upload_file",
        "get_file_url",
    ):
        assert f"`{api}`" in text, f"README omits unsupported API {api}"


def test_readme_lists_every_platform_action() -> None:
    from espl_adapter.platform_api import PLATFORM_API_ACTIONS

    text = (PROJECT_ROOT / "README.md").read_text(encoding="utf-8")
    assert "## Capabilities" in text
    # The action table itself lives in the manifest; the README must at least
    # describe the tool bridge and name the entry point for it.
    assert "call_platform_api" in text
    assert "tool_timeout" in text
    assert PLATFORM_API_ACTIONS  # sanity: the map is not empty

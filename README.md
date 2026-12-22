# E-SP-Line2 (ESPL) adapter for LangBot

A LangBot platform adapter that speaks **ESPL v3**, the WebSocket protocol of
the [E-SP-Line2](https://github.com/E-SP-Line2/E-SP-Line2) e-commerce message
gateway (接入器网关). It turns buyer messages on E-SP-Line2 into unified LangBot
EBA events and turns LangBot replies back into ESPL `message` frames, and it
exposes the gateway's inactive-field tools (product / order / logistics /
publish / Taobao compatibility) through `call_platform_api`.

- Manifest: `manifest.yaml` (`kind: MessagePlatformAdapter`, `metadata.name: espl`)
- Entry point: `src/espl_adapter/adapter.py` → `EsplAdapter`
- Protocol: ESPL v3 envelope, `espl` WebSocket subprotocol, 1 MiB frame ceiling

## Wheel installation

Build with `python -m build` and install the wheel with `python -m pip install
dist/langbot_adapter_espl-0.1.0-py3-none-any.whl`. Both wheel and source
distribution include the manifest and icon. The root manifest remains the
checkout entry point; the build stages an installed manifest whose
`execution.python.path` is `./adapter.py`, relative to the installed package.

Locate installed resources without a checkout or working-directory assumption:

```python
from importlib.resources import files
from espl_adapter import EsplAdapter

resources = files("espl_adapter")
manifest_text = resources.joinpath("manifest.yaml").read_text(encoding="utf-8")
icon_bytes = resources.joinpath("assets/espl.svg").read_bytes()
```

Installing a wheel exposes the Python class and resources; registering it with
LangBot still requires the host's adapter registration workflow.

For host manifest validation and test execution, see
`requirements-host-validation.txt`. It records the versions actually tested
and identifies the LangBot v4.11.4 commit. In particular, tested
`langbot-plugin==0.7.23` differs from that revision's `uv.lock` pin
`0.7.19`; the evidence environment is not represented as lockfile-identical.

## Capabilities

| Area | Support |
| --- | --- |
| Inbound chat messages | `message.received` → `MessageReceivedEvent` |
| Inbound lifecycle messages | `message.sent` / `delivered` / `acked` / `failed` (converted when they carry content, otherwise surfaced as `platform.specific`) |
| Inbound commerce events | All 20 e-commerce lifecycle events → `PlatformSpecificEvent` with a compact `action`/`data` |
| Outbound text | `send_message`, `reply_message`, `reply_message_chunk` (one frame per chunk) |
| Quoting | `reply_message(..., quote_origin=True)` sets `payload.reply_to` |
| Inbound components | `text`, `image`, `audio`, `video`, `file`, `emoji`, `mention`, `source`, `reply_to`; `product_card` / `order_info` / `inquiry` / `logistics` / `activity` / `trade_card` / `location` become a descriptive `Plain` + `Source` |
| Outbound components | `Plain`, `At`, `AtAll`, `Image`, `Voice`, `File`, `Source`, `Quote`, `Face`; unsupported components degrade to a text `Plain` with a warning |
| Tools | Publishes the 25 inactive-field tool definitions on connect, caches the gateway's downlink catalog, `call_platform_api` over `tool_call`/`tool_result` |
| Streaming | Not native (no edit primitive) — `reply_message_chunk` sends each non-empty chunk as its own message and `is_stream_output_supported()` returns `false` |
| Groups / mute | `is_muted()` always `false`; ESPL carries no mute state |

## Topologies

The adapter supports both directions. They are mutually exclusive per bot
configuration and are selected by `connection_mode`.

### A. Server mode (default) — LangBot listens, E-SP-Line2 dials in

```
E-SP-Line2 bridge (xianyu / taobao)
   └─ adapter gateway (server mode record, scope=write)
        └─ WebSocket dial to  ws://<langbot-host>:<port>/ws/<adapter_id>/<instance_id>?key=<key>
             └─ LangBot ESPL adapter (connection_mode=server, path=/ws)
```

1. Put LangBot and E-SP-Line2 on a network path that can reach each other; bind
   `host` to `0.0.0.0` (or the LAN address) if they are on different machines.
2. Set `key` on the LangBot side.
3. On the E-SP-Line2 side create an adapter record with:
   - `mode: server`, `enabled: true`, `status: active`
   - `key`: the same secret
   - `platform`: `xianyu`, `taobao`, or empty for all
   - `scope: write` or `read+write` (outbound replies are rejected with
     `40103` on a read-only scope)
   - `listen_path`: leave empty to use the default
     `/ws/adapter-gateway/<stream-id>`; the LangBot `path` must accept it
     (the adapter accepts `/ws` and anything below it, so the default works).
4. Start LangBot first: the adapter only registers a listening socket, so the
   E-SP-Line2 side can connect at any time afterwards.

On acceptance the adapter sends its `tool_catalog` immediately and then
expects the gateway's `connected` + `tool_catalog` handshake.

### B. Client mode — LangBot dials the E-SP-Line2 gateway

```
LangBot ESPL adapter (connection_mode=client, adapter_id=<id>, key=<key>)
   └─ WebSocket dial to  ws://<e-sp-line2-host>:<port>/ws/adapter-gateway/<adapter_id>?key=<key>
        └─ E-SP-Line2 adapter gateway
             └─ bridge instance (xianyu / taobao)
```

1. Set `connection_mode: client`, `host` (or a full `ws_url`), `port`,
   `adapter_id` and `key`.
2. The dial URL is built as
   `ws://<host>:<port>/ws/adapter-gateway/<adapter_id>?key=<key>`; a `wss://`
   or otherwise non-default URL must be given in `ws_url`.
3. On the E-SP-Line2 side create the adapter record with `mode: client`,
   the same `key`, and `ws_url` pointing at LangBot. E-SP-Line2's client
   connector dials LangBot and keeps retrying with its own backoff.
4. The connection is re-dialled by the adapter with exponential backoff
   (`reconnect_delay` → `reconnect_max_delay`, ±20 % jitter) and a heartbeat
   with read-timeout supervision.

Use client mode when LangBot sits behind NAT and E-SP-Line2 is the only
reachable side.

## Configuration

All options live in `spec.config` of `manifest.yaml` and are rendered by the
LangBot UI. `connection_mode`, `host`, `port`, `key` and `allow_empty_key` are
validated in `EsplAdapter.__init__`, so an invalid combination fails at save
time rather than at first connect.

| Option | Type | Default | Meaning |
| --- | --- | --- | --- |
| `connection_mode` | select `server`/`client` | `server` | Who dials whom. See the topologies above. |
| `host` | string | `127.0.0.1` | Bind address in server mode; dial host in client mode (unless `ws_url` is set). `0.0.0.0` for cross-machine server mode. |
| `port` | integer | `8080` | Listen port in server mode; dial port in client mode. Matches the E-SP-Line2 default `port: 8080`. |
| `path` | string | `/ws` | Server mode only. Listen path; `/ws/<adapter_id>/<instance_id>` and query parameters are accepted below it. |
| `ws_url` | string | `""` | Client mode only. Full `ws://`/`wss://` URL; overrides `host`/`port`/`adapter_id` URL building. |
| `key` | string | `""` | Pre-shared secret. Must match the E-SP-Line2 adapter record. Required unless `allow_empty_key` is on. |
| `allow_empty_key` | boolean | `false` | Accept peers that send no key. Loopback / trusted networks only. |
| `adapter_id` | string | `""` | Adapter identifier used to build the client-mode URL and match the gateway record. |
| `instance_id` | string | `""` | Fallback instance id for proactive sends without an explicit target. Inbound traffic always uses its own connection's instance id. |
| `heartbeat_interval` | float | `30` | Seconds between app-level `ping` frames; must stay below `read_timeout`. |
| `read_timeout` | float | `90` | Seconds without inbound traffic before the link is dropped and re-dialled. |
| `reconnect_delay` | float | `1` | First backoff step. |
| `reconnect_max_delay` | float | `30` | Backoff ceiling. |
| `tool_timeout` | float | `15` | Deadline for one `tool_call`/`tool_result` round trip; the pending call is failed and cleared on expiry. |

Authentication accepts the key as the `?key=` query parameter or as a
`Sec-WebSocket-Protocol` entry (`espl, <key>`); the negotiated subprotocol is
always `espl` and the key is never echoed back as one. A wrong key is refused
with `401` before the upgrade.

## Pairing with E-SP-Line2

1. Create or edit an adapter record in E-SP-Line2
   (`POST /api/v1/adapter-gateways`) and copy its `id` and `key`.
2. Fill the LangBot config from the topology section. `adapter_id` and `key`
   must match that record exactly.
3. Set `scope` to `write` or `read+write`. On a read-only scope every reply is
   answered with error `40103` ("adapter has no write permission").
4. Choose `platform` = `xianyu`, `taobao`, or empty for all. A platform set to
   the other platform will not receive the inbound fan-out.
5. Store the key as a bot-level secret; both sides need it in cleartext to
   authenticate the WebSocket handshake.

## Known limitations

**Public APIs without an ESPL equivalent** — these raise
`NotSupportedError(<api name>)` and never no-op silently:

`edit_message`, `delete_message`, `forward_message`, `get_message`,
`get_group_info`, `get_group_list`, `get_group_member_list`,
`get_group_member_info`, `set_group_name`, `mute_member`, `unmute_member`,
`kick_member`, `leave_group`, `get_user_info`, `get_friend_list`,
`approve_friend_request`, `approve_group_invite`, `upload_file`,
`get_file_url`.

Consequences worth knowing before deployment:

- **No streaming edits.** `reply_message_chunk` sends one message per chunk, so
  a streaming answer is a burst of separate messages instead of one growing
  one.
- **No recall / edit / forward.** Once a reply is out, ESPL cannot change it.
- **No member or group metadata.** Group-scoped LangBot pipelines get no
  member list, mute state or user profiles from the adapter.
- **Commerce events are pass-through.** `order.*`, `item.*`, `logistics.*`,
  `product.updated`, `activity.received`, `trade.card.received`,
  `media.uploaded`, `token.refreshed`, `category.recommended`,
  `address.default`, `login.qrcode` and `conversation.created` arrive as
  `PlatformSpecificEvent` with a compact `data` payload and the raw envelope in
  `source_platform_object`. They are not normalised into chat semantics.
- **Lifecycle message events without content** (`message.sent` and friends with
  no chain) also fall back to `platform.specific` rather than becoming an empty
  `MessageReceivedEvent`.
- **Rich commerce components are flattened.** `product_card`, `order_info`,
  `inquiry` and friends become descriptive text, so downstream code that wants
  structured fields must read `source_platform_object`.
- **One bot id.** Self-message filtering uses `bot_account_id`; if it is unset
  (no `set_bot_uuid` / bot record) the adapter cannot suppress its own loops.
- **Tool calls need a live connection and write scope.** `call_platform_api`
  raises `NotSupportedError("call_platform_api:no_live_connection")` without a
  link, and state-changing actions need `scope: write` plus `confirm=true`.

## Troubleshooting

| Symptom | Cause / fix |
| --- | --- |
| `401 missing key` in the LangBot log | The peer sent no key while `allow_empty_key` is off. Set the same `key` on both sides. |
| `401 invalid key` | The keys differ. Re-copy the key from the E-SP-Line2 adapter record. |
| `404 not found` / connection refused | `host`/`port`/`path` mismatch, or LangBot is bound to `127.0.0.1` while E-SP-Line2 runs on another host. Bind `0.0.0.0` or use a tunnel. |
| Inbound messages never arrive | E-SP-Line2 `platform` does not match (`xianyu` / `taobao` / empty), the adapter record is disabled, or its `status` is not `active`. |
| Replies dropped, log shows `40103` | The adapter record's `scope` is `read`. Change it to `write` or `read+write`. |
| `send_message:no_live_connection` | No bridge is connected yet (server mode) or the dial is still backing off (client mode). Check both logs for the connect/dial lines. |
| Repeated `no traffic for Ns … reconnecting` | The peer stopped answering pings. Raise `read_timeout`, check the gateway heartbeat setting, or look for a proxy killing idle sockets. |
| `undecodable frame` / `invalid JSON frame` | A non-ESPL peer, or a proxy rewriting the payload. Both sides must speak ESPL v3. |
| `frame of N bytes exceeds the 1048576 byte limit` | A message chain over 1 MiB. Trim attachments or send the media as a URL. |
| Tool calls always time out | The bridge instance is offline, the tool is disabled on the gateway, or `tool_timeout` is too low. The gateway answers `40402`/`40403`; the adapter also fails pending calls locally on timeout. |
| Adapter answers but nothing reaches the buyer | `target_id`/`cid` is empty. Proactive `send_message` needs a chat id; in client mode set `instance_id` so the frame is routable. |

Log lines are emitted through the LangBot event logger at `info`/`warning`/
`error`; raise the LangBot log level to `debug` to see accepted frames.

## Development

The reviewable source is published at
<https://github.com/E-SPower/langbot-espl2-adapter>.
GitHub Actions (`Adapter acceptance`) records the tested commit, Python and
dependency versions, and the full pytest output. To reproduce its environment:

```bash
git clone https://github.com/E-SPower/langbot-espl2-adapter.git
cd langbot-espl2-adapter
python3.12 -m venv .venv
. .venv/bin/activate
python -m pip install langbot==4.11.4
python -m pip install -r requirements-host-validation.txt
python -c "from langbot.pkg.discover.engine import Component"
PYTHONPATH=src python -m pytest tests -q
```

The import preflight is required for host acceptance: without LangBot,
`test_manifest_is_a_component_manifest` skips instead of validating the host
contract. CI installs the published LangBot 4.11.4 distribution, rather than
depending on a workstation source checkout.
These are intentionally two install steps: the recorded adapter environment
uses SDK 0.7.23 in place of LangBot 4.11.4's declared 0.7.19 pin, as explained
in `requirements-host-validation.txt`. This is compatibility test evidence,
not a claim that the host's dependency lock is satisfied.

For adapter-only development:

```bash
python -m pip install -e '.[dev]'
PYTHONPATH=src python -m pytest tests -q
```

The suite is fully offline: transport tests drive real local `websockets`
peers, and `tests/test_end_to_end.py` runs a fake in-process gateway through a
complete connect → inbound → listener reply → outbound frame → `kill()` cycle.
`tests/test_manifest.py` keeps the manifest in lock-step with
`get_supported_events()`, `get_supported_apis()` and `PLATFORM_API_MAP`.

## License

Apache-2.0. See `LICENSE` and `NOTICE`.

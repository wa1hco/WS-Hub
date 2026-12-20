# WS Hub Skimmer Launch-Manager Contract v1

How WS Hub on each PC finds, starts, supervises, and stops skimmers (CW-Skim,
FM-Skim, WS-Skim, SSB and others), and the per-PC **Station Roster & Control**
HTTP API that drives it.

Status: **v1, Phase 1** (local launch and roster on the PC that owns the
hardware). Companion to [WS Hub Skimmer Protocol v1](skimmer-api-v1.md), which
covers how a running skimmer reports heartbeats, activity, and spots.

- **Strictly receive-only.** Skimmers only listen and report. Nothing in this
  contract keys a radio or touches transmit, Enable TX, or the inhibit path.
- **Station identity comes from WS Hub Setup**, never from a skimmer. The
  optional `WS_HUB_STATION` value is passed *by WS Hub* for display/labeling.
- **Zero external dependencies.** Standard library, HTTP/1.1 + UTF-8 JSON.
- **Operator experience:** the operator starts one WS Hub app per PC. From
  there, choosing a mode for a band starts the matching skimmer, and turning it
  off stops it. Nobody launches skimmers by hand or remembers flags.

## 1. Architecture

| Piece | Where it lives | Phase |
|---|---|---|
| **Per-PC station agent** (roster + launch manager + local ingest) | WS Hub on every PC. Owns that PC's radios/SDRs, bands, and modes. Skimmers always report to their **local** Hub at `http://127.0.0.1:<port>`, so nothing changes when a single station grows to several PCs. | 1 (this document) |
| **Operate view & remote control** | Any screen can watch this PC's bands, several bands, or another PC's roster, and start/stop skimmers there. | 2 |
| **Central info exchange** | Shared spots, activity, and the canonical contest worked-table, discovered through the existing `8788` beacon. A single-PC station fills this role itself. | later |

Each slot is addressed by `(pc, band, station/antenna, mode)`, so several
stations on one band, several bands on one PC, and several modes per band stay
distinct.

## 2. Drop-in manifests

A skimmer installer drops one JSON file per skimmer:

| OS | Location |
|---|---|
| Linux / macOS | `~/.local/share/ws-hub/skimmers/<id>.json` |
| Windows | `%LOCALAPPDATA%\ws-hub\skimmers\<id>.json` |

`WIMS_SKIMMERS_DIR` overrides the folder (testing only). WS Hub re-reads the
folder on every roster request, so installing a skimmer needs no restart.

Invalid files are ignored with a warning and listed in the roster's
`manifest_errors` so Setup can show the problem; one bad file never stops the
others.

### Manifest schema

```json
{
  "v": 1,
  "id": "cw-skim",
  "name": "CW-Skim",
  "kind": "cw",
  "modes": ["CW"],
  "bands": ["6m", "2m", "1.25m", "70cm"],
  "exec": ["cw-skim", "--headless"],
  "supports_multi_instance": true,
  "protocol": "skim-v1",
  "cwd": null,
  "env": {}
}
```

| Field | Type | Rules |
|---|---|---|
| `v` | int | Must be `1` (defaults to 1 if omitted). |
| `id` | string | Required. `[a-z0-9][a-z0-9_-]*`. The file must be named `<id>.json`. |
| `name` | string | Display name (defaults to `id`). |
| `kind` | string | `cw`, `fm`, `ws`, `ssb`, ... Used in generated `source_id`s (defaults to the first mode). |
| `modes` | string[] | Modes this skimmer emits, e.g. `["CW"]`, `["FT8","FT4","MSK144"]`. |
| `bands` | string[] | Bands it can skim, e.g. `["6m","2m"]`, or `["*"]` for all bands (WS-Skim covers HF through 70 cm). `"*"` must be the only entry; mixing it with named bands makes the manifest invalid. Informational for the roster. |
| `exec` | string[] | Required, non-empty list of non-empty strings: program plus fixed arguments. Run directly, never through a shell. |
| `supports_multi_instance` | bool | `true` if several copies may run at once (e.g. one per band). Default `false`. |
| `protocol` | string | `"skim-v1"` (HTTP JSON, see skimmer-api-v1) or `"wsjtx-udp"` (WS-Skim's WSJT-X UDP feed). Default `"skim-v1"`. |
| `cwd` | string | Optional working directory. |
| `env` | object | Optional extra environment variables (string values). `WS_HUB_*` values set by WS Hub always win. |

## 3. Headless launch

WS Hub starts `exec` with stdin connected to a pipe, stdout discarded, and
stderr captured (the last lines appear as `stderr_tail` in the roster). On
Windows the child gets its own process group so it can receive
`CTRL_BREAK_EVENT`.

| Variable | Always set | Meaning |
|---|---|---|
| `WS_HUB_URL` | yes | Local Hub base URL, e.g. `http://127.0.0.1:8787`. Always this PC. |
| `WS_HUB_SOURCE_ID` | yes | The `source_id` the skimmer must use in its events. Generated as `<host>-<band>-<kind>-<slot>` when the caller does not supply one. |
| `WS_HUB_BAND` | yes | Band name, e.g. `6m`, `2m`. |
| `WS_HUB_MODES` | yes | Comma-separated modes, e.g. `CW` or `FT8,FT4`. Defaults to the manifest's `modes`. |
| `WS_HUB_HEADLESS` | yes | `1`: run without opening windows. |
| `WS_HUB_SKIMMER_ID` | yes | The manifest `id`. |
| `WS_HUB_CENTER_HZ` | optional | Suggested receiver center frequency. |
| `WS_HUB_SPAN_LO_HZ` / `WS_HUB_SPAN_HI_HZ` | optional | Suggested RF span to skim. On VHF/UHF, CW may spread into the SSB segment, so spans should cover the whole weak-signal + SSB portion of the band. |
| `WS_HUB_RECEIVER` | optional | Opaque receiver string for this slot: a friendly label (e.g. `RSPduo tuner A`) or a structured device locator/URI the skimmer understands, e.g. `soapy:driver=sdrplay,mode=ST,serial=...`, `flex://<serial>?daxiq=2`, `b210://serial=...`, `sdrconnect:ws://127.0.0.1:5454`. WS Hub passes it through unchanged. |
| `WS_HUB_RECEIVER_OPTS` | optional | Extra receiver settings as a compact JSON object, e.g. `{"daxiq":2}`. |
| `WS_HUB_SAMPLE_RATE_HZ` | optional | Receiver sample rate in Hz. |
| `WS_HUB_UI_PORT` | optional | Local HTTP port the skimmer should serve its own UI/audio on. `0` means pick a free (ephemeral) port. |
| `WS_HUB_UDP_ADDR` | optional | WSJT-X UDP multicast group and port for `wsjtx-udp` skimmers, e.g. `224.0.0.73:2237` (the default when omitted). |
| `WS_HUB_ANTENNA` | optional | Antenna label for this slot. |
| `WS_HUB_STATION` | optional | Station label chosen in WS Hub (never supplied by the skimmer). |

Optional variables are absent when not requested. A skimmer started by hand
(no `WS_HUB_HEADLESS`) may keep its normal window and discovery behavior.

### Headless rules

- **Own UI/audio ports.** A multi-instance skimmer that serves its own HTTP
  UI, live audio (`listen_url`), or recorded clips (`audio_url`), such as
  FM-Skim, should, under `WS_HUB_HEADLESS=1`, bind the port in
  `WS_HUB_UI_PORT`, or an ephemeral port (`0`) when `WS_HUB_UI_PORT` is
  omitted. It then advertises the actual bound `ui_url` / `listen_url` /
  `audio_url` in its `heartbeat` and `activity` events, so several instances
  on one PC (e.g. 2 m + 70 cm) never collide on a fixed port.
- **WSJT-X UDP `id`.** A `wsjtx-udp` skimmer (WS-Skim) that WS Hub launched
  sets its WSJT-X UDP `id` field directly to `WS_HUB_SOURCE_ID`, so each
  instance (e.g. two antennas on 6 m) maps 1:1 to its roster slot.
- **Hub owns UI and external reporting.** Under `WS_HUB_HEADLESS=1`, skimmers
  disable their standalone external reporting (e.g. PSKReporter or DX cluster
  uploaders) and standalone click-to-work / WSJT-X launching, so WS Hub owns
  the UI and any external reporting and spots are not duplicated.

## 4. Health

- **`skim-v1` skimmers** post a `heartbeat` to `POST /api/skim/v1/events`
  within **5 seconds** of starting, then every **15–30 seconds**, using
  `WS_HUB_SOURCE_ID`. The roster links each launched instance to that source's
  live status (`heartbeat.online`, `age_s`).
- **`wsjtx-udp` skimmers** (WS-Skim) are tracked by their WSJT-X UDP
  heartbeats on the existing multicast feed.

A launched process that ends on its own is reported by its exit code:

| Exit code | Roster `status` | `permanent_error` | Meaning |
|---|---|---|---|
| `0` | `exited` | `false` | Clean exit. |
| `78` (`EX_CONFIG`) | `failed` | `true` | Permanent configuration or hardware error (e.g. Flex max panadapters reached). Retrying will not help; Setup shows `last_error` in plain language, and future supervision must not restart it in a loop. |
| any other non-zero | `exited` | `false` | Transient crash; may be retried later. |

A skimmer may also write a line `WS_HUB_ERROR: <plain-language reason>` to
stderr. WS Hub keeps the most recent such reason (without the prefix, at most
240 characters) as `last_error` on the instance. A skimmer WS Hub stopped
itself shows `status: "stopped"`.

## 5. Clean shutdown

WS Hub asks a skimmer to stop by:

1. closing the child's **stdin pipe** (stdin EOF), and
2. sending **`SIGTERM`** (Linux/macOS) or **`CTRL_BREAK_EVENT`** (Windows).
   `SIGINT` is also acceptable for a skimmer to treat as "stop".

The skimmer should treat either signal as "stop now": post
`{"type": "source_offline"}` for its `source_id` (skim-v1), release its SDR or
audio device, and **exit 0 within about 3 seconds**. If it is still running
after the timeout (default 3 s), WS Hub kills it.

When WS Hub itself exits, it stops every skimmer it launched the same way, so
no skimmer is left holding an SDR.

## 6. Station Roster & Control API (local, this PC)

### `GET /api/station/v1/roster`

```json
{
  "v": 1,
  "host": "shack-pc",
  "hub_url": "http://127.0.0.1:8787",
  "skimmers_dir": "/home/op/.local/share/ws-hub/skimmers",
  "manifests": [ { "id": "cw-skim", "name": "CW-Skim", "modes": ["CW"], "...": "..." } ],
  "manifest_errors": [ { "file": "broken.json", "error": "invalid JSON: ..." } ],
  "instances": [
    {
      "instance_id": "cw-skim-1",
      "skimmer_id": "cw-skim",
      "source_id": "shack-pc-6m-cw-1",
      "band": "6m",
      "modes": ["CW"],
      "protocol": "skim-v1",
      "station": null,
      "receiver": "RSPduo tuner A",
      "antenna": null,
      "center_hz": null,
      "span_lo_hz": 50030000,
      "span_hi_hz": 50150000,
      "pid": 12345,
      "status": "running",
      "returncode": null,
      "started_ts": 1797730000.123,
      "stopped_ts": null,
      "stop_reason": null,
      "stderr_tail": "",
      "ui_port": null,
      "sample_rate_hz": null,
      "udp_addr": null,
      "receiver_opts": null,
      "permanent_error": false,
      "last_error": "",
      "heartbeat": { "online": true, "last_seen": 1797730012.0, "age_s": 4, "name": "CW-Skim", "kind": "cw" }
    }
  ]
}
```

`status` is `running`, `stopped` (WS Hub stopped it), `exited` (it ended on
its own), or `failed` (it exited with `78`, a permanent config/hardware
error; see section 4). `heartbeat` is `null` until the source has reported.

### `POST /api/station/v1/skimmers/start`

```json
{
  "skimmer_id": "cw-skim",
  "band": "6m",
  "modes": ["CW"],
  "source_id": null,
  "station": null,
  "receiver": "RSPduo tuner A",
  "antenna": null,
  "center_hz": null,
  "span_lo_hz": 50030000,
  "span_hi_hz": 50150000,
  "ui_port": null,
  "sample_rate_hz": null,
  "udp_addr": null,
  "receiver_opts": null
}
```

Only `skimmer_id` and `band` are required. Optional extras:

| Field | Rules | Passed as |
|---|---|---|
| `ui_port` | whole number >= 0 (`0` = ephemeral) | `WS_HUB_UI_PORT` |
| `sample_rate_hz` | whole number > 0 | `WS_HUB_SAMPLE_RATE_HZ` |
| `udp_addr` | non-empty string, e.g. `224.0.0.73:2237` | `WS_HUB_UDP_ADDR` |
| `receiver_opts` | JSON object (anything else is 400) | `WS_HUB_RECEIVER_OPTS`, compact JSON |

- **200** `{ "ok": true, "instance": { ... } }`
- **400** invalid input (missing `skimmer_id`/`band`, bad types, bad span, bad `ui_port`/
  `sample_rate_hz`/`udp_addr`/`receiver_opts`, malformed JSON)
- **403** caller is not on this PC
- **404** unknown `skimmer_id`, or its manifest is invalid
- **409** the skimmer is already running and `supports_multi_instance` is `false`; the requested `source_id` is already running; or WS Hub is shutting down
- **500** the program could not be started (e.g. not installed)

### `POST /api/station/v1/skimmers/stop`

```json
{ "instance_id": "cw-skim-1" }
```

or `{ "source_id": "shack-pc-6m-cw-1" }`.

- **200** `{ "ok": true, "instance": { ... } }` (already-finished instances are returned as they are)
- **400** neither `instance_id` nor `source_id` given, or malformed JSON
- **403** caller is not on this PC
- **404** no such instance

### Access control & opt-in LAN remote cover (`allow_remote_control`)

By default (`allow_remote_control: false`), mutating endpoints
(`POST /api/station/v1/skimmers/start`, `POST /api/station/v1/skimmers/stop`,
`PUT /api/station/v1/slots`, and `POST /api/station/v1/slots/reconcile`) accept
requests only from loopback (`127.0.0.0/8`, `::1`) and return `403` to any
other address.

When an operator enables **Allow LAN remote cover** (`allow_remote_control: true`)
so another station on the local network can cover a band during a break, private
LAN peers (`10.0.0.0/8`, `172.16.0.0/12`, `192.168.0.0/16`, `127.0.0.0/8`,
`::1`, `fc00::/7`, `fe80::/10`) may also call those endpoints. Public/routable
IP addresses are always rejected with `403`.

### `GET /api/station/v1/slots` and `PUT /api/station/v1/slots`

Each PC persists its own band/station slots and settings in `station_roster.json`
(inside the WS Hub config directory; `WIMS_STATION_ROSTER` overrides the path
for tests). `GET /api/station/v1/roster` also includes `slots`,
`allow_remote_control`, `central_hub_url`, and `forwarder` status.

`PUT /api/station/v1/slots` updates any provided fields and persists atomically:

```json
{
  "allow_remote_control": false,
  "central_hub_url": "http://192.168.1.50:8787",
  "reconcile": true,
  "slots": [
    {
      "slot_id": "6m-main",
      "band": "6m",
      "station": "6m-A",
      "receiver": "RSPduo tuner A",
      "antenna": "5el Yagi",
      "modes": ["CW", "FT8"],
      "enabled": true
    }
  ]
}
```

When `reconcile: true` is included, WS Hub immediately runs mode-to-skimmer
reconciliation and includes a `"reconcile"` summary in the response.

### `POST /api/station/v1/slots/reconcile`

Matches every enabled slot's desired `modes` against installed manifests whose
`bands` include the slot's `band` (or `["*"]`). Overlapping modes handled by
the same manifest are grouped into one instance with
`source_id = <host>-<slot_id>-<manifest_id>`:

- Starts missing instances via the local `SkimmerSupervisor`.
- Skips any slot-managed instance that previously exited with permanent error
  code `78` (avoiding restart loops) unless `{"clear_permanent_errors": true}`
  is explicitly passed or the operator starts it manually.
- Cleanly stops running slot-managed instances when their slot is disabled or
  their modes are unchecked. Never stops manually started ad-hoc instances.

Returns `200 { "ok": true, "started": [...], "stopped": [...], "skipped_permanent_error": [...], "errors": [...] }`.

### `GET /api/station/v1/remote?url=<http://lan-ip:8787>`

Server-side proxy that fetches `GET <peer>/api/station/v1/roster` from another
WS Hub PC on the private LAN without browser CORS issues. Strictly validates
`http://` or `https://` scheme, rejects userinfo and redirects, and verifies
that the host (or all of its resolved addresses) is a private LAN IP (`403`
for public IPs).

### Local-to-Central `skim-v1` event replication (`X-WSHub-Forwarded: 1`)

When `central_hub_url` is set (and does not point to this server itself), every
accepted `POST /api/skim/v1/events` batch that does **not** carry the header
`X-WSHub-Forwarded: 1` is enqueued onto a bounded, non-blocking background queue
(500 batches; drops oldest on overflow so local ingest never stalls if the
Central Exchange is offline). The forwarder POSTs each batch to
`<central_hub_url>/api/skim/v1/events` with `X-WSHub-Forwarded: 1`, preventing
forwarding loops. Forwarder counters (`enabled`, `target_url`,
`forwarded_count`, `dropped_count`, `last_error`) are reported under
`forwarder` in `GET /api/station/v1/roster`.

## 7. Checklist for a skimmer

1. Install `<id>.json` in the drop-in folder.
2. When `WS_HUB_HEADLESS=1`, run without windows and report to `WS_HUB_URL`
   with `source_id = WS_HUB_SOURCE_ID`.
3. Heartbeat within 5 s, then every 15–30 s.
4. On stdin EOF, `SIGTERM`/`SIGINT`, or `CTRL_BREAK_EVENT`: post
   `source_offline`, release the receiver, exit 0 within ~3 s.
5. Exit `0` on a clean stop, `78` on a permanent config/hardware error
   (optionally with `WS_HUB_ERROR: <reason>` on stderr), other non-zero on a
   transient failure.
6. Never transmit, never key the radio, never report station callsign or grid
   as identity.

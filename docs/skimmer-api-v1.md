# WS Hub Skimmer Protocol v1

Native HTTP JSON ingest for CW, FM, SSB/Whisper, and other non-WSJT-X skimmers.
WS-Skim continues to use WSJT-X UDP (`224.0.0.73:2237`); all other skimmers push
JSON events to WS Hub's existing HTTP server on port `8787`.

- **Strictly receive-only:** skimmers never key a radio, never touch transmit or
  inhibit, and never supply station callsign or grid (station identity always
  comes from WS Hub Setup).
- **Zero external dependencies:** standard HTTP/1.1 + UTF-8 JSON.
- **Forward-compatible:** unknown fields on any event are silently ignored.
- **Explicit mode:** `spot` events must always declare `mode`; WS Hub never
  guesses a native skimmer's mode from frequency.

## 1. Zero-Config Discovery

1. **Listen for the site server beacon:** WS Hub broadcasts JSON presence packets
   on UDP multicast `224.0.0.73:8788` containing the site server's LAN IP and
   HTTP port (`8787`).
2. **Fallback probe:** If multicast isn't available, probe `GET http://<host>:8787/healthz`.
3. **Confirm protocol support:** Call `GET /api/skim/v1/hello`:

```http
GET /api/skim/v1/hello HTTP/1.1
```

```json
{
  "v": 1,
  "app": "ws-hub",
  "site_id": "desktop-jeff",
  "version": "1.0.40"
}
```

## 2. Posting Events (`POST /api/skim/v1/events`)

Send a UTF-8 JSON batch (up to **256 KB** per request):

```json
{
  "v": 1,
  "source_id": "fm-skim-2m",
  "events": [
    { "type": "heartbeat", ... },
    { "type": "activity", ... },
    { "type": "spot", ... }
  ]
}
```

Single-event shorthand is also accepted when `type` and `source_id` are at the top level
(with optional `"v": 1`).

### Responses

- **`200 OK`:** `{ "ok": true, "accepted": N, "rejected": [ { "index": i, "error": "..." } ] }`
  Invalid individual events are reported in `rejected` without dropping valid events in the same batch.
- **`400 Bad Request`:** malformed JSON, missing `source_id`, unsupported `v`, or missing `events`/`type`.
- **`413 Payload Too Large`:** body exceeds 256 KB (`262144` bytes).

### Common Conventions

- **`freq_hz`:** integer RF frequency in Hz (`> 0`).
- **`ts`:** optional UTC ISO-8601 string (e.g. `"2026-12-18T19:15:00Z"`) or Unix epoch seconds (float/int). Defaults to server receive time.
- **URLs (`ui_url`, `listen_url`, `audio_url`):** only `http://` and `https://` URLs are accepted; other schemes are stripped.

## 3. Event Types

### `heartbeat` (alias `hello`)

Send every 15–30 seconds. Sources auto-register on first event and are marked offline
after ~90 seconds without traffic.

| Field | Type | Notes |
|---|---|---|
| `type` | string | `"heartbeat"` or `"hello"` |
| `name` | string | Human-readable label shown in Setup & Spotted |
| `kind` | string | `cw`, `fm`, `ssb`, `dv`, `packet`, etc.  Mode skimmers only. `sdr` names an SDR manager (Layer 1), not a skimmer, so WS Hub ignores events from a `kind: sdr` source and lists it in `rejected`. |
| `modes` | string[] | Modes this skimmer emits |
| `spans` | object[] | `[{"lo_hz": int, "hi_hz": int}]` |
| `receiver` | string | SDR / radio label (e.g. `"RSPduo"`) |
| `antenna` | string | Antenna label (e.g. `"2m Vertical"`) |
| `host` | string | Hostname running the skimmer |
| `ui_url` | string | Optional `http(s)://` link to skimmer's own UI |
| `version` | string | Skimmer software version |
| `seq` | int | Optional monotonic heartbeat counter |

### `activity`

Live channel / carrier / voice activity shown in the **Band activity** panel on Operate
(even before a callsign is decoded). Stale active rows auto-close after ~180 s without
an update; ended rows are retained for 15 minutes (capped at 200 rows).

| Field | Type | Notes |
|---|---|---|
| `type` | string | `"activity"` |
| `activity_id` | string | Required; unique per `source_id` |
| `state` | string | Required: `"start"`, `"update"`, or `"end"` |
| `freq_hz` | int | Required on `start` |
| `mode` | string | Required on `start` (e.g. `"FM"`, `"SSB"`, `"CW"`) |
| `band` | string | Optional; derived from `freq_hz` if omitted |
| `bandwidth_hz` | int | Optional channel bandwidth |
| `channel` | string | Optional channel label (e.g. `"2m Calling"`) |
| `channel_type` | string | Optional channel type (e.g. `"repeater"`, `"simplex"`, `"aprs"`); `subband` is accepted as an alias |
| `repeater` | string | Optional repeater call/name |
| `ctcss_hz` | float | Optional CTCSS tone in Hz |
| `snr_db` | float | Optional SNR in dB |
| `level` | float | Optional signal level |
| `duration_s` | float | Optional duration in seconds |
| `started_ts` | ts | Optional transmission start timestamp |
| `listen_url` | string | Optional `http(s)://` live audio stream link (shown as **Listen**) |
| `audio_url` | string | Optional `http(s)://` recorded clip link on `update`/`end` (e.g. 16 kHz WAV, shown as **Clip**) |
| `transcript` | string | Optional speech/text transcript snippet on `update`/`end` (trimmed to 240 chars) |
| `gist` | string | Optional short summary on `update`/`end` (trimmed to 160 chars) |
| `calls` | list[string] | Optional list of callsigns heard on this key-up; merged with any linked `spot` events |

### `spot`

A decoded callsign. Fed directly into WS Hub's `SpotBook` as a local heard-here row
(skips range gate, runs the standard needed check and grid sanity check).

| Field | Type | Notes |
|---|---|---|
| `type` | string | `"spot"` |
| `call` | string | Required; uppercased by server |
| `freq_hz` | int | Required; integer Hz |
| `mode` | string | Required; explicit from source (`CW`, `FM`, `SSB`, etc.) |
| `band` | string | Optional; derived from `freq_hz` if omitted |
| `grid` | string | Optional 4- or 6-char Maidenhead grid |
| `confidence` | float | Optional `0.0`..`1.0` |
| `copies` | int | Optional decode/copy count (`>= 0`) |
| `role` | string | Optional: `cq`, `caller`, `id`, `beacon`, `unknown` |
| `transcript` | string | Optional transcript snippet (trimmed to 240 chars) |
| `gist` | string | Optional short summary (trimmed to 160 chars) |
| `wpm` | int | Optional CW speed in WPM |
| `snr_db` | float | Optional SNR in dB |
| `audio_url` | string | Optional `http(s)://` clip/listen URL |
| `activity_id` | string | Optional; links this callsign & transcript onto a tracked `activity` |
| `spot_id` | string | Optional; allows later updates (e.g. higher confidence) to merge cleanly |

**Tentative callsign flag (`?`):** WS Hub marks a spot `tentative: true` (and appends `?`
after the callsign in the UI) when `confidence < 0.7`, or when `confidence` is omitted and
`copies == 1`.

### `source_offline`

Sent on clean shutdown to mark the skimmer offline immediately and close its active activities:

```json
{ "v": 1, "source_id": "fm-skim-2m", "events": [ { "type": "source_offline" } ] }
```

## 4. Copy-Paste Examples

### FM-Skimmer (Heartbeat + Live Activity + Linked Whisper Spot)

```json
{
  "v": 1,
  "source_id": "fm-skim-2m",
  "events": [
    {
      "type": "heartbeat",
      "name": "FM-Skim 2m",
      "kind": "fm",
      "modes": ["FM"],
      "spans": [{"lo_hz": 144000000, "hi_hz": 148000000}],
      "receiver": "RSPduo",
      "antenna": "2m Vertical",
      "ui_url": "http://192.168.1.50:8085/"
    },
    {
      "type": "activity",
      "activity_id": "fm-20261218-001",
      "state": "start",
      "freq_hz": 146520000,
      "mode": "FM",
      "bandwidth_hz": 12500,
      "channel": "2m Calling",
      "snr_db": 18.5,
      "listen_url": "http://192.168.1.50:8085/clips/fm-20261218-001.wav",
      "ts": "2026-12-18T19:20:00Z"
    },
    {
      "type": "spot",
      "spot_id": "fm-spot-001",
      "activity_id": "fm-20261218-001",
      "call": "K1WHS",
      "freq_hz": 146520000,
      "mode": "FM",
      "grid": "FN43",
      "confidence": 0.62,
      "copies": 1,
      "role": "cq",
      "gist": "CQ 2m simplex from FN43",
      "transcript": "CQ CQ 2 meters, Kilo One Whiskey Hotel Sierra, FN43, listening",
      "snr_db": 18.5,
      "audio_url": "http://192.168.1.50:8085/clips/fm-20261218-001.wav",
      "ts": "2026-12-18T19:20:06Z"
    }
  ]
}
```

### SSB / Whisper Skimmer (Tentative ID Upgraded on Second Copy)

```json
{
  "v": 1,
  "source_id": "ssb-whisper-6m",
  "events": [
    {
      "type": "spot",
      "spot_id": "ssb-6m-42",
      "call": "W1RJC",
      "freq_hz": 50125000,
      "mode": "SSB",
      "grid": "FN42",
      "confidence": 0.88,
      "copies": 2,
      "role": "cq",
      "gist": "CQ 6m SSB contest",
      "transcript": "CQ contest Whiskey One Romeo Juliet Charlie Foxtrot November Four Two",
      "snr_db": 9.0,
      "audio_url": "http://192.168.1.50:8090/clip/ssb-6m-42.wav"
    }
  ]
}
```

### CW Skimmer (SparkGap / Local CW Decoder)

```json
{
  "v": 1,
  "source_id": "sparkgap-cw-6m",
  "events": [
    {
      "type": "spot",
      "call": "W1VE",
      "freq_hz": 50092400,
      "mode": "CW",
      "wpm": 28,
      "snr_db": 22.0,
      "copies": 3,
      "role": "cq",
      "transcript": "CQ TEST W1VE W1VE FN32 K"
    }
  ]
}
```

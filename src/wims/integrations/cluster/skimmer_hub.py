# WS Hub
# Copyright (C) 2026 Jeff Millar, WA1HCO
#
# SPDX-License-Identifier: GPL-3.0-or-later
#
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU General Public License as published by
# the Free Software Foundation, either version 3 of the License, or
# (at your option) any later version.
#
# This program is distributed in the hope that it will be useful,
# but WITHOUT ANY WARRANTY; without even the implied warranty of
# MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.  See the
# GNU General Public License for more details.
#
# You should have received a copy of the GNU General Public License
# along with this program.  If not, see <https://www.gnu.org/licenses/>.

"""Native WS Hub Skimmer Protocol v1 ingest and state store.

Receive-only HTTP JSON ingest for CW, FM, SSB/Whisper, and other non-WSJT-X
skimmers. Pure Python standard library, zero external dependencies.

Contract:
- GET /api/skim/v1/hello returns server version and site id.
- POST /api/skim/v1/events accepts batched or single events:
  heartbeat (alias hello), activity, spot, source_offline.
- Unknown fields are ignored for forward compatibility.
- Modes on spot events are always explicit from the source, never guessed
  from frequency.
- Station identity (callsign/grid) never comes from a skimmer; it comes only
  from WS Hub Setup.
"""

from __future__ import annotations

import math
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime, timezone
from urllib.parse import urlparse

from wims.core.bands import band_label, band_sort_key
from wims.engine.gridcheck import clean_grid

PROTOCOL_VERSION = 1
MAX_PAYLOAD_BYTES = 256 * 1024
SOURCE_OFFLINE_S = 90.0
ACTIVITY_STALE_S = 180.0
ACTIVITY_RETAIN_S = 15 * 60.0
ACTIVITY_MAX_ROWS = 200
TENTATIVE_CONFIDENCE_THRESHOLD = 0.7

_MAX_STR = 128
_MAX_TRANSCRIPT = 240
_MAX_GIST = 160
_MAX_URL = 512

_VALID_ROLES = frozenset({"cq", "caller", "id", "beacon", "unknown"})
_VALID_ACTIVITY_STATES = frozenset({"start", "update", "end"})


def safe_url(value) -> str:
    """Allow only http:// and https:// URLs; return blank otherwise."""
    if not isinstance(value, str):
        return ""
    text = value.strip()
    if not text or len(text) > _MAX_URL:
        return ""
    if any(ord(ch) < 0x20 or ch.isspace() for ch in text):
        return ""
    try:
        parsed = urlparse(text)
    except Exception:
        return ""
    if parsed.scheme.lower() not in ("http", "https") or not parsed.netloc:
        return ""
    return text


def _trim(value, limit: int = _MAX_STR) -> str:
    if value is None:
        return ""
    text = " ".join(str(value).split())
    if len(text) > limit:
        return text[: limit - 1].rstrip() + "\u2026"
    return text


def parse_ts(value, fallback: float) -> float:
    """Parse UTC ISO-8601 string or epoch number; fallback if None/blank."""
    if value is None or value == "":
        return float(fallback)
    if isinstance(value, bool):
        raise ValueError("timestamp cannot be boolean")
    if isinstance(value, (int, float)):
        num = float(value)
        if not math.isfinite(num) or num < 0:
            raise ValueError("timestamp must be a non-negative finite number")
        return num
    if isinstance(value, str):
        text = value.strip()
        if not text:
            return float(fallback)
        if text.endswith("Z") or text.endswith("z"):
            text = text[:-1] + "+00:00"
        try:
            dt = datetime.fromisoformat(text)
        except ValueError as exc:
            raise ValueError("invalid ISO-8601 timestamp") from exc
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.timestamp()
    raise ValueError("invalid timestamp type")


def parse_freq_hz(value) -> int:
    """Parse integer RF frequency in Hz (> 0)."""
    if isinstance(value, bool) or value is None:
        raise ValueError("freq_hz must be a positive integer")
    if isinstance(value, int):
        freq = value
    elif isinstance(value, float) and math.isfinite(value) and value.is_integer():
        freq = int(value)
    else:
        raise ValueError("freq_hz must be a positive integer")
    if freq <= 0:
        raise ValueError("freq_hz must be > 0")
    return freq


def _opt_float(value, *, lo: float | None = None, hi: float | None = None) -> float | None:
    if value is None or value == "":
        return None
    if isinstance(value, bool):
        raise ValueError("expected number, got boolean")
    try:
        num = float(value)
    except (TypeError, ValueError) as exc:
        raise ValueError("expected number") from exc
    if not math.isfinite(num):
        raise ValueError("number must be finite")
    if lo is not None and num < lo:
        raise ValueError(f"value must be >= {lo}")
    if hi is not None and num > hi:
        raise ValueError(f"value must be <= {hi}")
    return num


def _opt_int(value, *, lo: int | None = None) -> int | None:
    if value is None or value == "":
        return None
    if isinstance(value, bool):
        raise ValueError("expected integer, got boolean")
    if isinstance(value, int):
        num = value
    elif isinstance(value, float) and math.isfinite(value) and value.is_integer():
        num = int(value)
    else:
        raise ValueError("expected integer")
    if lo is not None and num < lo:
        raise ValueError(f"value must be >= {lo}")
    return num


def is_tentative(confidence: float | None, copies: int | None) -> bool:
    """True for low-confidence or single-copy unconfirmed Whisper/skimmer IDs."""
    if confidence is not None:
        return confidence < TENTATIVE_CONFIDENCE_THRESHOLD
    return copies == 1


def normalize_mode(value) -> str:
    if not isinstance(value, str):
        return ""
    return _trim(value, 24).upper()


def derive_band(freq_hz: int, explicit_band=None) -> str:
    if isinstance(explicit_band, str) and explicit_band.strip():
        return _trim(explicit_band, 16)
    label = band_label(freq_hz, apply_if=False)
    return "" if label == "?" else label


def hello_payload(*, site_id: str, version: str) -> dict:
    return {
        "v": PROTOCOL_VERSION,
        "app": "ws-hub",
        "site_id": str(site_id or ""),
        "version": str(version or ""),
    }


@dataclass
class SkimmerSource:
    source_id: str
    name: str
    kind: str = "other"
    modes: list[str] = field(default_factory=list)
    spans: list[dict[str, int]] = field(default_factory=list)
    receiver: str = ""
    antenna: str = ""
    host: str = ""
    ui_url: str = ""
    version: str = ""
    seq: int | None = None
    first_seen: float = 0.0
    last_seen: float = 0.0
    last_heartbeat: float = 0.0
    explicit_offline: bool = False
    spot_count: int = 0
    activity_count: int = 0


@dataclass
class BandActivity:
    source_id: str
    source_name: str
    source_kind: str
    activity_id: str
    active: bool
    state: str
    freq_hz: int
    band: str
    mode: str
    bandwidth_hz: int | None = None
    channel: str = ""
    channel_type: str = ""
    repeater: str = ""
    ctcss_hz: float | None = None
    snr_db: float | None = None
    level: float | None = None
    started_ts: float = 0.0
    updated_ts: float = 0.0
    ended_ts: float | None = None
    duration_s: float | None = None
    listen_url: str = ""
    calls: list[dict] = field(default_factory=list)
    transcript: str = ""
    gist: str = ""
    audio_url: str = ""


@dataclass
class NativeSpot:
    source_id: str
    source_name: str
    source_kind: str
    call: str
    freq_hz: int
    band: str
    mode: str
    grid: str | None = None
    confidence: float | None = None
    copies: int | None = None
    tentative: bool = False
    role: str = "unknown"
    transcript: str = ""
    gist: str = ""
    wpm: int | None = None
    snr_db: float | None = None
    audio_url: str = ""
    activity_id: str = ""
    spot_id: str = ""
    ts: float = 0.0


# Layer 1 SDR managers are not skimmers. The retired SDR Hub announced itself
# with kind "sdr"; WS Hub (Layer 3) lists and accepts Layer 2 mode skimmers only
# (cw, fm, ws, ssb, ...), so events from a kind "sdr" source are not kept.
NON_SKIMMER_KINDS = frozenset({"sdr"})


class SkimmerHub:
    """Thread-safe store for native WS Hub Skimmer Protocol v1 sources & activity."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._sources: dict[str, SkimmerSource] = {}
        self._activities: dict[tuple[str, str], BandActivity] = {}
        self._spot_index: dict[tuple[str, str], NativeSpot] = {}
        self._non_skimmer_sources: set[str] = set()

    def ingest(
        self,
        payload,
        *,
        now: float | None = None,
        on_spot: Callable[[NativeSpot], None] | None = None,
    ) -> tuple[int, dict]:
        """Validate and ingest a POST /api/skim/v1/events JSON payload.

        Returns (http_status, response_dict).
        """
        stamp = time.time() if now is None else float(now)
        if not isinstance(payload, dict):
            return 400, {"ok": False, "error": "payload must be a JSON object"}

        # Support either batch envelope {v, source_id, events: [...]} or
        # a single top-level event dict with "type" and "source_id".
        if "events" in payload:
            if payload.get("v") != PROTOCOL_VERSION:
                return 400, {"ok": False, "error": "unsupported or missing protocol version 'v'"}
            top_source = _trim(payload.get("source_id"), _MAX_STR)
            if not top_source:
                return 400, {"ok": False, "error": "missing source_id"}
            events = payload.get("events")
            if not isinstance(events, list):
                return 400, {"ok": False, "error": "'events' must be a list"}
        elif "type" in payload:
            if "v" in payload and payload.get("v") != PROTOCOL_VERSION:
                return 400, {"ok": False, "error": "unsupported protocol version 'v'"}
            top_source = _trim(payload.get("source_id"), _MAX_STR)
            if not top_source:
                return 400, {"ok": False, "error": "missing source_id"}
            events = [payload]
        else:
            return 400, {"ok": False, "error": "payload must include 'events' or 'type'"}

        accepted = 0
        rejected: list[dict] = []
        emitted_spots: list[NativeSpot] = []

        with self._lock:
            for idx, ev in enumerate(events):
                if not isinstance(ev, dict):
                    rejected.append({"index": idx, "error": "event must be an object"})
                    continue
                ev_type = _trim(ev.get("type"), 32).lower()
                if not ev_type:
                    rejected.append({"index": idx, "error": "missing event type"})
                    continue
                ev_source = _trim(ev.get("source_id"), _MAX_STR) or top_source
                if self._is_non_skimmer_event_locked(ev_source, ev_type, ev):
                    rejected.append({
                        "index": idx,
                        "error": "kind 'sdr' is an SDR manager, not a mode skimmer; ignored",
                    })
                    continue
                try:
                    if ev_type in ("heartbeat", "hello"):
                        self._handle_heartbeat_locked(ev_source, ev, stamp)
                    elif ev_type == "activity":
                        self._handle_activity_locked(ev_source, ev, stamp)
                    elif ev_type == "spot":
                        spot = self._handle_spot_locked(ev_source, ev, stamp)
                        emitted_spots.append(spot)
                    elif ev_type == "source_offline":
                        self._handle_offline_locked(ev_source, ev, stamp)
                    else:
                        rejected.append({"index": idx, "error": f"unknown event type '{ev_type}'"})
                        continue
                    accepted += 1
                except ValueError as exc:
                    rejected.append({"index": idx, "error": str(exc)})
            self._prune_locked(stamp)

        if on_spot is not None:
            for spot in emitted_spots:
                on_spot(spot)

        return 200, {"ok": True, "accepted": accepted, "rejected": rejected}

    def _is_non_skimmer_event_locked(self, source_id: str, ev_type: str, ev: dict) -> bool:
        """True if this event comes from a Layer 1 SDR manager (kind "sdr").

        A heartbeat/hello that names a mode kind clears the mark, so a source id
        reused by a real skimmer is accepted again.
        """
        kind = _trim(ev.get("kind"), 32).lower() if ev.get("kind") else ""
        if ev_type in ("heartbeat", "hello") and kind:
            if kind in NON_SKIMMER_KINDS:
                self._non_skimmer_sources.add(source_id)
                self._drop_source_locked(source_id)
                return True
            self._non_skimmer_sources.discard(source_id)
            return False
        if source_id in self._non_skimmer_sources or kind in NON_SKIMMER_KINDS:
            self._non_skimmer_sources.add(source_id)
            self._drop_source_locked(source_id)
            return True
        return False

    def _drop_source_locked(self, source_id: str) -> None:
        self._sources.pop(source_id, None)
        for key in [k for k in self._activities if k[0] == source_id]:
            del self._activities[key]
        for key in [k for k in self._spot_index if k[0] == source_id]:
            del self._spot_index[key]

    def _ensure_source_locked(self, source_id: str, stamp: float) -> SkimmerSource:
        src = self._sources.get(source_id)
        if src is None:
            src = SkimmerSource(
                source_id=source_id,
                name=source_id,
                first_seen=stamp,
                last_seen=stamp,
                last_heartbeat=stamp,
            )
            self._sources[source_id] = src
        return src

    def _handle_heartbeat_locked(self, source_id: str, ev: dict, stamp: float) -> None:
        ts = parse_ts(ev.get("ts"), stamp)
        src = self._ensure_source_locked(source_id, stamp)
        src.last_seen = max(src.last_seen, stamp)
        src.last_heartbeat = max(src.last_heartbeat, ts if abs(ts - stamp) < 3600 else stamp)
        src.explicit_offline = False

        if ev.get("name"):
            src.name = _trim(ev.get("name"), _MAX_STR)
        if ev.get("kind"):
            src.kind = _trim(ev.get("kind"), 32).lower()
        if isinstance(ev.get("modes"), list):
            src.modes = [normalize_mode(m) for m in ev["modes"] if isinstance(m, str) and m.strip()]
        if isinstance(ev.get("spans"), list):
            spans: list[dict[str, int]] = []
            for sp in ev["spans"]:
                if not isinstance(sp, dict):
                    continue
                lo = parse_freq_hz(sp.get("lo_hz"))
                hi = parse_freq_hz(sp.get("hi_hz"))
                if hi < lo:
                    raise ValueError("span hi_hz must be >= lo_hz")
                spans.append({"lo_hz": lo, "hi_hz": hi})
            src.spans = spans
        if "receiver" in ev:
            src.receiver = _trim(ev.get("receiver"), _MAX_STR)
        if "antenna" in ev:
            src.antenna = _trim(ev.get("antenna"), _MAX_STR)
        if "host" in ev:
            src.host = _trim(ev.get("host"), _MAX_STR)
        if "ui_url" in ev:
            src.ui_url = safe_url(ev.get("ui_url"))
        if "version" in ev:
            src.version = _trim(ev.get("version"), 64)
        if "seq" in ev and ev.get("seq") is not None:
            src.seq = _opt_int(ev.get("seq"), lo=0)

    def _handle_offline_locked(self, source_id: str, ev: dict, stamp: float) -> None:
        ts = parse_ts(ev.get("ts"), stamp)
        src = self._ensure_source_locked(source_id, stamp)
        src.explicit_offline = True
        for (sid, _aid), act in self._activities.items():
            if sid == source_id and act.active:
                act.active = False
                act.state = "end"
                act.ended_ts = ts
                act.updated_ts = max(act.updated_ts, ts)
                if act.duration_s is None:
                    act.duration_s = round(max(0.0, ts - act.started_ts), 1)

    def _handle_activity_locked(self, source_id: str, ev: dict, stamp: float) -> None:
        activity_id = _trim(ev.get("activity_id"), _MAX_STR)
        if not activity_id:
            raise ValueError("activity requires activity_id")
        state = _trim(ev.get("state"), 16).lower()
        if state not in _VALID_ACTIVITY_STATES:
            raise ValueError("activity state must be 'start', 'update', or 'end'")

        ts = parse_ts(ev.get("ts"), stamp)
        started_ts = parse_ts(ev.get("started_ts"), ts) if ev.get("started_ts") is not None else None
        src = self._ensure_source_locked(source_id, stamp)
        src.last_seen = max(src.last_seen, stamp)
        src.explicit_offline = False

        key = (source_id, activity_id)
        existing = self._activities.get(key)

        if existing is None:
            freq_hz = parse_freq_hz(ev.get("freq_hz"))
            mode = normalize_mode(ev.get("mode"))
            if not mode:
                raise ValueError("activity requires mode")
            band = derive_band(freq_hz, ev.get("band"))
            act = BandActivity(
                source_id=source_id,
                source_name=src.name,
                source_kind=src.kind,
                activity_id=activity_id,
                active=(state != "end"),
                state=state,
                freq_hz=freq_hz,
                band=band,
                mode=mode,
                started_ts=started_ts if started_ts is not None else ts,
                updated_ts=ts,
                ended_ts=ts if state == "end" else None,
            )
            self._activities[key] = act
            src.activity_count += 1
        else:
            act = existing
            act.source_name = src.name
            act.source_kind = src.kind
            if ev.get("freq_hz") is not None:
                act.freq_hz = parse_freq_hz(ev.get("freq_hz"))
                act.band = derive_band(act.freq_hz, ev.get("band"))
            elif ev.get("band"):
                act.band = _trim(ev.get("band"), 16)
            if ev.get("mode"):
                act.mode = normalize_mode(ev.get("mode"))
            if started_ts is not None:
                act.started_ts = started_ts
            act.state = state
            act.updated_ts = max(act.updated_ts, ts)
            if state == "end":
                act.active = False
                act.ended_ts = ts
            else:
                act.active = True
                act.ended_ts = None

        if "bandwidth_hz" in ev and ev.get("bandwidth_hz") is not None:
            act.bandwidth_hz = _opt_int(ev.get("bandwidth_hz"), lo=0)
        if "channel" in ev and ev.get("channel") is not None:
            act.channel = _trim(ev.get("channel"), _MAX_STR)
        ch_type_raw = ev.get("channel_type")
        if ch_type_raw is None:
            ch_type_raw = ev.get("subband")
        if ch_type_raw is not None:
            ch_type = _trim(ch_type_raw, 32).lower()
            if ch_type:
                act.channel_type = ch_type
        if "repeater" in ev and ev.get("repeater") is not None:
            act.repeater = _trim(ev.get("repeater"), _MAX_STR)
        if "ctcss_hz" in ev and ev.get("ctcss_hz") is not None:
            act.ctcss_hz = _opt_float(ev.get("ctcss_hz"), lo=0.0)
        if "snr_db" in ev and ev.get("snr_db") is not None:
            act.snr_db = _opt_float(ev.get("snr_db"))
        if "level" in ev and ev.get("level") is not None:
            act.level = _opt_float(ev.get("level"))
        if "duration_s" in ev and ev.get("duration_s") is not None:
            act.duration_s = _opt_float(ev.get("duration_s"), lo=0.0)
        elif state == "end" and act.duration_s is None:
            act.duration_s = round(max(0.0, (act.ended_ts or ts) - act.started_ts), 1)
        if "listen_url" in ev and ev.get("listen_url") is not None:
            url = safe_url(ev.get("listen_url"))
            if url:
                act.listen_url = url
        if "audio_url" in ev and ev.get("audio_url") is not None:
            aurl = safe_url(ev.get("audio_url"))
            if aurl:
                act.audio_url = aurl
        if "transcript" in ev and ev.get("transcript") is not None:
            tx = _trim(ev.get("transcript"), _MAX_TRANSCRIPT)
            if tx:
                act.transcript = tx
        if "gist" in ev and ev.get("gist") is not None:
            gs = _trim(ev.get("gist"), _MAX_GIST)
            if gs:
                act.gist = gs
        if "calls" in ev and isinstance(ev.get("calls"), list):
            for item in ev["calls"]:
                if len(act.calls) >= 16:
                    break
                raw_call = item.get("call") if isinstance(item, dict) else item
                c = _trim(raw_call, 32).upper()
                if not c:
                    continue
                if any(existing_c.get("call") == c for existing_c in act.calls):
                    continue
                act.calls.append({
                    "call": c,
                    "tentative": False,
                    "confidence": None,
                    "copies": None,
                    "role": "unknown",
                })

    def _handle_spot_locked(self, source_id: str, ev: dict, stamp: float) -> NativeSpot:
        call = _trim(ev.get("call"), 32).upper()
        if not call:
            raise ValueError("spot requires call")
        freq_hz = parse_freq_hz(ev.get("freq_hz"))
        mode = normalize_mode(ev.get("mode"))
        if not mode:
            raise ValueError("spot requires explicit mode")

        ts = parse_ts(ev.get("ts"), stamp)
        band = derive_band(freq_hz, ev.get("band"))
        grid = clean_grid(ev.get("grid")) if ev.get("grid") else None
        confidence = _opt_float(ev.get("confidence"), lo=0.0, hi=1.0)
        copies = _opt_int(ev.get("copies"), lo=0)
        role_raw = _trim(ev.get("role"), 16).lower() or "unknown"
        role = role_raw if role_raw in _VALID_ROLES else "unknown"
        transcript = _trim(ev.get("transcript"), _MAX_TRANSCRIPT)
        gist = _trim(ev.get("gist"), _MAX_GIST)
        wpm_f = _opt_float(ev.get("wpm"), lo=0.0)
        wpm = None if wpm_f is None else round(wpm_f)
        snr_db = _opt_float(ev.get("snr_db"))
        audio_url = safe_url(ev.get("audio_url")) or safe_url(ev.get("listen_url"))
        activity_id = _trim(ev.get("activity_id"), _MAX_STR)
        spot_id = _trim(ev.get("spot_id"), _MAX_STR)

        src = self._ensure_source_locked(source_id, stamp)
        src.last_seen = max(src.last_seen, stamp)
        src.explicit_offline = False

        # If spot_id was seen earlier from the same source, merge/update it.
        prev = self._spot_index.get((source_id, spot_id)) if spot_id else None
        if prev is not None:
            if grid is None:
                grid = prev.grid
            if confidence is None:
                confidence = prev.confidence
            if copies is None:
                copies = prev.copies
            if not transcript:
                transcript = prev.transcript
            if not gist:
                gist = prev.gist
            if wpm is None:
                wpm = prev.wpm
            if snr_db is None:
                snr_db = prev.snr_db
            if not audio_url:
                audio_url = prev.audio_url
            if not activity_id:
                activity_id = prev.activity_id
        else:
            src.spot_count += 1

        tentative = is_tentative(confidence, copies)
        spot = NativeSpot(
            source_id=source_id,
            source_name=src.name,
            source_kind=src.kind,
            call=call,
            freq_hz=freq_hz,
            band=band,
            mode=mode,
            grid=grid,
            confidence=confidence,
            copies=copies,
            tentative=tentative,
            role=role,
            transcript=transcript,
            gist=gist,
            wpm=wpm,
            snr_db=snr_db,
            audio_url=audio_url,
            activity_id=activity_id,
            spot_id=spot_id,
            ts=ts,
        )
        if spot_id:
            self._spot_index[(source_id, spot_id)] = spot
            if len(self._spot_index) > 1000:
                oldest_key = min(self._spot_index, key=lambda k: self._spot_index[k].ts)
                self._spot_index.pop(oldest_key, None)

        # Link callsign & transcript/audio onto a matching tracked activity.
        if activity_id:
            act = self._activities.get((source_id, activity_id))
            if act is not None:
                call_entry = {
                    "call": call,
                    "tentative": tentative,
                    "confidence": confidence,
                    "copies": copies,
                    "role": role,
                }
                replaced = False
                for i, existing_c in enumerate(act.calls):
                    if existing_c.get("call") == call:
                        act.calls[i] = call_entry
                        replaced = True
                        break
                if not replaced:
                    act.calls.append(call_entry)
                if transcript:
                    act.transcript = transcript
                if gist:
                    act.gist = gist
                if audio_url:
                    act.audio_url = audio_url

        return spot

    def _prune_locked(self, now: float) -> None:
        # Auto-close stale active activities.
        for act in self._activities.values():
            if act.active and (now - act.updated_ts) > ACTIVITY_STALE_S:
                act.active = False
                act.state = "end"
                act.ended_ts = act.updated_ts + ACTIVITY_STALE_S
                if act.duration_s is None:
                    act.duration_s = round(max(0.0, act.ended_ts - act.started_ts), 1)

        # Drop expired ended activities.
        dead = [
            key for key, act in self._activities.items()
            if not act.active and (now - (act.ended_ts or act.updated_ts)) > ACTIVITY_RETAIN_S
        ]
        for key in dead:
            del self._activities[key]

        # Enforce bounded row cap: keep active rows first, then newest ended rows.
        if len(self._activities) > ACTIVITY_MAX_ROWS:
            ordered = sorted(
                self._activities.items(),
                key=lambda kv: (0 if kv[1].active else 1, -kv[1].updated_ts),
            )
            self._activities = dict(ordered[:ACTIVITY_MAX_ROWS])

    def skimmers_snapshot(self, now: float | None = None) -> list[dict]:
        stamp = time.time() if now is None else float(now)
        with self._lock:
            out: list[dict] = []
            for src in self._sources.values():
                age_s = max(0.0, stamp - src.last_seen)
                online = (not src.explicit_offline) and age_s <= SOURCE_OFFLINE_S
                out.append({
                    "source_id": src.source_id,
                    "name": src.name,
                    "kind": src.kind,
                    "online": online,
                    "modes": list(src.modes),
                    "spans": [dict(sp) for sp in src.spans],
                    "receiver": src.receiver,
                    "antenna": src.antenna,
                    "host": src.host,
                    "ui_url": src.ui_url,
                    "version": src.version,
                    "seq": src.seq,
                    "spot_count": src.spot_count,
                    "activity_count": src.activity_count,
                    "last_seen": round(src.last_seen, 3),
                    "age_s": int(age_s),
                })
        out.sort(key=lambda s: (0 if s["online"] else 1, s["name"].lower(), s["source_id"]))
        return out

    def activity_snapshot(self, now: float | None = None) -> list[dict]:
        stamp = time.time() if now is None else float(now)
        with self._lock:
            self._prune_locked(stamp)
            out: list[dict] = []
            for act in self._activities.values():
                dur = act.duration_s
                if dur is None:
                    end_ref = stamp if act.active else (act.ended_ts or act.updated_ts)
                    dur = round(max(0.0, end_ref - act.started_ts), 1)
                age_s = int(max(0.0, stamp - act.updated_ts))
                out.append({
                    "source_id": act.source_id,
                    "source_name": act.source_name,
                    "source_kind": act.source_kind,
                    "activity_id": act.activity_id,
                    "active": act.active,
                    "state": act.state,
                    "band": act.band,
                    "freq_hz": act.freq_hz,
                    "freq_mhz": f"{act.freq_hz / 1_000_000:.4f}",
                    "mode": act.mode,
                    "bandwidth_hz": act.bandwidth_hz,
                    "channel": act.channel,
                    "channel_type": act.channel_type,
                    "repeater": act.repeater,
                    "ctcss_hz": act.ctcss_hz,
                    "snr_db": act.snr_db,
                    "level": act.level,
                    "started_ts": round(act.started_ts, 3),
                    "updated_ts": round(act.updated_ts, 3),
                    "ended_ts": None if act.ended_ts is None else round(act.ended_ts, 3),
                    "duration_s": dur,
                    "age_s": age_s,
                    "listen_url": act.listen_url,
                    "audio_url": act.audio_url,
                    "calls": [dict(c) for c in act.calls],
                    "transcript": act.transcript,
                    "gist": act.gist,
                })
        out.sort(key=lambda a: (
            0 if a["active"] else 1,
            band_sort_key(a["band"]) if a["band"] else (999, ""),
            a["freq_hz"],
            -a["updated_ts"],
        ))
        return out

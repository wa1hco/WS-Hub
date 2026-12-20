# WS Hub
# Copyright (C) 2026 Jeff Millar, WA1HCO
#
# SPDX-License-Identifier: GPL-3.0-or-later

"""Persistent per-PC station roster, automatic mode-to-skimmer reconciliation,
and private-LAN remote cover helpers (Phase 2).

Each PC running WS Hub owns its own station slots (band, station/antenna,
receiver, desired modes) and reconciles them against locally installed
skimmer manifests. Strictly receive-only: never touches transmit, Enable TX,
inhibit, or radio keying.

Pure standard library.
"""

from __future__ import annotations

import ipaddress
import json
import logging
import os
import re
import socket
import tempfile
import threading
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass, field
from pathlib import Path

from wims.integrations.cluster.skimmer_launcher import (
    ALL_BANDS,
    SkimmerLaunchError,
    SkimmerManifest,
    SkimmerSupervisor,
    _slug,
)

log = logging.getLogger(__name__)

SCHEMA_VERSION = 1
_SLOT_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")

_PRIVATE_V4_NETS = (
    ipaddress.ip_network("127.0.0.0/8"),
    ipaddress.ip_network("10.0.0.0/8"),
    ipaddress.ip_network("172.16.0.0/12"),
    ipaddress.ip_network("192.168.0.0/16"),
)
_PRIVATE_V6_NETS = (
    ipaddress.ip_network("::1/128"),
    ipaddress.ip_network("fc00::/7"),
    ipaddress.ip_network("fe80::/10"),
)

MAX_REMOTE_ROSTER_BYTES = 2 * 1024 * 1024


class RemotePeerError(Exception):
    """Error validating or fetching a remote LAN peer's roster."""

    def __init__(self, status: int, message: str) -> None:
        super().__init__(message)
        self.status = int(status)
        self.message = str(message)


def default_roster_path() -> Path:
    """Default persistence path for this PC's station roster JSON.

    WIMS_STATION_ROSTER overrides it (for tests).
    """
    env = (os.environ.get("WIMS_STATION_ROSTER") or "").strip()
    if env:
        return Path(env).expanduser()
    from wims.rules.choice import config_dir

    return config_dir() / "station_roster.json"


def is_private_lan_ip(addr: str) -> bool:
    """True when addr is loopback or RFC1918 / IPv6 ULA / IPv6 link-local."""
    raw = (addr or "").strip()
    if not raw:
        return False
    # Strip IPv6 zone id (e.g. fe80::1%eth0)
    if "%" in raw:
        raw = raw.split("%", 1)[0]
    if raw.lower().startswith("::ffff:"):
        raw = raw[len("::ffff:"):]
    try:
        ip = ipaddress.ip_address(raw)
    except ValueError:
        return False
    if isinstance(ip, ipaddress.IPv4Address):
        return any(ip in net for net in _PRIVATE_V4_NETS)
    return any(ip in net for net in _PRIVATE_V6_NETS)


def validate_http_url(raw_url: str, *, allow_empty: bool = False) -> str:
    """Validate and normalize an http:// or https:// base URL."""
    if not isinstance(raw_url, str):
        raise ValueError("URL must be a string")
    text = raw_url.strip()
    if not text:
        if allow_empty:
            return ""
        raise ValueError("URL is required")
    parsed = urllib.parse.urlparse(text)
    if parsed.scheme.lower() not in ("http", "https"):
        raise ValueError("URL must use http:// or https://")
    if not parsed.hostname:
        raise ValueError("URL must include a host")
    if parsed.username is not None or parsed.password is not None:
        raise ValueError("URL must not include credentials")
    try:
        port = parsed.port
    except ValueError as exc:
        raise ValueError(f"invalid port in URL: {exc}") from exc
    if port is not None and not (1 <= port <= 65535):
        raise ValueError("port must be between 1 and 65535")
    scheme = parsed.scheme.lower()
    host = parsed.hostname
    if ":" in host and not host.startswith("["):
        host_fmt = f"[{host}]"
    else:
        host_fmt = host
    netloc = f"{host_fmt}:{port}" if port is not None else host_fmt
    path = (parsed.path or "").rstrip("/")
    return f"{scheme}://{netloc}{path}"


def validate_lan_peer_url(raw_url: str) -> str:
    """Validate a peer URL for /api/station/v1/remote (strict private-LAN SSRF guard).

    Returns normalized base URL 'scheme://host[:port]'.
    Raises RemotePeerError(400|403, ...).
    """
    try:
        normalized = validate_http_url(raw_url, allow_empty=False)
    except ValueError as exc:
        raise RemotePeerError(400, str(exc)) from exc

    parsed = urllib.parse.urlparse(normalized)
    host = parsed.hostname or ""
    port = parsed.port or (443 if parsed.scheme == "https" else 80)

    try:
        ipaddress.ip_address(host)
        is_literal = True
    except ValueError:
        is_literal = False

    if is_literal:
        if not is_private_lan_ip(host):
            raise RemotePeerError(
                403, f"remote peer host {host!r} is not a private LAN address"
            )
    else:
        try:
            infos = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
        except OSError as exc:
            raise RemotePeerError(
                502, f"could not resolve remote peer {host!r}: {exc}"
            ) from exc
        if not infos:
            raise RemotePeerError(502, f"no addresses resolved for {host!r}")
        for info in infos:
            resolved_ip = info[4][0]
            if not is_private_lan_ip(resolved_ip):
                raise RemotePeerError(
                    403,
                    f"remote peer {host!r} resolved to non-private address {resolved_ip}",
                )

    host_fmt = f"[{host}]" if ":" in host else host
    netloc = f"{host_fmt}:{parsed.port}" if parsed.port is not None else host_fmt
    return f"{parsed.scheme}://{netloc}"


class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        raise RemotePeerError(502, f"remote peer redirected ({code}); redirects are not followed")


def fetch_remote_roster(raw_url: str, *, timeout: float = 3.0) -> tuple[str, dict]:
    """Fetch GET <peer>/api/station/v1/roster from a validated private-LAN peer."""
    base_url = validate_lan_peer_url(raw_url)
    target = f"{base_url}/api/station/v1/roster"
    opener = urllib.request.build_opener(_NoRedirectHandler())
    req = urllib.request.Request(
        target,
        headers={"Accept": "application/json", "User-Agent": "WS-Hub/station-roster"},
        method="GET",
    )
    try:
        with opener.open(req, timeout=timeout) as resp:
            status = getattr(resp, "status", 200)
            if status != 200:
                raise RemotePeerError(502, f"remote peer returned HTTP {status}")
            raw = resp.read(MAX_REMOTE_ROSTER_BYTES + 1)
            if len(raw) > MAX_REMOTE_ROSTER_BYTES:
                raise RemotePeerError(502, "remote peer roster response too large")
    except RemotePeerError:
        raise
    except urllib.error.HTTPError as exc:
        raise RemotePeerError(502, f"remote peer returned HTTP {exc.code}") from exc
    except (urllib.error.URLError, OSError, TimeoutError) as exc:
        raise RemotePeerError(502, f"could not reach remote peer: {exc}") from exc

    try:
        data = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise RemotePeerError(502, f"remote peer returned invalid JSON: {exc}") from exc
    if not isinstance(data, dict):
        raise RemotePeerError(502, "remote peer returned non-object roster JSON")
    return base_url, data


def _opt_int(val, name: str, *, min_val: int = 0) -> int | None:
    if val is None or val == "":
        return None
    if isinstance(val, bool) or not isinstance(val, int):
        raise ValueError(f"{name} must be an integer")
    if val < min_val:
        raise ValueError(f"{name} must be >= {min_val}")
    return int(val)


def _opt_str(val, name: str) -> str:
    if val is None:
        return ""
    if not isinstance(val, str):
        raise ValueError(f"{name} must be a string")
    return val.strip()


@dataclass
class StationSlot:
    """One physical or logical band/station slot on this PC."""

    slot_id: str
    band: str
    station: str = ""
    receiver: str = ""
    antenna: str = ""
    modes: list[str] = field(default_factory=list)
    enabled: bool = True
    center_hz: int | None = None
    span_lo_hz: int | None = None
    span_hi_hz: int | None = None
    sample_rate_hz: int | None = None
    ui_port: int | None = None
    udp_addr: str | None = None
    receiver_opts: dict | None = None

    def to_dict(self) -> dict:
        d: dict = {
            "slot_id": self.slot_id,
            "band": self.band,
            "station": self.station,
            "receiver": self.receiver,
            "antenna": self.antenna,
            "modes": list(self.modes),
            "enabled": bool(self.enabled),
        }
        if self.center_hz is not None:
            d["center_hz"] = self.center_hz
        if self.span_lo_hz is not None:
            d["span_lo_hz"] = self.span_lo_hz
        if self.span_hi_hz is not None:
            d["span_hi_hz"] = self.span_hi_hz
        if self.sample_rate_hz is not None:
            d["sample_rate_hz"] = self.sample_rate_hz
        if self.ui_port is not None:
            d["ui_port"] = self.ui_port
        if self.udp_addr is not None:
            d["udp_addr"] = self.udp_addr
        if self.receiver_opts is not None:
            d["receiver_opts"] = dict(self.receiver_opts)
        return d

    @classmethod
    def from_dict(cls, data: dict) -> StationSlot:
        if not isinstance(data, dict):
            raise ValueError("each slot must be a JSON object")
        slot_id = _opt_str(data.get("slot_id"), "slot_id")
        if not slot_id or not _SLOT_ID_RE.match(slot_id):
            raise ValueError(
                "slot_id must start with a letter or digit and use only letters, digits, '.', '_', '-'"
            )
        band = _opt_str(data.get("band"), "band")
        if not band:
            raise ValueError(f"slot {slot_id!r}: band is required")

        raw_modes = data.get("modes", [])
        if raw_modes is None:
            raw_modes = []
        if not isinstance(raw_modes, list):
            raise ValueError(f"slot {slot_id!r}: modes must be a list of strings")
        modes: list[str] = []
        seen: set[str] = set()
        for m in raw_modes:
            if not isinstance(m, str) or not m.strip():
                raise ValueError(f"slot {slot_id!r}: modes must be non-empty strings")
            clean = m.strip()
            key = clean.upper()
            if key not in seen:
                seen.add(key)
                modes.append(clean)

        enabled = data.get("enabled", True)
        if not isinstance(enabled, bool):
            raise ValueError(f"slot {slot_id!r}: enabled must be a boolean")

        center_hz = _opt_int(data.get("center_hz"), f"slot {slot_id!r} center_hz", min_val=1)
        span_lo_hz = _opt_int(data.get("span_lo_hz"), f"slot {slot_id!r} span_lo_hz", min_val=1)
        span_hi_hz = _opt_int(data.get("span_hi_hz"), f"slot {slot_id!r} span_hi_hz", min_val=1)
        if (
            span_lo_hz is not None
            and span_hi_hz is not None
            and span_lo_hz >= span_hi_hz
        ):
            raise ValueError(f"slot {slot_id!r}: span_lo_hz must be less than span_hi_hz")
        sample_rate_hz = _opt_int(
            data.get("sample_rate_hz"), f"slot {slot_id!r} sample_rate_hz", min_val=1
        )
        ui_port = _opt_int(data.get("ui_port"), f"slot {slot_id!r} ui_port", min_val=0)

        udp_raw = data.get("udp_addr")
        if udp_raw is None or udp_raw == "":
            udp_addr = None
        elif isinstance(udp_raw, str) and udp_raw.strip():
            udp_addr = udp_raw.strip()
        else:
            raise ValueError(f"slot {slot_id!r}: udp_addr must be a non-empty string")

        opts_raw = data.get("receiver_opts")
        if opts_raw is None:
            receiver_opts = None
        elif isinstance(opts_raw, dict):
            receiver_opts = dict(opts_raw)
        else:
            raise ValueError(f"slot {slot_id!r}: receiver_opts must be a JSON object")

        return cls(
            slot_id=slot_id,
            band=band,
            station=_opt_str(data.get("station"), "station"),
            receiver=_opt_str(data.get("receiver"), "receiver"),
            antenna=_opt_str(data.get("antenna"), "antenna"),
            modes=modes,
            enabled=enabled,
            center_hz=center_hz,
            span_lo_hz=span_lo_hz,
            span_hi_hz=span_hi_hz,
            sample_rate_hz=sample_rate_hz,
            ui_port=ui_port,
            udp_addr=udp_addr,
            receiver_opts=receiver_opts,
        )


def _manifest_matches_band(manifest: SkimmerManifest, band: str) -> bool:
    if ALL_BANDS in manifest.bands:
        return True
    target = band.strip().lower()
    return any(b.strip().lower() == target for b in manifest.bands)


def _manifest_mode_overlap(manifest: SkimmerManifest, desired_modes: list[str]) -> list[str]:
    supported = {m.strip().upper() for m in manifest.modes}
    return [m for m in desired_modes if m.strip().upper() in supported]


class StationRoster:
    """Persistent per-PC station roster and mode-to-skimmer reconciler."""

    def __init__(self, path: Path | str | None = None) -> None:
        self._lock = threading.Lock()
        self._path: Path | None = Path(path) if path is not None else None
        self._allow_remote_control: bool = False
        self._central_hub_url: str = ""
        self._slots: list[StationSlot] = []
        # source_ids started/managed by reconcile(). Never stop ad-hoc manual instances.
        self._managed_source_ids: set[str] = set()
        if self._path is not None:
            self.load()

    @property
    def path(self) -> Path | None:
        return self._path

    @property
    def allow_remote_control(self) -> bool:
        with self._lock:
            return self._allow_remote_control

    @property
    def central_hub_url(self) -> str:
        with self._lock:
            return self._central_hub_url

    def load(self) -> None:
        if self._path is None or not self._path.exists():
            return
        try:
            raw = json.loads(self._path.read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
            log.warning("Could not read station roster %s: %s", self._path, exc)
            return
        if not isinstance(raw, dict):
            log.warning("Station roster %s is not a JSON object; ignoring", self._path)
            return
        try:
            allow_rc = bool(raw.get("allow_remote_control", False))
            central = validate_http_url(
                str(raw.get("central_hub_url", "") or ""), allow_empty=True
            )
            slots_raw = raw.get("slots", [])
            if not isinstance(slots_raw, list):
                raise ValueError("slots must be a list")
            slots = [StationSlot.from_dict(item) for item in slots_raw]
            seen_ids: set[str] = set()
            for s in slots:
                if s.slot_id in seen_ids:
                    raise ValueError(f"duplicate slot_id {s.slot_id!r}")
                seen_ids.add(s.slot_id)
        except ValueError as exc:
            log.warning("Invalid station roster %s: %s", self._path, exc)
            return
        with self._lock:
            self._allow_remote_control = allow_rc
            self._central_hub_url = central
            self._slots = slots

    def _save_locked(self) -> None:
        if self._path is None:
            return
        payload = {
            "v": SCHEMA_VERSION,
            "allow_remote_control": self._allow_remote_control,
            "central_hub_url": self._central_hub_url,
            "slots": [s.to_dict() for s in self._slots],
        }
        self._path.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp_name = tempfile.mkstemp(
            prefix=self._path.name + ".", suffix=".tmp", dir=str(self._path.parent)
        )
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                json.dump(payload, fh, indent=2, sort_keys=False)
                fh.write("\n")
            os.replace(tmp_name, self._path)
        except OSError:
            try:
                os.unlink(tmp_name)
            except OSError:
                pass
            raise

    def save(self) -> None:
        with self._lock:
            self._save_locked()

    def snapshot(self) -> dict:
        with self._lock:
            return {
                "allow_remote_control": self._allow_remote_control,
                "central_hub_url": self._central_hub_url,
                "slots": [s.to_dict() for s in self._slots],
            }

    def update(self, body: dict) -> dict:
        """Validate and persist updates to slots / allow_remote_control / central_hub_url."""
        if not isinstance(body, dict):
            raise ValueError("body must be a JSON object")

        with self._lock:
            new_allow_rc = self._allow_remote_control
            new_central = self._central_hub_url
            new_slots = list(self._slots)

            if "allow_remote_control" in body:
                val = body["allow_remote_control"]
                if not isinstance(val, bool):
                    raise ValueError("allow_remote_control must be a boolean")
                new_allow_rc = val

            if "central_hub_url" in body:
                val = body["central_hub_url"]
                if val is None:
                    val = ""
                new_central = validate_http_url(val, allow_empty=True)

            if "slots" in body:
                raw_slots = body["slots"]
                if not isinstance(raw_slots, list):
                    raise ValueError("slots must be a list")
                parsed: list[StationSlot] = []
                seen: set[str] = set()
                for item in raw_slots:
                    slot = StationSlot.from_dict(item)
                    if slot.slot_id in seen:
                        raise ValueError(f"duplicate slot_id {slot.slot_id!r}")
                    seen.add(slot.slot_id)
                    parsed.append(slot)
                new_slots = parsed

            self._allow_remote_control = new_allow_rc
            self._central_hub_url = new_central
            self._slots = new_slots
            self._save_locked()

            return {
                "allow_remote_control": self._allow_remote_control,
                "central_hub_url": self._central_hub_url,
                "slots": [s.to_dict() for s in self._slots],
            }

    def reconcile(
        self,
        supervisor: SkimmerSupervisor,
        *,
        clear_permanent_errors: bool = False,
    ) -> dict:
        """Reconcile running slot-managed skimmers against enabled slots and manifests.

        - Matches each enabled slot's desired modes against installed manifests whose
          bands include the slot's band (or "*").
        - Groups overlapping modes handled by the same manifest into one instance
          with source_id = <host>-<slot_id>-<manifest_id>.
        - Skips instances that previously exited with permanent_error (exit 78)
          unless clear_permanent_errors=True.
        - Stops running slot-managed instances when their slot is disabled/removed
          or their modes no longer match. Never stops manually started instances.
        """
        manifests, _manifest_errors = supervisor.manifests()
        host_slug = _slug(supervisor.host)

        with self._lock:
            slots = list(self._slots)
            managed = set(self._managed_source_ids)

        desired: dict[str, dict] = {}
        for slot in slots:
            if not slot.enabled or not slot.modes:
                continue
            for manifest in sorted(manifests, key=lambda m: m.id):
                if not _manifest_matches_band(manifest, slot.band):
                    continue
                overlap = _manifest_mode_overlap(manifest, slot.modes)
                if not overlap:
                    continue
                source_id = f"{host_slug}-{_slug(slot.slot_id)}-{_slug(manifest.id)}"
                desired[source_id] = {
                    "skimmer_id": manifest.id,
                    "band": slot.band,
                    "modes": overlap,
                    "source_id": source_id,
                    "station": slot.station or None,
                    "receiver": slot.receiver or None,
                    "antenna": slot.antenna or None,
                    "center_hz": slot.center_hz,
                    "span_lo_hz": slot.span_lo_hz,
                    "span_hi_hz": slot.span_hi_hz,
                    "sample_rate_hz": slot.sample_rate_hz,
                    "ui_port": slot.ui_port,
                    "udp_addr": slot.udp_addr,
                    "receiver_opts": slot.receiver_opts,
                }

        snap = supervisor.snapshot()
        instances = snap.get("instances", [])
        running_by_source: dict[str, dict] = {}
        latest_by_source: dict[str, dict] = {}
        for inst in instances:
            sid = inst.get("source_id")
            if not sid:
                continue
            if inst.get("status") == "running":
                running_by_source[sid] = inst
            prev = latest_by_source.get(sid)
            if prev is None or (inst.get("started_ts") or 0) >= (prev.get("started_ts") or 0):
                latest_by_source[sid] = inst

        started: list[dict] = []
        stopped: list[dict] = []
        skipped_perm: list[dict] = []
        errors: list[dict] = []

        # 1. Stop managed instances no longer desired, or whose desired config changed.
        for sid in sorted(managed):
            spec = desired.get(sid)
            running = running_by_source.get(sid)
            if spec is None:
                if running is not None:
                    try:
                        stopped.append(supervisor.stop(sid))
                        running_by_source.pop(sid, None)
                    except SkimmerLaunchError as exc:
                        errors.append(
                            {"source_id": sid, "error": exc.message, "status": exc.status}
                        )
                managed.discard(sid)
                continue

            if running is not None:
                cur_modes = [m.upper() for m in (running.get("modes") or [])]
                want_modes = [m.upper() for m in spec["modes"]]
                changed = (
                    cur_modes != want_modes
                    or (running.get("band") or "").lower() != spec["band"].lower()
                    or (running.get("station") or None) != spec["station"]
                    or (running.get("receiver") or None) != spec["receiver"]
                    or (running.get("antenna") or None) != spec["antenna"]
                )
                if changed:
                    try:
                        stopped.append(supervisor.stop(sid))
                        running_by_source.pop(sid, None)
                    except SkimmerLaunchError as exc:
                        errors.append(
                            {"source_id": sid, "error": exc.message, "status": exc.status}
                        )

        # 2. Start missing desired instances.
        for sid, spec in desired.items():
            if sid in running_by_source:
                managed.add(sid)
                continue
            latest = latest_by_source.get(sid)
            if (
                not clear_permanent_errors
                and latest is not None
                and latest.get("status") == "failed"
                and latest.get("permanent_error")
            ):
                skipped_perm.append(
                    {
                        "source_id": sid,
                        "skimmer_id": spec["skimmer_id"],
                        "last_error": latest.get("last_error"),
                    }
                )
                continue
            try:
                inst = supervisor.start(
                    spec["skimmer_id"],
                    spec["band"],
                    modes=spec["modes"],
                    source_id=sid,
                    station=spec["station"],
                    receiver=spec["receiver"],
                    antenna=spec["antenna"],
                    center_hz=spec["center_hz"],
                    span_lo_hz=spec["span_lo_hz"],
                    span_hi_hz=spec["span_hi_hz"],
                    ui_port=spec["ui_port"],
                    sample_rate_hz=spec["sample_rate_hz"],
                    udp_addr=spec["udp_addr"],
                    receiver_opts=spec["receiver_opts"],
                )
                managed.add(sid)
                started.append(inst)
            except SkimmerLaunchError as exc:
                errors.append(
                    {
                        "source_id": sid,
                        "skimmer_id": spec["skimmer_id"],
                        "error": exc.message,
                        "status": exc.status,
                    }
                )

        with self._lock:
            self._managed_source_ids = managed

        return {
            "started": started,
            "stopped": stopped,
            "skipped_permanent_error": skipped_perm,
            "errors": errors,
        }

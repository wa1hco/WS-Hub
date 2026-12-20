# WS Hub
# Copyright (C) 2026 Jeff Millar, WA1HCO
#
# SPDX-License-Identifier: GPL-3.0-or-later

"""Skimmer launch manager and per-PC station roster (launch contract v1).

WS Hub on each PC discovers drop-in skimmer manifests, launches the skimmers
the operator (or a roster view) selects, and stops them cleanly when the mode
is turned off or the server shuts down. See docs/skimmer-launch-v1.md.

Strictly receive-only: this module only starts and stops skimmer processes.
It never keys a radio, never touches transmit, Enable TX, or the inhibit path,
and never takes station identity from a skimmer.

Pure standard library.
"""

from __future__ import annotations

import json
import logging
import os
import re
import signal
import socket
import subprocess
import sys
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path

log = logging.getLogger(__name__)

MANIFEST_VERSION = 1
PROTOCOLS = ("skim-v1", "wsjtx-udp")
_ID_RE = re.compile(r"^[a-z0-9][a-z0-9_-]*$")
_SOURCE_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$")
DEFAULT_STOP_TIMEOUT_S = 3.0
# Bounded history of finished instances kept in the roster.
MAX_FINISHED_INSTANCES = 50
# Exit-code contract: 0 = clean, EX_CONFIG (78) = permanent config/hardware
# error (do not restart), any other non-zero = transient crash.
EX_CONFIG = 78
ERROR_PREFIX = "WS_HUB_ERROR:"
MAX_LAST_ERROR_CHARS = 240
ALL_BANDS = "*"


class SkimmerLaunchError(Exception):
    """A start/stop request that cannot be honoured.

    status is the HTTP status the roster API answers with: 400 invalid
    input, 404 unknown skimmer or instance, 409 conflict, 500 the skimmer
    program could not be started.
    """

    def __init__(self, status: int, message: str) -> None:
        super().__init__(message)
        self.status = int(status)
        self.message = str(message)


def default_skimmers_dir() -> Path:
    """Drop-in manifest directory for this PC.

    WIMS_SKIMMERS_DIR overrides it (testing or unusual installs).
    Otherwise %LOCALAPPDATA%\\ws-hub\\skimmers on Windows and
    ~/.local/share/ws-hub/skimmers on Linux/macOS.
    """
    override = (os.environ.get("WIMS_SKIMMERS_DIR") or "").strip()
    if override:
        return Path(override).expanduser()
    if sys.platform.startswith("win"):
        base = os.environ.get("LOCALAPPDATA") or str(Path.home() / "AppData" / "Local")
        return Path(base) / "ws-hub" / "skimmers"
    xdg = (os.environ.get("XDG_DATA_HOME") or "").strip()
    base = Path(xdg).expanduser() if xdg else Path.home() / ".local" / "share"
    return base / "ws-hub" / "skimmers"


@dataclass
class SkimmerManifest:
    """One validated <id>.json drop-in manifest."""

    id: str
    name: str
    kind: str
    modes: list[str]
    bands: list[str]
    exec: list[str]
    protocol: str
    supports_multi_instance: bool = False
    cwd: str | None = None
    env: dict[str, str] = field(default_factory=dict)
    path: str = ""
    v: int = MANIFEST_VERSION

    def to_dict(self) -> dict:
        return {
            "v": self.v,
            "id": self.id,
            "name": self.name,
            "kind": self.kind,
            "modes": list(self.modes),
            "bands": list(self.bands),
            "exec": list(self.exec),
            "protocol": self.protocol,
            "supports_multi_instance": self.supports_multi_instance,
            "cwd": self.cwd,
            "env_keys": sorted(self.env),
            "path": self.path,
        }


def _str_list(value, name: str, *, allow_empty: bool = True):
    if value is None:
        if allow_empty:
            return [], None
        return None, f"{name} is required"
    if not isinstance(value, list):
        return None, f"{name} must be a list of strings"
    out: list[str] = []
    for item in value:
        if not isinstance(item, str) or not item.strip():
            return None, f"{name} must be a list of non-empty strings"
        out.append(item)
    if not allow_empty and not out:
        return None, f"{name} must not be empty"
    return out, None


def validate_manifest(data, *, filename: str = "", path: str = ""):
    """Validate parsed manifest JSON: (manifest, None) or (None, error)."""
    if not isinstance(data, dict):
        return None, "manifest must be a JSON object"
    v = data.get("v", MANIFEST_VERSION)
    if isinstance(v, bool) or v != MANIFEST_VERSION:
        return None, f"unsupported manifest version {v!r} (expected 1)"
    mid = data.get("id")
    if not isinstance(mid, str) or not _ID_RE.match(mid):
        return None, "id must match [a-z0-9][a-z0-9_-]*"
    if filename and filename != f"{mid}.json":
        return None, f"file name must be {mid}.json"
    exe, err = _str_list(data.get("exec"), "exec", allow_empty=False)
    if err:
        return None, err
    protocol = data.get("protocol", "skim-v1")
    if protocol not in PROTOCOLS:
        return None, f"protocol must be one of {', '.join(PROTOCOLS)}"
    modes, err = _str_list(data.get("modes"), "modes")
    if err:
        return None, err
    bands, err = _str_list(data.get("bands"), "bands")
    if err:
        return None, err
    bands = [b.strip() for b in (bands or [])]
    if ALL_BANDS in bands and len(bands) > 1:
        return None, 'bands: "*" (all bands) must be the only entry'
    multi = data.get("supports_multi_instance", False)
    if not isinstance(multi, bool):
        return None, "supports_multi_instance must be true or false"
    name = data.get("name", mid)
    if not isinstance(name, str) or not name.strip():
        return None, "name must be a non-empty string"
    kind = data.get("kind", "")
    if not isinstance(kind, str):
        return None, "kind must be a string"
    kind = kind.strip().lower() or (modes[0].lower() if modes else "other")
    cwd = data.get("cwd")
    if cwd is not None and (not isinstance(cwd, str) or not cwd.strip()):
        return None, "cwd must be a non-empty string"
    env_raw = data.get("env") or {}
    if not isinstance(env_raw, dict) or not all(
        isinstance(k, str) and isinstance(val, (str, int, float)) and not isinstance(val, bool)
        for k, val in env_raw.items()
    ):
        return None, "env must be an object of string values"
    env = {k: str(val) for k, val in env_raw.items()}
    return SkimmerManifest(
        id=mid, name=name.strip(), kind=kind, modes=list(modes or []),
        bands=list(bands or []), exec=list(exe or []), protocol=protocol,
        supports_multi_instance=multi, cwd=cwd, env=env, path=path,
    ), None


def discover_skimmer_manifests(skimmers_dir=None):
    """Load every *.json manifest in the drop-in directory.

    Returns (manifests, errors). Invalid or unreadable files are skipped
    with a warning and listed in errors ([{"file", "error"}]) so Setup
    can show them. A missing directory simply means no skimmers installed.
    """
    root = Path(skimmers_dir) if skimmers_dir is not None else default_skimmers_dir()
    manifests: list[SkimmerManifest] = []
    errors: list[dict] = []
    try:
        files = sorted(
            p for p in root.iterdir() if p.is_file() and p.suffix.lower() == ".json"
        )
    except (FileNotFoundError, NotADirectoryError):
        return [], []
    except OSError as exc:
        return [], [{"file": str(root), "error": f"cannot read skimmers folder: {exc}"}]
    seen: set[str] = set()
    for p in files:
        try:
            data = json.loads(p.read_text(encoding="utf-8-sig"))
        except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
            err = f"invalid JSON: {exc}"
            errors.append({"file": p.name, "error": err})
            log.warning("skimmer manifest %s ignored: %s", p, err)
            continue
        man, err = validate_manifest(data, filename=p.name, path=str(p))
        if man is None:
            errors.append({"file": p.name, "error": err or "invalid manifest"})
            log.warning("skimmer manifest %s ignored: %s", p, err)
            continue
        if man.id in seen:
            errors.append({"file": p.name, "error": f"duplicate skimmer id {man.id}"})
            continue
        seen.add(man.id)
        manifests.append(man)
    return manifests, errors


def _slug(text: str) -> str:
    s = re.sub(r"[^a-z0-9]+", "-", str(text).strip().lower()).strip("-")
    return s or "x"


def _opt_str(value, name: str) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str):
        raise SkimmerLaunchError(400, f"{name} must be a string")
    value = value.strip()
    return value or None


def _opt_int(value, name: str, *, minimum: int) -> int | None:
    """Optional whole number >= minimum (ints, integral floats, or digit strings)."""
    if value is None or value == "":
        return None
    bad = SkimmerLaunchError(400, f"{name} must be a whole number >= {minimum}")
    if isinstance(value, bool):
        raise bad
    if isinstance(value, int):
        n = value
    elif isinstance(value, float):
        if not value.is_integer():
            raise bad
        n = int(value)
    elif isinstance(value, str):
        try:
            n = int(value.strip())
        except ValueError:
            raise bad from None
    else:
        raise bad
    if n < minimum:
        raise bad
    return n


def _opt_receiver_opts(value) -> dict | None:
    if value is None:
        return None
    if not isinstance(value, dict):
        raise SkimmerLaunchError(400, "receiver_opts must be a JSON object")
    if not all(isinstance(k, str) for k in value):
        raise SkimmerLaunchError(400, "receiver_opts keys must be strings")
    try:
        json.dumps(value)
    except (TypeError, ValueError):
        raise SkimmerLaunchError(400, "receiver_opts must contain only JSON values") from None
    return dict(value)


def _opt_hz(value, name: str) -> int | None:
    if value is None or value == "":
        return None
    if isinstance(value, bool) or not isinstance(value, (int, float, str)):
        raise SkimmerLaunchError(400, f"{name} must be a frequency in Hz")
    try:
        hz = int(float(value))
    except (TypeError, ValueError):
        raise SkimmerLaunchError(400, f"{name} must be a frequency in Hz") from None
    if hz <= 0:
        raise SkimmerLaunchError(400, f"{name} must be greater than 0")
    return hz


@dataclass
class SkimmerInstance:
    """One skimmer process WS Hub launched (running or finished)."""

    instance_id: str
    skimmer_id: str
    source_id: str
    band: str
    modes: list[str]
    protocol: str
    station: str | None = None
    receiver: str | None = None
    antenna: str | None = None
    center_hz: int | None = None
    span_lo_hz: int | None = None
    span_hi_hz: int | None = None
    pid: int | None = None
    status: str = "running"  # running | stopped | exited
    returncode: int | None = None
    started_ts: float = 0.0
    stopped_ts: float | None = None
    stop_reason: str | None = None
    stderr_tail: str = ""
    ui_port: int | None = None
    sample_rate_hz: int | None = None
    udp_addr: str | None = None
    receiver_opts: dict | None = None
    permanent_error: bool = False
    last_error: str = ""
    stderr_thread: threading.Thread | None = field(default=None, repr=False, compare=False)
    proc: subprocess.Popen | None = field(default=None, repr=False, compare=False)
    stderr_buf: bytearray = field(default_factory=bytearray, repr=False, compare=False)

    def to_dict(self) -> dict:
        return {
            "instance_id": self.instance_id,
            "skimmer_id": self.skimmer_id,
            "source_id": self.source_id,
            "band": self.band,
            "modes": list(self.modes),
            "protocol": self.protocol,
            "station": self.station,
            "receiver": self.receiver,
            "antenna": self.antenna,
            "center_hz": self.center_hz,
            "span_lo_hz": self.span_lo_hz,
            "span_hi_hz": self.span_hi_hz,
            "pid": self.pid,
            "status": self.status,
            "returncode": self.returncode,
            "started_ts": round(self.started_ts, 3) if self.started_ts else None,
            "stopped_ts": round(self.stopped_ts, 3) if self.stopped_ts else None,
            "stop_reason": self.stop_reason,
            "stderr_tail": self.stderr_tail,
            "ui_port": self.ui_port,
            "sample_rate_hz": self.sample_rate_hz,
            "udp_addr": self.udp_addr,
            "receiver_opts": dict(self.receiver_opts) if self.receiver_opts is not None else None,
            "permanent_error": self.permanent_error,
            "last_error": self.last_error,
        }


class SkimmerSupervisor:
    """Launches and supervises this PC's skimmer child processes. Thread-safe."""

    def __init__(self, *, hub_url: str | None = None, host: str | None = None,
                 skimmers_dir=None) -> None:
        self.host = host or socket.gethostname()
        self._hub_url = hub_url
        self._skimmers_dir = Path(skimmers_dir) if skimmers_dir is not None else None
        self._lock = threading.RLock()
        self._instances: dict[str, SkimmerInstance] = {}
        self._counter = 0
        self._closed = False

    # -- configuration ---------------------------------------------------
    @property
    def skimmers_dir(self) -> Path:
        return self._skimmers_dir if self._skimmers_dir is not None else default_skimmers_dir()

    @property
    def hub_url(self) -> str:
        return self._hub_url or "http://127.0.0.1:8787"

    def set_hub_url(self, url: str) -> None:
        with self._lock:
            self._hub_url = url

    def manifests(self):
        return discover_skimmer_manifests(self.skimmers_dir)

    # -- bookkeeping -----------------------------------------------------
    @staticmethod
    def _close_pipes(inst: SkimmerInstance) -> None:
        proc = inst.proc
        if proc is None:
            return
        for pipe in (proc.stdin, proc.stderr):
            try:
                if pipe is not None and not pipe.closed:
                    pipe.close()
            except (OSError, ValueError):
                pass

    def _refresh_locked(self) -> None:
        for inst in self._instances.values():
            if inst.status != "running" or inst.proc is None:
                continue
            rc = inst.proc.poll()
            if rc is not None:
                self._finish_stderr(inst)
                if rc == EX_CONFIG:
                    inst.status = "failed"
                    inst.permanent_error = True
                    inst.stop_reason = inst.stop_reason or "permanent_error"
                else:
                    inst.status = "exited"
                    inst.stop_reason = inst.stop_reason or "exited"
                inst.returncode = rc
                inst.stopped_ts = time.time()
                self._close_pipes(inst)
        finished = [i for i in self._instances.values() if i.status != "running"]
        if len(finished) > MAX_FINISHED_INSTANCES:
            finished.sort(key=lambda i: i.stopped_ts or 0.0)
            for old in finished[: len(finished) - MAX_FINISHED_INSTANCES]:
                self._instances.pop(old.instance_id, None)

    def _find_locked(self, key: str) -> SkimmerInstance | None:
        inst = self._instances.get(key)
        if inst is not None:
            return inst
        matches = [i for i in self._instances.values() if i.source_id == key]
        running = [i for i in matches if i.status == "running"]
        if running:
            return running[-1]
        if matches:
            matches.sort(key=lambda i: i.started_ts)
            return matches[-1]
        return None

    def _next_source_id_locked(self, band: str, kind: str) -> str:
        base = f"{_slug(self.host)}-{_slug(band)}-{_slug(kind)}"
        used = {i.source_id for i in self._instances.values() if i.status == "running"}
        slot = 1
        while f"{base}-{slot}" in used:
            slot += 1
        return f"{base}-{slot}"

    @staticmethod
    def _drain_stderr(inst: SkimmerInstance) -> None:
        proc = inst.proc
        if proc is None or proc.stderr is None:
            return
        try:
            while True:
                chunk = proc.stderr.readline()
                if not chunk:
                    break
                inst.stderr_buf.extend(chunk)
                if len(inst.stderr_buf) > 8192:
                    del inst.stderr_buf[:-4096]
                inst.stderr_tail = bytes(inst.stderr_buf[-2000:]).decode("utf-8", "replace")
                line = chunk.decode("utf-8", "replace").strip()
                if line.startswith(ERROR_PREFIX):
                    reason = line[len(ERROR_PREFIX):].strip()
                    if reason:
                        inst.last_error = reason[:MAX_LAST_ERROR_CHARS]
        except (OSError, ValueError):
            pass

    @staticmethod
    def _finish_stderr(inst: SkimmerInstance) -> None:
        """Give the stderr reader a moment to finish after the child exited,
        so stderr_tail and last_error are complete in the snapshot."""
        t = inst.stderr_thread
        if t is not None and t.is_alive() and t is not threading.current_thread():
            t.join(timeout=1.0)

    # -- lifecycle -------------------------------------------------------
    def start(self, skimmer_id, band, *, modes=None, source_id=None, station=None,
              receiver=None, antenna=None, center_hz=None, span_lo_hz=None,
              span_hi_hz=None, ui_port=None, sample_rate_hz=None, udp_addr=None,
              receiver_opts=None) -> dict:
        """Launch one skimmer instance and return its roster record.

        Raises SkimmerLaunchError (400 / 404 / 409 / 500).
        """
        if not isinstance(skimmer_id, str) or not skimmer_id.strip():
            raise SkimmerLaunchError(400, "skimmer_id is required")
        skimmer_id = skimmer_id.strip()
        if not isinstance(band, str) or not band.strip():
            raise SkimmerLaunchError(400, "band is required")
        band = band.strip()
        if modes is None:
            mode_list = None
        else:
            if isinstance(modes, str):
                modes = modes.split(",")
            mode_list, err = _str_list(modes, "modes")
            if err:
                raise SkimmerLaunchError(400, err)
            mode_list = [m.strip() for m in (mode_list or []) if m.strip()]
        source_id = _opt_str(source_id, "source_id")
        if source_id is not None and not _SOURCE_ID_RE.match(source_id):
            raise SkimmerLaunchError(400, "source_id has invalid characters")
        station = _opt_str(station, "station")
        receiver = _opt_str(receiver, "receiver")
        antenna = _opt_str(antenna, "antenna")
        center = _opt_hz(center_hz, "center_hz")
        lo = _opt_hz(span_lo_hz, "span_lo_hz")
        hi = _opt_hz(span_hi_hz, "span_hi_hz")
        if lo is not None and hi is not None and lo >= hi:
            raise SkimmerLaunchError(400, "span_lo_hz must be below span_hi_hz")
        ui_port = _opt_int(ui_port, "ui_port", minimum=0)
        sample_rate = _opt_int(sample_rate_hz, "sample_rate_hz", minimum=1)
        if udp_addr is not None:
            if not isinstance(udp_addr, str):
                raise SkimmerLaunchError(400, "udp_addr must be a string")
            udp_addr = udp_addr.strip()
            if not udp_addr:
                raise SkimmerLaunchError(400, "udp_addr must not be empty")
        opts = _opt_receiver_opts(receiver_opts)

        with self._lock:
            if self._closed:
                raise SkimmerLaunchError(409, "WS Hub is shutting down")
            self._refresh_locked()
            manifests, errors = self.manifests()
            man = next((m for m in manifests if m.id == skimmer_id), None)
            if man is None:
                bad = next((e for e in errors if e.get("file") == f"{skimmer_id}.json"), None)
                if bad:
                    raise SkimmerLaunchError(
                        404, f"skimmer {skimmer_id} manifest is invalid: {bad['error']}")
                raise SkimmerLaunchError(404, f"unknown skimmer {skimmer_id}")
            running_same = [
                i for i in self._instances.values()
                if i.status == "running" and i.skimmer_id == skimmer_id
            ]
            if running_same and not man.supports_multi_instance:
                raise SkimmerLaunchError(
                    409,
                    f"{man.name} is already running and does not support multiple instances",
                )
            if source_id is not None:
                if any(i.status == "running" and i.source_id == source_id
                       for i in self._instances.values()):
                    raise SkimmerLaunchError(409, f"source_id {source_id} is already running")
            else:
                source_id = self._next_source_id_locked(band, man.kind)
            use_modes = mode_list if mode_list else list(man.modes)

            env = dict(os.environ)
            env.update(man.env)
            # Hub-owned values always win over manifest env or inherited values.
            for k in [k for k in env if k.startswith("WS_HUB_")]:
                del env[k]
            env.update({
                "WS_HUB_URL": self.hub_url,
                "WS_HUB_SOURCE_ID": source_id,
                "WS_HUB_BAND": band,
                "WS_HUB_MODES": ",".join(use_modes),
                "WS_HUB_HEADLESS": "1",
                "WS_HUB_SKIMMER_ID": skimmer_id,
            })
            for key, val in (
                ("WS_HUB_CENTER_HZ", center), ("WS_HUB_SPAN_LO_HZ", lo),
                ("WS_HUB_SPAN_HI_HZ", hi), ("WS_HUB_RECEIVER", receiver),
                ("WS_HUB_ANTENNA", antenna), ("WS_HUB_STATION", station),
                ("WS_HUB_UI_PORT", ui_port), ("WS_HUB_SAMPLE_RATE_HZ", sample_rate),
                ("WS_HUB_UDP_ADDR", udp_addr),
            ):
                if val is not None:
                    env[key] = str(val)
            if opts is not None:
                env["WS_HUB_RECEIVER_OPTS"] = json.dumps(
                    opts, separators=(",", ":"), sort_keys=True)

            kwargs: dict = {}
            if sys.platform.startswith("win"):
                kwargs["creationflags"] = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)

            try:
                proc = subprocess.Popen(
                    list(man.exec),
                    stdin=subprocess.PIPE,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.PIPE,
                    env=env,
                    cwd=os.path.expanduser(man.cwd) if man.cwd else None,
                    **kwargs,
                )
            except (OSError, ValueError) as exc:
                raise SkimmerLaunchError(500, f"could not start {man.name}: {exc}") from None

            self._counter += 1
            inst = SkimmerInstance(
                instance_id=f"{skimmer_id}-{self._counter}",
                skimmer_id=skimmer_id,
                source_id=source_id,
                band=band,
                modes=use_modes,
                protocol=man.protocol,
                station=station,
                receiver=receiver,
                antenna=antenna,
                center_hz=center,
                span_lo_hz=lo,
                span_hi_hz=hi,
                ui_port=ui_port,
                sample_rate_hz=sample_rate,
                udp_addr=udp_addr,
                receiver_opts=opts,
                pid=proc.pid,
                started_ts=time.time(),
                proc=proc,
            )
            self._instances[inst.instance_id] = inst
            inst.stderr_thread = threading.Thread(
                target=self._drain_stderr, args=(inst,),
                name=f"skimmer-stderr-{inst.instance_id}", daemon=True,
            )
            inst.stderr_thread.start()
            log.info("started skimmer %s (%s) pid %s", inst.instance_id, source_id, proc.pid)
            return inst.to_dict()

    @staticmethod
    def _signal_stop(proc: subprocess.Popen) -> None:
        # 1. stdin EOF: WS Hub closes the child's stdin pipe.
        try:
            if proc.stdin is not None and not proc.stdin.closed:
                proc.stdin.close()
        except (OSError, ValueError):
            pass
        # 2. SIGTERM (Linux/macOS) or CTRL_BREAK_EVENT (Windows).
        if proc.poll() is not None:
            return
        try:
            if sys.platform.startswith("win"):
                proc.send_signal(getattr(signal, "CTRL_BREAK_EVENT", signal.SIGTERM))
            else:
                proc.terminate()
        except (OSError, ValueError):
            pass

    @staticmethod
    def _wait_or_kill(proc: subprocess.Popen, deadline: float):
        try:
            return proc.wait(timeout=max(0.05, deadline - time.monotonic()))
        except subprocess.TimeoutExpired:
            try:
                proc.kill()
            except OSError:
                pass
            try:
                return proc.wait(timeout=2.0)
            except subprocess.TimeoutExpired:
                return proc.poll()

    def stop(self, instance_id_or_source_id, timeout: float = DEFAULT_STOP_TIMEOUT_S) -> dict:
        """Stop one instance by instance_id or source_id.

        Unknown -> SkimmerLaunchError 404. An instance that already
        finished is returned unchanged.
        """
        if not isinstance(instance_id_or_source_id, str) or not instance_id_or_source_id.strip():
            raise SkimmerLaunchError(400, "instance_id or source_id is required")
        key = instance_id_or_source_id.strip()
        with self._lock:
            self._refresh_locked()
            inst = self._find_locked(key)
            if inst is None:
                raise SkimmerLaunchError(404, f"no skimmer instance {key}")
            if inst.status != "running" or inst.proc is None:
                return inst.to_dict()
            proc = inst.proc
        self._signal_stop(proc)
        rc = self._wait_or_kill(proc, time.monotonic() + max(0.1, float(timeout)))
        with self._lock:
            if inst.status == "running":
                inst.status = "stopped"
                inst.returncode = rc
                inst.stopped_ts = time.time()
                inst.stop_reason = "requested"
            self._finish_stderr(inst)
            self._close_pipes(inst)
            return inst.to_dict()

    def stop_all(self, timeout: float = DEFAULT_STOP_TIMEOUT_S) -> list[dict]:
        """Stop every running skimmer (server shutdown). Leaves no orphans."""
        with self._lock:
            self._closed = True
            self._refresh_locked()
            running = [i for i in self._instances.values()
                       if i.status == "running" and i.proc is not None]
        # Signal all first so they shut down in parallel, then wait.
        for inst in running:
            self._signal_stop(inst.proc)
        deadline = time.monotonic() + max(0.1, float(timeout))
        out = []
        for inst in running:
            rc = self._wait_or_kill(inst.proc, deadline)
            with self._lock:
                if inst.status == "running":
                    inst.status = "stopped"
                    inst.returncode = rc
                    inst.stopped_ts = time.time()
                    inst.stop_reason = "hub_shutdown"
                self._finish_stderr(inst)
                self._close_pipes(inst)
                out.append(inst.to_dict())
        return out

    def running_pids(self) -> list[int]:
        with self._lock:
            self._refresh_locked()
            return [i.pid for i in self._instances.values()
                    if i.status == "running" and i.pid is not None]

    def snapshot(self) -> dict:
        """JSON-serializable station roster for this PC."""
        manifests, errors = self.manifests()
        with self._lock:
            self._refresh_locked()
            instances = [
                i.to_dict()
                for i in sorted(self._instances.values(), key=lambda i: i.started_ts)
            ]
        return {
            "v": 1,
            "host": self.host,
            "hub_url": self.hub_url,
            "skimmers_dir": str(self.skimmers_dir),
            "manifests": [m.to_dict() for m in manifests],
            "manifest_errors": errors,
            "instances": instances,
        }

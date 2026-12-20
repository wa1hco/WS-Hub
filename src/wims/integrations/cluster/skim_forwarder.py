# WS Hub
# Copyright (C) 2026 Jeff Millar, WA1HCO
#
# SPDX-License-Identifier: GPL-3.0-or-later

"""Non-blocking local-to-central skim-v1 event forwarder (Phase 2).

When a local WS Hub instance is configured with a Central Info Exchange URL
(central_hub_url), accepted POST /api/skim/v1/events batches that did not
arrive with X-WSHub-Forwarded: 1 are queued onto a bounded background deque
and forwarded asynchronously. Local ingest never blocks if the central
exchange is offline or rebooting, and the oldest batch is dropped on overflow.

Strictly receive-only. Pure standard library.
"""

from __future__ import annotations

import collections
import json
import logging
import threading
import urllib.error
import urllib.parse
import urllib.request

log = logging.getLogger(__name__)

HEADER_FORWARDED = "X-WSHub-Forwarded"
DEFAULT_MAX_QUEUE = 500
DEFAULT_TIMEOUT_S = 3.0


def _is_self_target(url: str, local_port: int | None) -> bool:
    if not url or local_port is None:
        return False
    parsed = urllib.parse.urlparse(url)
    host = (parsed.hostname or "").strip().lower()
    if host not in ("127.0.0.1", "localhost", "::1", "0.0.0.0"):
        return False
    port = parsed.port or (443 if parsed.scheme.lower() == "https" else 80)
    return int(port) == int(local_port)


class SkimForwarder:
    """Bounded background worker that forwards skim-v1 event batches upstream."""

    def __init__(
        self,
        *,
        max_queue: int = DEFAULT_MAX_QUEUE,
        timeout_s: float = DEFAULT_TIMEOUT_S,
    ) -> None:
        self._maxlen = max(1, int(max_queue))
        self._timeout_s = float(timeout_s)
        self._lock = threading.Lock()
        self._cond = threading.Condition(self._lock)
        self._queue: collections.deque[dict] = collections.deque()
        self._target_url: str = ""
        self._enabled: bool = False
        self._forwarded_count: int = 0
        self._dropped_count: int = 0
        self._error_count: int = 0
        self._last_error: str | None = None
        self._stop_flag: bool = False
        self._thread: threading.Thread | None = None

    def set_target(self, url: str, *, local_port: int | None = None) -> None:
        clean = (url or "").strip().rstrip("/")
        with self._cond:
            if not clean:
                self._target_url = ""
                self._enabled = False
                self._last_error = None
                self._queue.clear()
                return
            if _is_self_target(clean, local_port):
                self._target_url = clean
                self._enabled = False
                self._last_error = "central_hub_url points to this server (loop avoided)"
                self._queue.clear()
                return
            self._target_url = clean
            self._enabled = True
            self._last_error = None
            self._stop_flag = False
            if self._thread is None or not self._thread.is_alive():
                self._thread = threading.Thread(
                    target=self._run, name="wims-skim-forwarder", daemon=True
                )
                self._thread.start()
            self._cond.notify_all()

    def enqueue(self, payload: dict) -> bool:
        """Queue a skim-v1 batch without blocking. Drops oldest on overflow."""
        if not isinstance(payload, dict):
            return False
        with self._cond:
            if not self._enabled or not self._target_url or self._stop_flag:
                return False
            if len(self._queue) >= self._maxlen:
                self._queue.popleft()
                self._dropped_count += 1
            self._queue.append(payload)
            self._cond.notify()
            return True

    def status(self) -> dict:
        with self._lock:
            return {
                "enabled": self._enabled,
                "target_url": self._target_url,
                "forwarded_count": self._forwarded_count,
                "dropped_count": self._dropped_count,
                "error_count": self._error_count,
                "queued": len(self._queue),
                "last_error": self._last_error,
            }

    def stop(self, timeout: float = 2.0) -> None:
        with self._cond:
            self._stop_flag = True
            self._enabled = False
            self._cond.notify_all()
            thread = self._thread
        if thread is not None and thread.is_alive() and thread is not threading.current_thread():
            thread.join(timeout=timeout)

    def _run(self) -> None:
        while True:
            with self._cond:
                while not self._stop_flag and (not self._enabled or not self._queue):
                    self._cond.wait(timeout=0.5)
                if self._stop_flag:
                    return
                if not self._enabled or not self._queue:
                    continue
                batch = self._queue.popleft()
                target = self._target_url

            endpoint = f"{target}/api/skim/v1/events"
            body = json.dumps(batch).encode("utf-8")
            req = urllib.request.Request(
                endpoint,
                data=body,
                headers={
                    "Content-Type": "application/json",
                    HEADER_FORWARDED: "1",
                    "User-Agent": "WS-Hub/skim-forwarder",
                },
                method="POST",
            )
            try:
                with urllib.request.urlopen(req, timeout=self._timeout_s) as resp:
                    code = getattr(resp, "status", 200)
                    resp.read(4096)
                with self._lock:
                    if 200 <= code < 300:
                        self._forwarded_count += 1
                        self._last_error = None
                    else:
                        self._error_count += 1
                        self._last_error = f"HTTP {code}"
            except urllib.error.HTTPError as exc:
                with self._lock:
                    self._error_count += 1
                    self._last_error = f"HTTP {exc.code}"
            except (urllib.error.URLError, OSError, TimeoutError) as exc:
                with self._lock:
                    self._error_count += 1
                    self._last_error = str(exc)[:200]

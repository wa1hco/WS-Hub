# WS Hub
# Copyright (C) 2026 Jeff Millar, WA1HCO
#
# SPDX-License-Identifier: GPL-3.0-or-later

"""Bounded, launcher-independent output for the WS Hub site server."""

from __future__ import annotations

import functools
import io
import os
import queue
import stat
import sys
import traceback
import threading
import time
import uuid
from pathlib import Path

SERVER_LOG_ENV = "WIMS_SERVER_LOG_FILE"
MAX_BYTES = 2 * 1024 * 1024
BACKUP_COUNT = 3


def server_log_path() -> Path:
    from wims.console.place import state_dir
    return state_dir() / "server.log"


def safe_print(text: str) -> None:
    """Write a diagnostic line without ever stopping a listener."""
    try:
        print(text, file=sys.stderr, flush=True)
    except Exception:
        pass


class _AsyncLog:
    """Keep listener threads moving even if a foreground output pipe is full."""

    def __init__(self) -> None:
        self.q: queue.Queue = queue.Queue(maxsize=100)
        self.lock = threading.Lock()
        self.thread: threading.Thread | None = None

    def _run(self) -> None:
        while True:
            stream, text = self.q.get()
            try:
                if stream is not None:
                    stream.write(text + "\n")
                    stream.flush()
            except Exception:
                pass
            finally:
                self.q.task_done()

    def write(self, text: str) -> None:
        try:
            stream = sys.stderr
            # File-backed server output never waits for another process.
            if isinstance(stream, _FileStream):
                stream.write(text + "\n")
                return
            with self.lock:
                if self.thread is None or not self.thread.is_alive():
                    self.thread = threading.Thread(
                        target=self._run, name="wims-diagnostic-log", daemon=True)
                    self.thread.start()
            self.q.put_nowait((stream, text))
        except Exception:
            pass


def backup_path(path: Path, index: int) -> Path:
    return path.with_name(f"{path.name}.{index}")


class RotatingServerLog:
    """Append to one file and rotate by copy-and-truncate.

    Copy-and-truncate keeps file descriptors 1 and 2 valid across rotations,
    including on Windows, where an open file usually cannot be renamed.
    """

    def __init__(self, path: Path, *, max_bytes: int = MAX_BYTES,
                 backups: int = BACKUP_COUNT, redirect_fds: bool = False) -> None:
        self.path = Path(path)
        self.max_bytes = max_bytes
        self.backups = backups
        self.lock = threading.RLock()
        self.path.parent.mkdir(parents=True, exist_ok=True)
        flags = os.O_WRONLY | os.O_CREAT | os.O_APPEND | getattr(os, "O_BINARY", 0)
        self.fd: int | None = os.open(str(self.path), flags, 0o600)
        self._retry_after = 0.0
        if redirect_fds:
            try:
                os.dup2(self.fd, 1)
                os.dup2(self.fd, 2)
            except OSError:
                pass

    def _rotate(self) -> None:
        assert self.fd is not None
        with open(self.path, "rb") as src:
            data = src.read(self.max_bytes * 2)
        for i in range(self.backups, 1, -1):
            prev = backup_path(self.path, i - 1)
            if prev.exists():
                os.replace(prev, backup_path(self.path, i))
        if self.backups > 0:
            fd = os.open(
                str(backup_path(self.path, 1)),
                os.O_WRONLY | os.O_CREAT | os.O_TRUNC | getattr(os, "O_BINARY", 0),
                0o600,
            )
            with os.fdopen(fd, "wb") as dst:
                dst.write(data)
        os.ftruncate(self.fd, 0)
        # A unique first line lets a launcher following the file detect rotation.
        marker = f"--- WS Hub server log rotated ({uuid.uuid4().hex[:12]}) ---\n"
        os.write(self.fd, marker.encode("utf-8"))

    def write(self, text: str) -> None:
        if not text:
            return
        with self.lock:
            if self.fd is None:
                return
            try:
                data = text.encode("utf-8", "replace")
                limit = max(256, self.max_bytes // 2)
                if len(data) > limit:
                    data = data[:limit - 1] + b"\n"
                size = os.fstat(self.fd).st_size
                if size and size + len(data) > self.max_bytes:
                    if time.monotonic() >= self._retry_after:
                        try:
                            self._rotate()
                        except OSError:
                            self._retry_after = time.monotonic() + 30.0
                    # Never let a persistently failing rotation fill the disk.
                    if os.fstat(self.fd).st_size >= self.max_bytes * 2:
                        os.ftruncate(self.fd, 0)
                        os.write(self.fd, (
                            f"--- WS Hub server log rotated ({uuid.uuid4().hex[:12]}) ---\n"
                        ).encode("utf-8"))
                view = memoryview(data)
                while view:
                    n = os.write(self.fd, view)
                    view = view[n:]
            except Exception:
                # Disk full or unavailable: the server must keep receiving.
                pass

    def close(self) -> None:
        with self.lock:
            if self.fd is not None:
                try:
                    os.close(self.fd)
                except OSError:
                    pass
                self.fd = None


class _FileStream(io.TextIOBase):
    def __init__(self, log: RotatingServerLog | None, fd: int) -> None:
        super().__init__()
        self.log = log
        self.fd = fd

    @property
    def encoding(self) -> str:  # type: ignore[override]
        return "utf-8"

    @property
    def errors(self) -> str:  # type: ignore[override]
        return "replace"

    def writable(self) -> bool:
        return True

    def isatty(self) -> bool:
        return False

    def fileno(self) -> int:
        return self.fd

    def write(self, text: str) -> int:
        if self.log is not None:
            self.log.write(text)
        return len(text)

    def flush(self) -> None:
        pass


class _FallbackState:
    def __init__(self) -> None:
        self.lock = threading.RLock()
        self.failed = False
        self.log: RotatingServerLog | None = None

    def fallback(self, text: str) -> None:
        with self.lock:
            if not self.failed:
                self.failed = True
                try:
                    self.log = RotatingServerLog(server_log_path(), redirect_fds=True)
                except Exception:
                    self.log = None
                    try:
                        null = os.open(os.devnull, os.O_WRONLY)
                        try:
                            os.dup2(null, 1)
                            os.dup2(null, 2)
                        finally:
                            os.close(null)
                    except OSError:
                        pass
            if self.log is not None:
                self.log.write(text)


class _FallbackStream(io.TextIOBase):
    """Foreground output that switches to the server log if its reader leaves."""

    def __init__(self, original, state: _FallbackState) -> None:
        super().__init__()
        self.original = original
        self.state = state

    @property
    def encoding(self) -> str:  # type: ignore[override]
        return getattr(self.original, "encoding", None) or "utf-8"

    @property
    def errors(self) -> str:  # type: ignore[override]
        return getattr(self.original, "errors", None) or "replace"

    def writable(self) -> bool:
        return True

    def isatty(self) -> bool:
        try:
            return bool(not self.state.failed and self.original.isatty())
        except Exception:
            return False

    def fileno(self) -> int:
        return self.original.fileno()

    def write(self, text: str) -> int:
        if self.state.failed:
            self.state.fallback(text)
            return len(text)
        try:
            if self.original is None:
                raise OSError("no output stream")
            self.original.write(text)
        except Exception:
            self.state.fallback(text)
        return len(text)

    def flush(self) -> None:
        if self.state.failed:
            return
        try:
            if self.original is not None:
                self.original.flush()
        except Exception:
            self.state.fallback("")


_async_log = _AsyncLog()


def listener_log(text: str) -> None:
    """Diagnostic output for UDP listeners; never raises and never blocks."""
    _async_log.write(text)


def install_server_output():
    """Configure output for this server process. Returns a restore callback."""
    old_out, old_err = sys.stdout, sys.stderr
    configured = os.environ.pop(SERVER_LOG_ENV, None)
    log = None
    fallback = None
    if configured:
        try:
            log = RotatingServerLog(Path(configured), redirect_fds=True)
        except Exception:
            log = None
            try:
                null = os.open(os.devnull, os.O_WRONLY)
                try:
                    os.dup2(null, 1)
                    os.dup2(null, 2)
                finally:
                    os.close(null)
            except OSError:
                pass
        sys.stdout = _FileStream(log, 1)
        sys.stderr = _FileStream(log, 2)
    else:
        fallback = _FallbackState()
        sys.stdout = _FallbackStream(old_out, fallback)
        sys.stderr = _FallbackStream(old_err, fallback)

    def restore() -> None:
        for stream in (sys.stdout, sys.stderr):
            try:
                stream.flush()
            except Exception:
                pass
        sys.stdout, sys.stderr = old_out, old_err
        # Leave redirected descriptors in place until process exit so that
        # interpreter shutdown cannot write to a broken pipe.

    return restore


_output_depth = 0


def with_server_output(fn):
    """Run a server entry point with launcher-independent output.

    Solo calls the server's main(); the nested call keeps the same streams.
    """
    @functools.wraps(fn)
    def wrapper(*args, **kwargs):
        global _output_depth
        if _output_depth:
            return fn(*args, **kwargs)
        restore = install_server_output()
        _output_depth += 1
        try:
            try:
                return fn(*args, **kwargs)
            except SystemExit as exc:
                if isinstance(exc.code, str):
                    try:
                        print(exc.code, file=sys.stderr, flush=True)
                    except Exception:
                        pass
                    raise SystemExit(1) from None
                raise
            except KeyboardInterrupt:
                raise
            except BaseException:
                try:
                    traceback.print_exc(file=sys.stderr)
                except Exception:
                    pass
                raise SystemExit(1) from None
        finally:
            _output_depth -= 1
            restore()

    return wrapper


class ServerLogTail:
    """Follow the server log for the launcher's Details pane."""

    def __init__(self, path: Path, offset: int | None = None) -> None:
        self.path = Path(path)
        self.pending = b""
        self.prefix = b""
        self.offset = 0
        try:
            with open(self.path, "rb") as f:
                size = os.fstat(f.fileno()).st_size
                self.offset = size if offset is None else offset
                self.prefix = f.read(min(64, self.offset))
        except OSError:
            pass

    def read_lines(self, *, final: bool = False) -> list[str]:
        try:
            with open(self.path, "rb") as f:
                size = os.fstat(f.fileno()).st_size
                head = f.read(64)
                common = min(len(self.prefix), len(head))
                rotated = (
                    size < self.offset
                    or head[:common] != self.prefix[:common]
                    or (self.prefix and len(head) < len(self.prefix))
                )
                chunks = b""
                if rotated:
                    # Recover unread lines from the most recent backup.
                    try:
                        with open(backup_path(self.path, 1), "rb") as old:
                            old_head = old.read(len(self.prefix))
                            if old_head == self.prefix:
                                old.seek(self.offset)
                                chunks += old.read(MAX_BYTES * 2)
                    except OSError:
                        pass
                    self.offset = 0
                f.seek(self.offset)
                chunks += f.read(MAX_BYTES * 2)
                self.offset = f.tell()
                self.prefix = head[:min(64, self.offset)]
        except OSError:
            chunks = b""
        data = self.pending + chunks
        parts = data.split(b"\n")
        self.pending = parts.pop()
        if final and self.pending:
            parts.append(self.pending)
            self.pending = b""
        return [p.decode("utf-8", "replace").rstrip("\r") for p in parts]


def open_server_log(path: Path):
    path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(
        str(path),
        os.O_WRONLY | os.O_CREAT | os.O_APPEND | getattr(os, "O_BINARY", 0),
        0o600,
    )
    return os.fdopen(fd, "ab", buffering=0)

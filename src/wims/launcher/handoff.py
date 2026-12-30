# WS Hub
# Copyright (C) 2026 Jeff Millar, WA1HCO
#
# SPDX-License-Identifier: GPL-3.0-or-later

"""Ask the running WS Hub window to come forward.

The process that owns the launcher lock listens on 127.0.0.1 and writes
``launcher.raise`` next to ``launcher.lock`` (port and a token). A second
start connects, sends the token, and exits. The window is un-minimized,
raised, and focused on the Tk thread. No site console is opened.

If nothing answers, the caller shows a plain-language message.
"""

from __future__ import annotations

import os
import secrets
import shutil
import socket
import subprocess
import sys
import threading
import time
from pathlib import Path

# How long a second start waits for the window to answer.
REQUEST_TIMEOUT_S = 4.0
# No port file yet: the owner is still starting, or this is an older copy.
_MISSING_FILE_S = 0.8
# The listener waits longer than the client so a slow Tk thread can still ack.
_HANDSHAKE_WAIT_S = 8.0
# The window polls this often. A double-click feels immediate.
RAISE_POLL_MS = 150
_TOPMOST_MS = 200
_CMD = "raise"
_ACTIVATE_TIMEOUT_S = 0.75


class _Ticket:
    def __init__(self) -> None:
        self._done = threading.Event()
        self._lock = threading.Lock()
        self.ok = False

    def finish(self, ok: bool) -> None:
        with self._lock:
            if self._done.is_set():
                return
            self.ok = bool(ok)
            self._done.set()

    def wait(self, timeout: float) -> bool:
        self._done.wait(timeout)
        return self.ok


class _RaiseServer:
    def __init__(self, path: Path) -> None:
        self.path = path
        self.token = secrets.token_hex(16)
        self._sock: socket.socket | None = None
        self._port = 0
        self._lock = threading.Lock()
        self._pending: list[_Ticket] = []
        self._clients: list[socket.socket] = []
        self._handlers: list[threading.Thread] = []
        self._stopped = False
        self._thread: threading.Thread | None = None

    def start(self) -> bool:
        sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        try:
            sock.bind(("127.0.0.1", 0))
            sock.listen(8)
            sock.settimeout(0.3)
            _set_nodelay(sock)
        except OSError:
            sock.close()
            return False
        self._sock = sock
        self._port = int(sock.getsockname()[1])
        try:
            _publish(self.path, self._port, self.token)
        except OSError:
            sock.close()
            self._sock = None
            return False
        self._thread = threading.Thread(
            target=self._accept_loop, name="wims-launcher-raise", daemon=True,
        )
        self._thread.start()
        return True

    def address(self) -> tuple[str, int] | None:
        sock = self._sock
        if sock is None:
            return None
        host, port = sock.getsockname()[:2]
        return str(host), int(port)

    def submit(self, ticket: _Ticket) -> None:
        with self._lock:
            if self._stopped:
                ticket.finish(False)
                return
            self._pending.append(ticket)

    def drain(self) -> list[_Ticket]:
        with self._lock:
            items = self._pending
            self._pending = []
        return items

    def pending(self) -> int:
        with self._lock:
            return len(self._pending)

    def stop(self) -> None:
        with self._lock:
            self._stopped = True
            pending = self._pending
            self._pending = []
            clients = list(self._clients)
            sock = self._sock
            self._sock = None
        for ticket in pending:
            ticket.finish(False)
        for conn in clients:
            _close(conn)
        if sock is not None:
            _close(sock)
        thread = self._thread
        if thread is not None and thread is not threading.current_thread():
            thread.join(timeout=1.5)
        for handler in list(self._handlers):
            if handler is not threading.current_thread():
                handler.join(timeout=0.5)
        _remove_if_ours(self.path, self.token)

    def _accept_loop(self) -> None:
        while True:
            with self._lock:
                if self._stopped:
                    return
                sock = self._sock
            if sock is None:
                return
            try:
                conn, addr = sock.accept()
            except socket.timeout:
                continue
            except OSError:
                return
            host = addr[0] if isinstance(addr, tuple) and addr else ""
            if host != "127.0.0.1":
                _close(conn)
                continue
            _set_nodelay(conn)
            with self._lock:
                if self._stopped:
                    _close(conn)
                    return
                self._clients.append(conn)
                worker = threading.Thread(
                    target=self._handle, args=(conn,), daemon=True,
                )
                self._handlers.append(worker)
            worker.start()

    def _handle(self, conn: socket.socket) -> None:
        ticket: _Ticket | None = None
        try:
            conn.settimeout(1.0)
            data = b""
            while b"\n" not in data and len(data) < 80:
                chunk = conn.recv(80)
                if not chunk:
                    return
                data += chunk
            line = data.decode("ascii", "replace").strip()
            if line != f"{_CMD} {self.token}":
                return
            ticket = _Ticket()
            self.submit(ticket)
            if ticket.wait(_HANDSHAKE_WAIT_S) and ticket.ok:
                conn.sendall(b"ok\n")
            else:
                ticket.finish(False)
        except OSError:
            if ticket is not None:
                ticket.finish(False)
        finally:
            _close(conn)
            with self._lock:
                try:
                    self._clients.remove(conn)
                except ValueError:
                    pass


_guard = threading.Lock()
_server: _RaiseServer | None = None


def raise_endpoint_path() -> Path:
    """``launcher.raise`` beside the launcher lock file."""
    from wims.launcher.singleton import _lock_path

    return _lock_path().with_name("launcher.raise")


def start_raise_server() -> bool:
    """Listen on localhost and publish the port. Idempotent.

    False means this process could not listen. The window still opens;
    a later double-click then says the window did not answer.
    """
    global _server
    with _guard:
        if _server is not None:
            return _server.address() is not None
        server = _RaiseServer(raise_endpoint_path())
        if not server.start():
            return False
        _server = server
        return True


def stop_raise_server() -> None:
    """Close the listener and remove the port file if it is still ours."""
    global _server
    with _guard:
        server = _server
        _server = None
    if server is not None:
        server.stop()


def raise_server_address() -> tuple[str, int] | None:
    """``(host, port)`` of this process's listener, if it is up."""
    with _guard:
        server = _server
    if server is None:
        return None
    return server.address()


def pending_raise_count() -> int:
    with _guard:
        server = _server
    if server is None:
        return 0
    return server.pending()


def request_running_launcher(*, timeout: float = REQUEST_TIMEOUT_S) -> bool:
    """Ask the running launcher to show its window.

    True when it answered ``ok``. False when no listener is published, the
    connection fails, or the window does not answer before ``timeout``.
    """
    deadline = time.monotonic() + max(0.05, float(timeout))
    miss_deadline = time.monotonic() + min(_MISSING_FILE_S, float(timeout))
    seen = False
    while True:
        now = time.monotonic()
        if now >= deadline:
            return False
        if not seen and now >= miss_deadline:
            return False
        found = _read_endpoint()
        if found is None:
            _pause(deadline)
            continue
        seen = True
        port, token = found
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return False
        try:
            conn = socket.create_connection(
                ("127.0.0.1", port), timeout=max(0.05, min(0.5, remaining)),
            )
        except OSError:
            _pause(deadline)
            continue
        try:
            _set_nodelay(conn)
            conn.settimeout(max(0.05, deadline - time.monotonic()))
            conn.sendall(f"{_CMD} {token}\n".encode("ascii"))
            buf = b""
            while b"\n" not in buf and len(buf) < 32:
                chunk = conn.recv(32)
                if not chunk:
                    break
                buf += chunk
            if buf.strip() == b"ok":
                return True
        except socket.timeout:
            return False
        except OSError:
            pass
        finally:
            _close(conn)
        _pause(deadline)


def service_raise_requests(root) -> int:
    """Present ``root`` for every queued request and acknowledge them.

    Call from the Tk thread. Returns how many requests were acknowledged.
    """
    with _guard:
        server = _server
    if server is None:
        return 0
    tickets = server.drain()
    if not tickets:
        return 0
    try:
        present_launcher_window(root)
    except Exception:
        for ticket in tickets:
            ticket.finish(False)
        return 0
    for ticket in tickets:
        ticket.finish(True)
    return len(tickets)


def _window_id(value, *, hexadecimal: bool = False) -> int | None:
    try:
        if isinstance(value, str):
            text = value.strip()
            number = int(text, 16 if hexadecimal else 10)
        elif isinstance(value, int) and not isinstance(value, bool):
            number = value
        else:
            return None
        return number if 0 < number <= 0xFFFFFFFF else None
    except (TypeError, ValueError):
        return None


def _managed_x11_window(window_id: int, display_name: str | None = None) -> int | None:
    """Find the window-manager client containing this Tk window.

    Tk puts its inner window inside a wrapper. The window manager may then
    put that wrapper inside a decorative frame. Only the wrapper is listed
    in _NET_CLIENT_LIST; wm_frame() usually names the decorative frame.
    """
    import ctypes as c

    x = c.CDLL("libX11.so.6")
    pointer = c.c_void_p
    window = c.c_ulong

    def bind(name, restype, args):
        fn = getattr(x, name)
        fn.restype = restype
        fn.argtypes = args
        return fn

    open_display = bind("XOpenDisplay", pointer, [c.c_char_p])
    close_display = bind("XCloseDisplay", c.c_int, [pointer])
    query = bind(
        "XQueryTree", c.c_int,
        [pointer, window, c.POINTER(window), c.POINTER(window),
         c.POINTER(c.POINTER(window)), c.POINTER(c.c_uint)],
    )
    intern = bind("XInternAtom", window, [pointer, c.c_char_p, c.c_int])
    getprop = bind(
        "XGetWindowProperty", c.c_int,
        [pointer, window, window, c.c_long, c.c_long, c.c_int, window,
         c.POINTER(window), c.POINTER(c.c_int), c.POINTER(window),
         c.POINTER(window), c.POINTER(pointer)],
    )
    free = bind("XFree", c.c_int, [pointer])
    sync = bind("XSync", c.c_int, [pointer, c.c_int])
    handler_type = c.CFUNCTYPE(c.c_int, pointer, pointer)
    set_handler = bind("XSetErrorHandler", pointer, [pointer])

    display = open_display(display_name.encode("utf-8") if display_name else None)
    if not display:
        return None
    # A window can disappear while the launcher is closing. Do not let an
    # X protocol error terminate the launcher.
    handler = handler_type(lambda _display, _event: 0)
    previous = set_handler(c.cast(handler, pointer))
    try:
        current = window_id
        chain: list[int] = []
        root_id = 0
        for _ in range(20):
            root, parent = window(), window()
            children = c.POINTER(window)()
            count = c.c_uint()
            ok = query(
                display, current, c.byref(root), c.byref(parent),
                c.byref(children), c.byref(count),
            )
            if children:
                free(c.cast(children, pointer))
            if not ok:
                break
            chain.append(current)
            root_id = root.value
            if not parent.value or parent.value == root.value:
                break
            current = parent.value
        if not root_id:
            return None
        for name in (b"_NET_CLIENT_LIST", b"_WIN_CLIENT_LIST"):
            atom = intern(display, name, 1)
            if not atom:
                continue
            typ, count, after = window(), window(), window()
            fmt, data = c.c_int(), pointer()
            try:
                status = getprop(
                    display, root_id, atom, 0, 65536, 0, 0,
                    c.byref(typ), c.byref(fmt), c.byref(count),
                    c.byref(after), c.byref(data),
                )
                if status == 0 and data.value and fmt.value == 32:
                    items = c.cast(data, c.POINTER(window))
                    clients = {items[i] for i in range(count.value)}
                    for item in chain:
                        if item in clients:
                            return item
            finally:
                if data.value:
                    free(data)
        return None
    finally:
        sync(display, 0)
        set_handler(previous)
        close_display(display)


def _activate_linux_window(root) -> bool:
    """Ask the Linux window manager to activate the launcher. Never raises."""
    try:
        if not sys.platform.startswith("linux"):
            return False
        frame = inner = None
        try:
            frame = _window_id(root.wm_frame(), hexadecimal=True)
        except Exception:
            pass
        try:
            inner = _window_id(root.winfo_id())
        except Exception:
            pass
        fallback = frame or inner
        if fallback is None:
            return False

        display_name = None
        try:
            screen = root.winfo_screen()
            if isinstance(screen, str) and screen:
                display_name = screen
        except Exception:
            pass
        display_name = display_name or os.environ.get("DISPLAY")
        if not display_name:
            return False

        wmctrl = shutil.which("wmctrl")
        xdotool = shutil.which("xdotool")
        if not wmctrl and not xdotool:
            return False

        managed = None
        try:
            managed = _managed_x11_window(inner or fallback, display_name)
        except Exception:
            pass
        candidates = [managed] if managed else [fallback]
        if not managed and inner and inner not in candidates:
            candidates.append(inner)
        env = dict(os.environ)
        env["DISPLAY"] = display_name
        deadline = time.monotonic() + 2 * _ACTIVATE_TIMEOUT_S
        for window_id in candidates:
            commands: list[list[str]] = []
            if wmctrl:
                commands.append([wmctrl, "-i", "-a", f"0x{window_id:x}"])
            if xdotool:
                commands.append([xdotool, "windowactivate", str(window_id)])
            for command in commands:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return False
                try:
                    result = subprocess.run(
                        command,
                        stdin=subprocess.DEVNULL,
                        stdout=subprocess.DEVNULL,
                        stderr=subprocess.DEVNULL,
                        timeout=min(_ACTIVATE_TIMEOUT_S, remaining),
                        check=False,
                        env=env,
                    )
                    # wmctrl can return zero without finding the window.
                    # Only a resolved client confirms that the ID is correct.
                    if result.returncode == 0 and managed:
                        return True
                except Exception:
                    continue
        return False
    except Exception:
        return False


def present_launcher_window(root, *, topmost_ms: int = _TOPMOST_MS) -> None:
    """Un-minimize, raise, and focus. Topmost is only a brief toggle."""
    root.deiconify()
    root.lift()
    try:
        root.focus_force()
    except Exception:
        pass
    try:
        root.attributes("-topmost", True)
    except Exception:
        _activate_linux_window(root)
        return
    update = getattr(root, "update_idletasks", None)
    if callable(update):
        try:
            update()
        except Exception:
            pass

    activation = {"done": True}

    def _drop_topmost() -> None:
        try:
            root.attributes("-topmost", False)
        except Exception:
            pass
        try:
            root.lift()
        except Exception:
            pass
        try:
            root.focus_force()
        except Exception:
            pass
        if not activation["done"]:
            _activate_linux_window(root)

    try:
        root.after(max(0, int(topmost_ms)), _drop_topmost)
    except Exception:
        _drop_topmost()
    activation["done"] = _activate_linux_window(root)


def _read_endpoint() -> tuple[int, str] | None:
    path = raise_endpoint_path()
    try:
        text = path.read_text(encoding="ascii").strip()
    except OSError:
        return None
    parts = text.split()
    if len(parts) != 2 or not parts[0].isdigit():
        return None
    port = int(parts[0])
    token = parts[1]
    if not 1 <= port <= 65535:
        return None
    if not token or len(token) > 80 or any(ch not in "0123456789abcdef" for ch in token):
        return None
    return port, token


def _publish(path: Path, port: int, token: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    data = f"{port} {token}\n".encode("ascii")
    try:
        fd = os.open(str(tmp), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        try:
            os.write(fd, data)
        finally:
            os.close(fd)
        os.replace(tmp, path)
    except OSError:
        try:
            tmp.unlink()
        except OSError:
            pass
        raise


def _remove_if_ours(path: Path, token: str) -> None:
    try:
        text = path.read_text(encoding="ascii")
    except OSError:
        return
    if token and token in text.split():
        try:
            path.unlink()
        except OSError:
            pass
    tmp = path.with_name(path.name + ".tmp")
    try:
        tmp.unlink()
    except OSError:
        pass


def _pause(deadline: float) -> None:
    remaining = deadline - time.monotonic()
    if remaining > 0:
        time.sleep(min(0.05, remaining))


def _set_nodelay(sock: socket.socket) -> None:
    try:
        sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
    except OSError:
        pass


def _close(sock: socket.socket) -> None:
    try:
        sock.close()
    except OSError:
        pass

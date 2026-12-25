"""Key injection backends for the host (controlled) side.

XTEST, through `controller.synthesize_key_event`, covers Xorg and
XWayland clients but cannot reach native Wayland clients. This module
adds the backends that can, plus one that covers Orca builds which have
no controller hook at all:

- the XDG RemoteDesktop portal (GNOME and KDE Wayland; the compositor
  asks the user once to allow keyboard control),
- ydotool (uinput; any compositor, needs ydotoold running),
- xdotool (X11, and XWayland clients on Wayland).

Backend order follows the session: Wayland tries ydotool, portal,
xdotool; Xorg tries xdotool, ydotool, portal. The caller only prefers
this module when it is the better path -- always on Wayland, and on Xorg
when the controller hook is missing (released Orca) or failed.

Everything here runs on a worker thread. Portal setup can block on the
user's consent dialog, and key injection does subprocess calls; neither
may freeze Orca's GLib main loop. The queue is FIFO, so key order on the
wire is preserved.
"""

from __future__ import annotations

import os
import queue
import shutil
import subprocess
import threading
import time
import uuid
from typing import Any, Callable

PORTAL_BUS_NAME = "org.freedesktop.portal.Desktop"
PORTAL_OBJECT_PATH = "/org/freedesktop/portal/desktop"
PORTAL_REMOTE_DESKTOP_IFACE = "org.freedesktop.portal.RemoteDesktop"
PORTAL_REQUEST_IFACE = "org.freedesktop.portal.Request"
PORTAL_KEYBOARD = 1 << 0
_PORTAL_CONSENT_TIMEOUT_SECONDS = 180
_PORTAL_CALL_TIMEOUT_MS = 5000

_WAYLAND_BACKENDS = ("ydotool", "portal", "xdotool")
_XORG_BACKENDS = ("xdotool", "ydotool", "portal")


def is_wayland_session() -> bool:
    """True when this is a Wayland session (compositor-provided input)."""

    return (
        os.environ.get("XDG_SESSION_TYPE", "").lower() == "wayland"
        or bool(os.environ.get("WAYLAND_DISPLAY"))
    )


def resolve_keysym(keysym: int) -> "tuple[str | None, int | None]":
    """Return (xdg key name, evdev keycode) for keysym.

    Call on the GLib main thread: it touches GDK. The evdev code is the
    X keycode minus 8, which is the mapping every evdev-based X server
    uses, and it follows the user's actual layout.
    """

    name = None
    evdev = None
    try:
        import gi  # pylint: disable=import-outside-toplevel

        gi.require_version("Gdk", "3.0")
        from gi.repository import Gdk  # pylint: disable=import-outside-toplevel

        name = Gdk.keyval_name(keysym) or None
        if name and keysym >> 16 == 0x1008 and not name.startswith("XF86"):
            # GDK drops the prefix; xdotool ignores the short name.
            name = "XF86" + name
        display = Gdk.Display.get_default()
        if display is not None:
            keymap = Gdk.Keymap.get_for_display(display)
            found, entries = keymap.get_entries_for_keyval(keysym)
            if found and entries:
                keycode = int(entries[0].keycode) - 8
                if keycode > 0:
                    evdev = keycode
    except Exception:  # pylint: disable=broad-except
        pass
    return name, evdev


def _load_gio() -> "tuple[Any, Any]":
    """Import GLib and Gio lazily (only the worker thread needs them)."""

    import gi  # pylint: disable=import-outside-toplevel

    from gi.repository import Gio, GLib  # pylint: disable=import-outside-toplevel

    return GLib, Gio


# How long a failed xdotool or ydotool is skipped before trying it again.
_RETRY_FAILED_SECONDS = 10.0


class _PortalKeyboard:
    """Keyboard injection through the XDG RemoteDesktop portal."""

    def __init__(self, log: Callable[[str], None]) -> None:
        self._log = log
        self._lock = threading.RLock()
        self._bus: Any = None
        self._session: Any = None
        self._started = False
        self.denied = False
        self.unavailable = False
        self._warned = False

    def send(self, keysym: int, pressed: bool) -> bool:
        """Notify one keyboard event. Returns True when the portal took it."""

        if self.unavailable or self.denied:
            return False
        try:
            if not self._ensure_session():
                return False
            GLib, Gio = _load_gio()
            self._bus.call_sync(
                PORTAL_BUS_NAME,
                PORTAL_OBJECT_PATH,
                PORTAL_REMOTE_DESKTOP_IFACE,
                "NotifyKeyboardKeysym",
                GLib.Variant(
                    "(oa{sv}iu)",
                    (self._session, {}, int(keysym), 1 if pressed else 0),
                ),
                None,
                Gio.DBusCallFlags.NONE,
                _PORTAL_CALL_TIMEOUT_MS,
                None,
            )
            return True
        except Exception as error:  # pylint: disable=broad-except
            self._started = False
            self._fail(f"RemoteDesktop portal key injection failed: {error}")
            return False

    def _ensure_session(self) -> bool:
        with self._lock:
            if self._started:
                return True
            if self.denied or self.unavailable:
                return False

            GLib, Gio = _load_gio()
            try:
                self._bus = self._session_bus(GLib, Gio)
            except Exception as error:  # pylint: disable=broad-except
                self.unavailable = True
                self._fail(f"no session bus for the RemoteDesktop portal: {error}")
                return False

            session_token = self._new_token("session")
            created = self._request(
                "CreateSession",
                lambda token: GLib.Variant("(a{sv})", ({
                    "handle_token": GLib.Variant("s", token),
                    "session_handle_token": GLib.Variant("s", session_token),
                },)),
            )
            self._session = self._unpack(created.get("session_handle"))
            if not self._session:
                self.unavailable = True
                self._fail("RemoteDesktop portal returned no session handle")
                return False

            self._request(
                "SelectDevices",
                lambda token: GLib.Variant("(oa{sv})", (
                    self._session,
                    {
                        "handle_token": GLib.Variant("s", token),
                        "types": GLib.Variant("u", PORTAL_KEYBOARD),
                    },
                )),
            )
            started = self._request(
                "Start",
                lambda token: GLib.Variant("(osa{sv})", (
                    self._session,
                    "",
                    {"handle_token": GLib.Variant("s", token)},
                )),
            )
            devices = self._unpack(started.get("devices"), 0) or 0
            if not int(devices) & PORTAL_KEYBOARD:
                self.denied = True
                self._fail("RemoteDesktop portal: keyboard access was not granted")
                return False
            self._started = True
            return True

    @staticmethod
    def _session_bus(GLib: Any, Gio: Any) -> Any:
        """Connect to the session bus without X11 autolaunch.

        Gio.bus_get_sync falls back to dbus-launch when
        DBUS_SESSION_BUS_ADDRESS is unset, which can block for a long
        time -- and this call would then hold the injection worker (and
        every queued key) behind it. Use the standard runtime socket
        instead, and fail fast when there is none.
        """

        address = os.environ.get("DBUS_SESSION_BUS_ADDRESS")
        if not address:
            runtime_dir = os.environ.get("XDG_RUNTIME_DIR") or GLib.get_user_runtime_dir()
            socket_path = os.path.join(runtime_dir or "", "bus")
            if not os.path.exists(socket_path):
                raise RuntimeError("no session bus socket")
            address = f"unix:path={socket_path}"
        return Gio.DBusConnection.new_for_address_sync(
            address,
            Gio.DBusConnectionFlags.AUTHENTICATION_CLIENT
            | Gio.DBusConnectionFlags.MESSAGE_BUS_CONNECTION,
            None,
            None,
        )

    def _request(self, method: str, params_factory: Callable[[str], Any]) -> dict:
        """Send one portal request and wait for its Response signal."""

        GLib, _Gio = _load_gio()
        context = GLib.MainContext.new()
        context.push_thread_default()
        try:
            return self._request_on_context(method, params_factory, context)
        finally:
            context.pop_thread_default()

    def _request_on_context(
        self, method: str, params_factory: Callable[[str], Any], context: Any,
    ) -> dict:
        GLib, Gio = _load_gio()
        token = self._new_token(method.lower())
        expected_path = self._request_path(token)
        result: dict[str, Any] = {"done": False, "response": None, "results": None}
        loop = GLib.MainLoop.new(context, False)

        def on_response(
            _connection, _sender, _path, _iface, _signal, parameters, _user_data,
        ) -> None:
            response, results = parameters.unpack()
            result["done"] = True
            result["response"] = response
            result["results"] = results
            loop.quit()

        subscriptions = [
            self._bus.signal_subscribe(
                PORTAL_BUS_NAME, PORTAL_REQUEST_IFACE, "Response",
                expected_path, None, Gio.DBusSignalFlags.NONE, on_response, None,
            ),
        ]
        timeout = GLib.timeout_source_new_seconds(_PORTAL_CONSENT_TIMEOUT_SECONDS)
        timeout.set_callback(lambda *_args: loop.quit())
        timeout.attach(context)
        try:
            reply = self._bus.call_sync(
                PORTAL_BUS_NAME, PORTAL_OBJECT_PATH, PORTAL_REMOTE_DESKTOP_IFACE,
                method, params_factory(token), GLib.VariantType.new("(o)"),
                Gio.DBusCallFlags.NONE, _PORTAL_CALL_TIMEOUT_MS, None,
            )
            request_path = reply.unpack()[0]
            if request_path != expected_path:
                subscriptions.append(self._bus.signal_subscribe(
                    PORTAL_BUS_NAME, PORTAL_REQUEST_IFACE, "Response",
                    request_path, None, Gio.DBusSignalFlags.NONE, on_response, None,
                ))
            if not result["done"]:
                loop.run()
        finally:
            try:
                timeout.destroy()
            except Exception:  # pylint: disable=broad-except
                pass
            for subscription in subscriptions:
                self._bus.signal_unsubscribe(subscription)

        if not result["done"]:
            raise RuntimeError(f"timed out waiting for portal {method} response")
        if result["response"] == 1:
            self.denied = True
            raise PermissionError(f"portal {method} was denied")
        if result["response"] != 0:
            raise RuntimeError(f"portal {method} failed with response {result['response']}")
        return result["results"] or {}

    def _request_path(self, token: str) -> str:
        sender = self._bus.get_unique_name()[1:].replace(".", "_")
        return f"/org/freedesktop/portal/desktop/request/{sender}/{token}"

    def _fail(self, message: str) -> None:
        if self._warned:
            return
        self._warned = True
        self._log(f"key injection: {message}")

    @staticmethod
    def _new_token(prefix: str) -> str:
        return f"orcaremote_{prefix}_{uuid.uuid4().hex}"

    @staticmethod
    def _unpack(value: Any, default: Any = None) -> Any:
        if value is None:
            return default
        if hasattr(value, "unpack"):
            return value.unpack()
        return value


class KeyInjector:
    """Runs key injection off the GLib thread, picking a working backend."""

    def __init__(
        self,
        log: Callable[[str], None],
        fallback: "Callable[[int, bool], None] | None" = None,
    ) -> None:
        self._log = log
        # Gets each key no backend took, on the worker thread. Without it
        # a release lost here would leave the key held down.
        self._fallback = fallback
        self._queue: "queue.Queue[tuple[int, bool, str | None, int | None]]" = queue.Queue()
        self._thread: threading.Thread | None = None
        self._portal = _PortalKeyboard(log)
        self._backend: str | None = None
        # Backend -> when it last failed. Most failures persist (ydotoold
        # not running, no uinput), so retrying on every key would add a
        # timeout to every keystroke; but one slow xdotool call must not
        # end remote typing for good, so they are retried after a pause.
        self._failed: dict[str, float] = {}
        self._exhausted = False

    @property
    def exhausted(self) -> bool:
        """True while no backend works; the caller should use the controller."""

        return self._exhausted and not any(
            self._available(backend) for backend in self._order()
        )

    def reset(self) -> None:
        """Forget failures: the user connected again and may have fixed them.

        A working portal session is kept, so nobody is asked twice.
        """

        if "portal" in self._failed or self._portal.denied or self._portal.unavailable:
            self._portal = _PortalKeyboard(self._log)
        self._failed = {}
        self._exhausted = False

    def _order(self) -> "list[str]":
        order = list(_WAYLAND_BACKENDS if is_wayland_session() else _XORG_BACKENDS)
        if self._backend in order:
            order.remove(self._backend)
            order.insert(0, self._backend)
        return order

    def send(self, keysym: int, pressed: bool, name: "str | None" = None,
             evdev: "int | None" = None) -> None:
        """Queue one key event (called from the GLib thread)."""

        self._ensure_thread()
        self._queue.put((int(keysym), bool(pressed), name, evdev))

    def _ensure_thread(self) -> None:
        if self._thread is not None:
            return
        self._thread = threading.Thread(
            target=self._run, name="orca-remote-inject", daemon=True,
        )
        self._thread.start()

    def _run(self) -> None:
        while True:
            keysym, pressed, name, evdev = self._queue.get()
            try:
                self._exhausted = not self._dispatch(keysym, pressed, name, evdev)
                if self._exhausted and self._fallback is not None:
                    self._fallback(keysym, pressed)
            except Exception as error:  # pylint: disable=broad-except
                self._log(f"key injection failed: {error}")

    def _dispatch(self, keysym: int, pressed: bool, name: "str | None",
                  evdev: "int | None") -> bool:
        order = self._order()
        usable = [
            backend for backend in order
            if self._usable(backend, name, evdev)
        ]
        if not usable and any(self._available(backend) for backend in order):
            # Only this key is unmappable: drop it, keep the backend.
            self._log(f"key injection: no mapping for keysym 0x{keysym:x}")
            return True
        if not usable:
            self._fail_once(
                "no external backend available on this session "
                "(install xdotool or ydotool, or allow the RemoteDesktop "
                "portal); falling back to XTEST"
            )
            return False

        for backend in usable:
            # Try twice: a lost release would leave the key held down.
            if backend == "xdotool":
                ok = self._send_xdotool(name, pressed) or self._send_xdotool(name, pressed)
            elif backend == "ydotool":
                ok = self._send_ydotool(evdev, pressed) or self._send_ydotool(evdev, pressed)
            else:
                ok = self._portal.send(keysym, pressed)
            if ok:
                self._failed.pop(backend, None)
                if self._backend != backend:
                    self._backend = backend
                    self._log(f"key injection backend: {backend}")
                return True
            self._failed[backend] = time.monotonic()
            self._log(f"key injection: {backend} failed")
        return any(self._available(backend) for backend in order)

    def _usable(self, backend: str, name: "str | None", evdev: "int | None") -> bool:
        if (backend == "xdotool" and not name) or (backend == "ydotool" and not evdev):
            return False
        return self._available(backend)

    def _available(self, backend: str) -> bool:
        failed_at = self._failed.get(backend)
        if failed_at is not None and (
            # Retrying the portal would ask for consent again; reset() does.
            backend == "portal"
            or time.monotonic() - failed_at < _RETRY_FAILED_SECONDS
        ):
            return False
        if backend != "portal":
            return shutil.which(backend) is not None
        # The portal needs only the session bus; the first call tells us
        # whether it exists and whether the user grants keyboard access.
        return not (self._portal.denied or self._portal.unavailable)

    def _fail_once(self, message: str) -> None:
        if self.exhausted:
            return
        self._log(f"key injection: {message}")

    @staticmethod
    def _send_xdotool(name: str, pressed: bool) -> bool:
        try:
            result = subprocess.run(
                ["xdotool", "keydown" if pressed else "keyup", name],
                capture_output=True,
                timeout=2,
            )
            return result.returncode == 0
        except Exception:  # pylint: disable=broad-except
            return False

    @staticmethod
    def _send_ydotool(evdev: int, pressed: bool) -> bool:
        try:
            result = subprocess.run(
                ["ydotool", "key", f"{evdev}:{1 if pressed else 0}"],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=2,
            )
            return result.returncode == 0
        except Exception:  # pylint: disable=broad-except
            return False

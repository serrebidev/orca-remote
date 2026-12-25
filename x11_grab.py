"""Whole-keyboard X11 grab for the master side.

AT-SPI key grabs are passive per-key grabs, and X11 gives a passive
grab to only one client per key+modifier. The window manager already
holds Alt+Tab, the panel menu holds Super, and so on, so those keys
never reach the remote no matter what Orca asks for. An active
XGrabKeyboard outranks every passive grab: while it is held, all keys
come to us and nothing local (window manager, menus, focused app, or
Orca itself) sees them.

The grab lives on its own X connection in a worker thread, which owns
that connection completely. Keys are handed to the GLib main thread
through `post`; the main thread does the forwarding and runs our own
commands, since Orca cannot see the keys to dispatch them.

Ways the grab is released, so the keyboard can't be lost:
  - stop() (leaving the remote, disconnect, transport loss, disable)
  - the main loop stops calling heartbeat() for `stall_timeout` seconds
  - any error in the worker thread
  - the process exits (the X server drops the connection's grab)
Ctrl+Alt+F-key console switching is handled by the X server itself
and keeps working during the grab.

X11 only. Under Wayland, XGrabKeyboard on XWayland reaches only X
clients, so callers keep the AT-SPI grab there.
"""

from __future__ import annotations

import ctypes
import ctypes.util
import os
import select
import threading
import time
from typing import Any, Callable

# X protocol constants.
_KEY_PRESS = 2
_KEY_RELEASE = 3
_GRAB_MODE_ASYNC = 1
_GRAB_SUCCESS = 0
_CURRENT_TIME = 0

_GRAB_STATUS_NAMES = {
    0: "GrabSuccess",
    1: "AlreadyGrabbed",
    2: "GrabInvalidTime",
    3: "GrabNotViewable",
    4: "GrabFrozen",
}


class _XKeyEvent(ctypes.Structure):
    _fields_ = [
        ("type", ctypes.c_int),
        ("serial", ctypes.c_ulong),
        ("send_event", ctypes.c_int),
        ("display", ctypes.c_void_p),
        ("window", ctypes.c_ulong),
        ("root", ctypes.c_ulong),
        ("subwindow", ctypes.c_ulong),
        ("time", ctypes.c_ulong),
        ("x", ctypes.c_int),
        ("y", ctypes.c_int),
        ("x_root", ctypes.c_int),
        ("y_root", ctypes.c_int),
        ("state", ctypes.c_uint),
        ("keycode", ctypes.c_uint),
        ("same_screen", ctypes.c_int),
    ]


class _XEvent(ctypes.Union):
    _fields_ = [
        ("type", ctypes.c_int),
        ("xkey", _XKeyEvent),
        ("pad", ctypes.c_long * 24),
    ]


_xlib: Any = None


def _load_xlib() -> Any:
    """Load libX11 and declare the few calls we use. None if unavailable."""

    global _xlib
    if _xlib is not None:
        return _xlib
    path = ctypes.util.find_library("X11") or "libX11.so.6"
    try:
        lib = ctypes.CDLL(path)
    except OSError:
        return None
    dpy = ctypes.c_void_p
    lib.XOpenDisplay.argtypes = [ctypes.c_char_p]
    lib.XOpenDisplay.restype = dpy
    lib.XCloseDisplay.argtypes = [dpy]
    lib.XDefaultRootWindow.argtypes = [dpy]
    lib.XDefaultRootWindow.restype = ctypes.c_ulong
    lib.XConnectionNumber.argtypes = [dpy]
    lib.XGrabKeyboard.argtypes = [
        dpy, ctypes.c_ulong, ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_ulong,
    ]
    lib.XUngrabKeyboard.argtypes = [dpy, ctypes.c_ulong]
    lib.XPending.argtypes = [dpy]
    lib.XNextEvent.argtypes = [dpy, ctypes.POINTER(_XEvent)]
    lib.XLookupString.argtypes = [
        ctypes.POINTER(_XKeyEvent),
        ctypes.c_char_p,
        ctypes.c_int,
        ctypes.POINTER(ctypes.c_ulong),
        ctypes.c_void_p,
    ]
    lib.XkbKeycodeToKeysym.argtypes = [dpy, ctypes.c_uint, ctypes.c_int, ctypes.c_int]
    lib.XkbKeycodeToKeysym.restype = ctypes.c_ulong
    lib.XSync.argtypes = [dpy, ctypes.c_int]
    lib.XkbSetDetectableAutoRepeat.argtypes = [
        dpy, ctypes.c_int, ctypes.POINTER(ctypes.c_int),
    ]
    _xlib = lib
    return lib


def is_available(environ: "dict[str, str] | None" = None) -> bool:
    """True when this is an X11 session and libX11 loads."""

    env = os.environ if environ is None else environ
    if not env.get("DISPLAY"):
        return False
    if env.get("WAYLAND_DISPLAY") or env.get("XDG_SESSION_TYPE") == "wayland":
        return False
    return _load_xlib() is not None


class X11KeyboardGrab:
    """Hold an active keyboard grab and report keys until stopped.

    `on_key(pressed, keycode, keysym, state)` and `on_lost(reason)`
    are called through `post`, which must hand the call to the GLib
    main thread (GLib.idle_add in production). `on_lost` fires when
    the grab ends by itself (stall, error); never after stop().
    `is_mapped(keysym)` tells which keysyms the caller can forward.
    """

    # How often the worker wakes to check for stop/stall, in seconds.
    _POLL = 0.05
    # How often to retry while someone else holds the keyboard
    # (an open menu, the screen locker).
    _RETRY = 0.1

    def __init__(
        self,
        on_key: Callable[[bool, int, int, int], Any],
        on_lost: Callable[[str], Any],
        post: Callable[..., Any],
        *,
        stall_timeout: float = 4.0,
        log: Callable[[str], Any] = lambda _msg: None,
        xlib: Any = None,
        is_mapped: Callable[[int], bool] = bool,
    ) -> None:
        self._on_key = on_key
        self._on_lost = on_lost
        self._post = post
        self._stall_timeout = stall_timeout
        self._log = log
        self._xlib = xlib
        self._is_mapped = is_mapped
        self._stop = threading.Event()
        self._thread: "threading.Thread | None" = None
        self._last_heartbeat = time.monotonic()
        self.grabbed = False

    def start(self) -> bool:
        """Open the X connection and start grabbing. False if X is unreachable."""

        lib = self._xlib if self._xlib is not None else _load_xlib()
        if lib is None:
            self._log("x11 grab: libX11 not available")
            return False
        display = lib.XOpenDisplay(None)
        if not display:
            self._log("x11 grab: cannot open X display")
            return False
        self._xlib = lib
        self._last_heartbeat = time.monotonic()
        self._thread = threading.Thread(
            target=self._run,
            args=(display,),
            name="orca-remote-x11-grab",
            daemon=True,
        )
        self._thread.start()
        return True

    def heartbeat(self) -> None:
        """Main thread is alive. Call well inside `stall_timeout`."""

        self._last_heartbeat = time.monotonic()

    def stop(self, timeout: float = 1.0) -> None:
        """Release the grab and wait for the worker to close its connection."""

        self._stop.set()
        thread = self._thread
        if thread is not None and thread is not threading.current_thread():
            thread.join(timeout)
        self._thread = None

    def _run(self, display: int) -> None:
        lib = self._xlib
        reason = ""
        try:
            reason = self._loop(lib, display)
        except Exception as error:  # pylint: disable=broad-except
            reason = f"error: {error}"
        finally:
            if self.grabbed:
                try:
                    lib.XUngrabKeyboard(display, _CURRENT_TIME)
                    lib.XSync(display, 0)
                except Exception:  # pylint: disable=broad-except
                    pass
                self.grabbed = False
            try:
                lib.XCloseDisplay(display)
            except Exception:  # pylint: disable=broad-except
                pass
        if reason and not self._stop.is_set():
            self._log(f"x11 grab released by itself: {reason}")
            self._post(self._on_lost, reason)

    def _forward_keysym(self, lib: Any, display: int, event: _XKeyEvent, looked_up: int) -> int:
        """The keysym naming the physical key, ignoring Shift.

        Shift is forwarded as its own key, so Shift+1 must go out as
        "1": the looked-up "exclam" has no Windows key code. The second
        level covers layouts with shifted digits (French), and the first
        group covers non-Latin layouts.
        """

        if 0xff80 <= looked_up <= 0xffbd:
            return looked_up  # keypad: NumLock decides the key
        group = (event.state >> 13) & 3
        for key_group, level in ((group, 0), (group, 1), (0, 0)):
            keysym = int(lib.XkbKeycodeToKeysym(display, event.keycode, key_group, level))
            if self._is_mapped(keysym):
                return keysym
        return looked_up

    def _loop(self, lib: Any, display: int) -> str:
        """Grab and pump key events. Returns why it ended ("" for stop())."""

        root = lib.XDefaultRootWindow(display)
        fd = lib.XConnectionNumber(display)
        # Held keys repeat as press, press, ..., release (what Windows
        # sends too) instead of release+press pairs.
        lib.XkbSetDetectableAutoRepeat(display, 1, None)
        event = _XEvent()
        keysym = ctypes.c_ulong()
        text = ctypes.create_string_buffer(32)
        next_try = 0.0
        last_status = -1

        while not self._stop.is_set():
            now = time.monotonic()
            if now - self._last_heartbeat > self._stall_timeout:
                return "stalled"

            if not self.grabbed and now >= next_try:
                status = lib.XGrabKeyboard(
                    display, root, 0, _GRAB_MODE_ASYNC, _GRAB_MODE_ASYNC, _CURRENT_TIME,
                )
                if status == _GRAB_SUCCESS:
                    self.grabbed = True
                    self._log("x11 grab: keyboard grabbed")
                else:
                    if status != last_status:
                        name = _GRAB_STATUS_NAMES.get(status, str(status))
                        self._log(f"x11 grab: {name}; retrying")
                    next_try = now + self._RETRY
                last_status = status

            while lib.XPending(display) > 0:
                lib.XNextEvent(display, ctypes.byref(event))
                if event.type not in (_KEY_PRESS, _KEY_RELEASE):
                    continue
                keysym.value = 0
                lib.XLookupString(
                    ctypes.byref(event.xkey), text, len(text), ctypes.byref(keysym), None,
                )
                self._post(
                    self._on_key,
                    event.type == _KEY_PRESS,
                    int(event.xkey.keycode),
                    self._forward_keysym(lib, display, event.xkey, int(keysym.value)),
                    int(event.xkey.state),
                )

            select.select([fd], [], [], self._POLL)
        return ""

"""Tests for the whole-keyboard X11 grab (x11_grab.py) and its use in remote.py.

The grab thread runs against a fake libX11, so these never touch a
real X server or the keyboard.
"""

from __future__ import annotations

import importlib.util
import os
import sys
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from keymap import keysym_to_vk, vk_to_keysym
from tests.test_bypass_chords import _load_remote_module

_ROOT = Path(__file__).resolve().parent.parent


def _load_x11_grab():
    spec = importlib.util.spec_from_file_location("x11_grab_under_test", _ROOT / "x11_grab.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


x11_grab = _load_x11_grab()


class FakeXlib:
    """Just enough libX11 for X11KeyboardGrab, with a scripted event queue."""

    def __init__(self, grab_results=(0,), keysyms=None):
        self._grab_results = list(grab_results)
        self._keysyms = keysyms or {}
        self.events: list[tuple[int, int, int]] = []  # (type, keycode, state)
        self.levels = {}  # (keycode, group, level) -> keysym
        self.grab_calls = 0
        self.ungrabbed = False
        self.closed = False
        self.fail_next_event = False
        self._lock = threading.Lock()
        self._read_fd, self._write_fd = os.pipe()

    def close_pipe(self):
        os.close(self._read_fd)
        os.close(self._write_fd)

    def push(self, event_type, keycode, state=0):
        with self._lock:
            self.events.append((event_type, keycode, state))

    def XOpenDisplay(self, _name):
        return 1

    def XCloseDisplay(self, _dpy):
        self.closed = True

    def XDefaultRootWindow(self, _dpy):
        return 0x100

    def XConnectionNumber(self, _dpy):
        return self._read_fd

    def XkbSetDetectableAutoRepeat(self, _dpy, _on, _supported):
        return 1

    def XGrabKeyboard(self, _dpy, _window, _owner, _pmode, _kmode, _time):
        self.grab_calls += 1
        if len(self._grab_results) > 1:
            return self._grab_results.pop(0)
        return self._grab_results[0]

    def XUngrabKeyboard(self, _dpy, _time):
        self.ungrabbed = True

    def XSync(self, _dpy, _discard):
        pass

    def XPending(self, _dpy):
        with self._lock:
            return len(self.events)

    def XNextEvent(self, _dpy, event_ref):
        if self.fail_next_event:
            raise RuntimeError("boom")
        with self._lock:
            event_type, keycode, state = self.events.pop(0)
        event = event_ref._obj
        event.type = event_type
        event.xkey.keycode = keycode
        event.xkey.state = state

    def XkbKeycodeToKeysym(self, _dpy, keycode, group, level):
        return self.levels.get((keycode, group, level), 0)

    def XLookupString(self, key_ref, _buf, _len, keysym_ref, _status):
        keysym_ref._obj.value = self._keysyms.get(key_ref._obj.keycode, 0)
        return 0


def _wait_for(predicate, timeout=2.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.01)
    return False


def _make_grab(xlib, **kwargs):
    keys: list[tuple] = []
    lost: list[str] = []
    grab = x11_grab.X11KeyboardGrab(
        lambda *args: keys.append(args),
        lost.append,
        lambda func, *args: func(*args),
        xlib=xlib,
        **kwargs,
    )
    return grab, keys, lost


class TestGrabThread:
    def test_delivers_keys_then_releases_on_stop(self):
        xlib = FakeXlib(keysyms={23: 0xff09})
        grab, keys, lost = _make_grab(xlib)
        assert grab.start()
        assert _wait_for(lambda: grab.grabbed)
        xlib.push(2, 23, 0x08)  # Alt+Tab press
        xlib.push(3, 23, 0x08)
        assert _wait_for(lambda: len(keys) == 2)
        assert keys == [(True, 23, 0xff09, 0x08), (False, 23, 0xff09, 0x08)]
        grab.stop()
        assert xlib.ungrabbed and xlib.closed
        assert not grab.grabbed
        assert lost == []
        xlib.close_pipe()

    @pytest.mark.parametrize("looked_up, state, levels, expected", [
        (0x21, 0x01, {(0, 0): 0x31, (0, 1): 0x21}, 0x31),        # US Shift+1
        (0x26, 0x00, {(0, 0): 0x26, (0, 1): 0x31}, 0x31),        # French 1 key
        (0x6c1, 0x2000, {(0, 0): 0x66, (1, 0): 0x6c1}, 0x66),    # Russian group
        (0xffe7, 0x01, {(0, 0): 0xffe9, (0, 1): 0xffe7}, 0xffe9),  # Alt under Shift
        (0xffb7, 0x10, {(0, 0): 0xff95, (0, 1): 0xffb7}, 0xffb7),  # NumLock numpad 7
        (0x1234, 0x00, {(0, 0): 0x1234}, 0x1234),                # unmapped anyway
    ])
    def test_reports_the_physical_key(self, looked_up, state, levels, expected):
        xlib = FakeXlib(keysyms={10: looked_up})
        xlib.levels = {(10, *key): keysym for key, keysym in levels.items()}
        grab, keys, _lost = _make_grab(xlib, is_mapped=lambda k: keysym_to_vk(k)[0] != 0)
        grab.start()
        xlib.push(2, 10, state)
        assert _wait_for(lambda: keys)
        assert keys[0] == (True, 10, expected, state)
        grab.stop()
        xlib.close_pipe()

    def test_retries_while_keyboard_is_busy(self):
        xlib = FakeXlib(grab_results=(1, 1, 0))  # AlreadyGrabbed twice
        grab, _keys, lost = _make_grab(xlib)
        grab.start()
        assert _wait_for(lambda: grab.grabbed)
        assert xlib.grab_calls == 3
        grab.stop()
        assert lost == []
        xlib.close_pipe()

    def test_releases_when_main_loop_stalls(self):
        xlib = FakeXlib()
        grab, _keys, lost = _make_grab(xlib, stall_timeout=0.2)
        grab.start()
        assert _wait_for(lambda: lost == ["stalled"])
        assert xlib.ungrabbed and xlib.closed
        assert not grab.grabbed
        grab.stop()
        xlib.close_pipe()

    def test_heartbeat_keeps_grab(self):
        xlib = FakeXlib()
        grab, _keys, lost = _make_grab(xlib, stall_timeout=0.2)
        grab.start()
        for _ in range(8):
            grab.heartbeat()
            time.sleep(0.05)
        assert lost == [] and grab.grabbed
        grab.stop()
        xlib.close_pipe()

    def test_releases_on_error(self):
        xlib = FakeXlib()
        grab, _keys, lost = _make_grab(xlib)
        grab.start()
        assert _wait_for(lambda: grab.grabbed)
        xlib.fail_next_event = True
        xlib.push(2, 23)
        assert _wait_for(lambda: len(lost) == 1)
        assert lost[0].startswith("error:")
        assert xlib.ungrabbed
        grab.stop()
        xlib.close_pipe()

    def test_no_display_means_no_grab(self):
        xlib = FakeXlib()
        xlib.XOpenDisplay = lambda _name: None
        grab, _keys, _lost = _make_grab(xlib)
        assert not grab.start()
        xlib.close_pipe()


class TestAvailability:
    def test_wayland_is_not_available(self):
        assert not x11_grab.is_available({"DISPLAY": ":0", "WAYLAND_DISPLAY": "wayland-0"})
        assert not x11_grab.is_available({"DISPLAY": ":0", "XDG_SESSION_TYPE": "wayland"})

    def test_no_display_is_not_available(self):
        assert not x11_grab.is_available({"XDG_SESSION_TYPE": "x11"})


# ---- remote.py integration ------------------------------------------

_INSERT = 0xff63
_ALT_L = 0xffe9
_TAB = 0xff09
_ALT = 0x08
_CTRL = 0x04


def _master(mod):
    """A focused-on-remote master with sends and commands recorded."""

    ext = mod.RemoteExtension.__new__(mod.RemoteExtension)
    ext._master_orca_mods_down = set()
    ext._forwarded_keys_down = set()
    ext._last_outbound_speech_at = 0.0
    ext._focus_on_remote = True
    ext._transport = object()
    ext._settings = {}
    ext._master_grab_ids = None
    ext._master_grab = None
    ext._current_role = lambda: mod.ROLE_CLIENT
    ext.sent = []
    ext._schedule_send = lambda message, what: ext.sent.append(message)
    ext.calls = []
    for name in ("switch_side", "open_settings", "show_about", "speak_status",
                 "mute_inbound_toggle", "push_clipboard", "connect",
                 "disconnect_session"):
        setattr(ext, name, (lambda n: lambda: ext.calls.append(n))(name))
    ext.said = []
    ext._say = ext.said.append
    ext._log = lambda _msg: None
    return ext


@pytest.fixture()
def mod():
    return _load_remote_module()


class TestRemoteUsesGrab:
    def test_orca_hook_consumes_while_grabbed(self, mod):
        ext = _master(mod)
        ext._x11_grab = SimpleNamespace(grabbed=True)
        assert ext._on_keyboard_event(True, 23, _TAB, _ALT, "") is True
        assert ext.sent == []

    def test_grabbed_keys_are_forwarded(self, mod):
        ext = _master(mod)
        ext._on_x11_grab_key(True, 64, _ALT_L, 0)
        ext._on_x11_grab_key(True, 23, _TAB, _ALT)
        assert [m["pressed"] for m in ext.sent] == [True, True]
        assert ext.calls == []

    def test_super_is_forwarded(self, mod):
        ext = _master(mod)
        ext._on_x11_grab_key(True, 133, 0xffeb, 0)
        assert ext.sent and ext.sent[0]["vk_code"] == 0x5B

    def test_orca_alt_tab_switches_side(self, mod):
        ext = _master(mod)
        ext._on_x11_grab_key(True, 118, _INSERT, 0)
        ext._on_x11_grab_key(True, 64, _ALT_L, 0)
        ext._on_x11_grab_key(True, 23, _TAB, _ALT)
        assert ext.calls == ["switch_side"]

    def test_held_command_chord_runs_once(self, mod):
        ext = _master(mod)
        ext._on_x11_grab_key(True, 118, _INSERT, 0)
        for _ in range(3):  # autorepeat
            ext._on_x11_grab_key(True, 58, 0x6d, _CTRL | 0x01)
        assert ext.calls == ["mute_inbound_toggle"]
        ext._on_x11_grab_key(False, 58, 0x6d, _CTRL | 0x01)
        ext._on_x11_grab_key(True, 58, 0x6d, _CTRL | 0x01)
        assert ext.calls == ["mute_inbound_toggle"] * 2

    def test_numpad_5_maps_both_ways(self):
        assert keysym_to_vk(0xff9d) == (0x0C, False)
        assert vk_to_keysym(0x0C) == 0xff9d

    def test_dialog_command_leaves_remote_first(self, mod):
        ext = _master(mod)
        ext._on_x11_grab_key(True, 118, _INSERT, 0)
        ext._on_x11_grab_key(True, 27, 0x72, _CTRL)  # Orca+Ctrl+R
        assert ext.calls == ["switch_side", "open_settings"]

    def test_release_runs_no_command(self, mod):
        ext = _master(mod)
        ext._master_orca_mods_down = {_INSERT}
        ext._on_x11_grab_key(False, 23, _TAB, _ALT)
        assert ext.calls == []

    def test_handling_error_hands_keyboard_back(self, mod):
        ext = _master(mod)
        left = []
        ext._leave_remote_focus = lambda: left.append(True)

        def broken(*_args):
            raise RuntimeError("bug")

        ext._handle_master_key = broken
        ext._on_x11_grab_key(True, 38, 0x61, 0)
        assert left == [True]
        assert ext.said == ["Orca Remote: keyboard released. Focused on local machine."]

    def test_enable_and_disable(self, mod, monkeypatch):
        ext = _master(mod)
        made = []

        class FakeGrab:
            grabbed = False

            def __init__(self, on_key, on_lost, post, log=None, is_mapped=None):
                self.on_key, self.on_lost = on_key, on_lost
                self.stopped = False
                made.append(self)

            def start(self):
                return True

            def stop(self):
                self.stopped = True

            def heartbeat(self):
                pass

        glib = sys.modules["gi.repository.GLib"]
        monkeypatch.setattr(glib, "idle_add", lambda *a: None, raising=False)
        monkeypatch.setattr(glib, "timeout_add", lambda *a: 7, raising=False)
        removed = []
        monkeypatch.setattr(glib, "source_remove", removed.append, raising=False)
        monkeypatch.setattr(mod.x11_grab, "X11KeyboardGrab", FakeGrab)
        monkeypatch.setattr(mod.x11_grab, "is_available", lambda: True)

        ext._enable_master_grab()
        assert len(made) == 1 and ext._x11_grab is made[0]
        grab = made[0]
        ext._disable_master_grab()
        assert grab.stopped and ext._x11_grab is None and removed == [7]
        # A key still queued from the dropped grab does nothing.
        grab.on_key(True, 23, _TAB, 0)
        assert ext.sent == []

    def test_setting_off_skips_x11_grab(self, mod, monkeypatch):
        ext = _master(mod)
        ext._settings = {mod.SETTING_X11_KEYBOARD_GRAB: False}
        monkeypatch.setattr(mod.x11_grab, "is_available", lambda: True)
        assert ext._enable_master_grab_via_x11() is False

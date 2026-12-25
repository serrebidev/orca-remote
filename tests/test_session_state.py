"""Session-state regressions: stuck keys, stale grabs, dropped speech."""

from __future__ import annotations

from unittest import mock

from tests.test_bypass_chords import _load_remote_module

INSERT, ALT_L, TAB, LETTER_H = 0xff63, 0xffe9, 0xff09, 0x68


def _master(mod):
    instance = mod.RemoteExtension.__new__(mod.RemoteExtension)
    instance._settings = {"role": "client"}
    instance._focus_on_remote = True
    instance._transport = object()
    instance._channel_peers = {9: "slave"}
    instance._injector = mock.Mock(exhausted=True)
    instance._loop = None
    instance._master_orca_mods_down = set()
    instance._forwarded_keys_down = set()
    instance._master_grab_ids = None
    instance._master_grab = None
    instance._inbound_speech_muted = False
    instance._pressed_keysyms = set()
    instance._speak_ignored_reasons = set()
    instance._schedule_send = mock.Mock()
    instance._say = mock.Mock()
    instance._log = mock.Mock()
    return instance


def _sent(instance):
    return [
        (c.args[0]["vk_code"], c.args[0]["pressed"])
        for c in instance._schedule_send.call_args_list
    ]


def test_leaving_remote_releases_the_held_insert_and_alt():
    mod = _load_remote_module()
    m = _master(mod)
    m._on_keyboard_event(True, 0, INSERT, 0, "")
    m._on_keyboard_event(True, 0, ALT_L, mod._AT_SPI_MOD_ALT, "")
    # Tab is the bypassed trigger: not forwarded, switch_side runs locally.
    assert m._on_keyboard_event(True, 0, TAB, mod._AT_SPI_MOD_ALT, "") is False
    m._schedule_send.reset_mock()

    m.switch_side()

    assert m._focus_on_remote is False
    assert sorted(_sent(m)) == [(0x12, False), (0x2D, False)]


def test_release_of_key_pressed_while_local_is_not_forwarded():
    mod = _load_remote_module()
    m = _master(mod)
    assert m._on_keyboard_event(False, 0, ALT_L, 0, "") is True
    m._schedule_send.assert_not_called()


def test_insert_autorepeat_does_not_leave_bypass_stuck():
    mod = _load_remote_module()
    m = _master(mod)
    for _ in range(5):
        m._on_keyboard_event(True, 0, INSERT, 0, "")
    m._on_keyboard_event(False, 0, INSERT, 0, "")
    # Plain Ctrl+M on the remote must forward, not bypass.
    assert not m._is_local_bypass_chord(0x6d, mod._AT_SPI_MOD_CTRL)


def test_caps_lock_orca_modifier_keeps_switch_side_local():
    mod = _load_remote_module()
    m = _master(mod)
    m._on_keyboard_event(True, 0, 0xffe5, 0, "")
    assert m._is_local_bypass_chord(TAB, mod._AT_SPI_MOD_ALT)


def test_stop_transport_drops_remote_focus_and_grab():
    mod = _load_remote_module()
    m = _master(mod)
    m._master_grab_ids = []
    m._on_keyboard_event(True, 0, LETTER_H, 0, "")
    m._schedule_send.reset_mock()
    m._release_held_keys = mock.Mock()

    m._stop_transport()

    assert m._focus_on_remote is False
    assert m._master_grab_ids is None
    assert _sent(m) == [(0x48, False)]


def test_repeated_host_speech_is_sent_after_the_dedupe_window():
    mod = _load_remote_module()
    m = _master(mod)
    m._settings = {"role": "host"}
    m._loop = object()
    m._mirror_speech = True
    m._last_outbound_speech = ""
    m._last_outbound_speech_at = 0.0
    with mock.patch.object(mod.time, "monotonic", side_effect=[100.0, 100.1, 101.0]):
        m._on_speech_emitted("blank", "", "")
        m._on_speech_emitted("blank", "", "")  # same event reported twice
        m._on_speech_emitted("blank", "", "")  # next blank line
    assert m._schedule_send.call_count == 2


def test_failed_modifier_release_is_still_forgotten():
    mod = _load_remote_module()
    m = _master(mod)
    m._chord_matches_own_command = mock.Mock(return_value=False)
    m.controller = mock.Mock()
    m.controller.synthesize_key_event = mock.Mock(return_value=True)
    m._synthesize_key_idle_cb(0xffe3, True)
    m.controller.synthesize_key_event.return_value = False
    m._synthesize_key_idle_cb(0xffe3, False)
    assert 0xffe3 not in m._pressed_keysyms


def test_connect_redials_when_transport_is_not_connected():
    mod = _load_remote_module()
    m = _master(mod)
    m._set_auto_connect = mock.Mock()
    m._restart_transport = mock.Mock()
    m._transport = mock.Mock(connected=False)
    m.connect()
    m._restart_transport.assert_called_once()

    m._restart_transport.reset_mock()
    m._transport = mock.Mock(connected=True)
    m.connect()
    m._restart_transport.assert_not_called()


def test_inbound_caps_lock_taps_so_autorepeat_cannot_retoggle_it():
    mod = _load_remote_module()
    m = _master(mod)
    m._chord_matches_own_command = mock.Mock(return_value=False)
    m.controller = mock.Mock()
    m.controller.synthesize_key_event = mock.Mock(return_value=True)
    m._synthesize_key_idle_cb(0xffe5, True)
    assert m.controller.synthesize_key_event.call_args_list == [
        mock.call(0xffe5, pressed=True), mock.call(0xffe5, pressed=False),
    ]


def test_peer_leaving_releases_keys_it_held(monkeypatch):
    import asyncio
    mod = _load_remote_module()
    monkeypatch.setattr(mod.GLib, "idle_add", lambda callback, *args: callback(*args), raising=False)
    m = _master(mod)
    m._say_async = mock.Mock()
    m._peer_not_connected_announced = False
    m._release_held_keys = mock.Mock()
    asyncio.run(m._on_message({"type": mod.protocol.MSG_CLIENT_LEFT}))
    m._release_held_keys.assert_called_once()


def test_lost_link_releases_keys_after_pending_key_callbacks(monkeypatch):
    mod = _load_remote_module()
    m = _master(mod)
    m.controller = mock.Mock()
    m.controller.synthesize_key_event.return_value = True
    m._chord_matches_own_command = lambda _key: False
    pending = [(m._synthesize_key_idle_cb, (0xffe3, True))]
    monkeypatch.setattr(mod.GLib, "idle_add", lambda cb, *args: pending.append((cb, args)), raising=False)

    m._on_transport_disconnected()
    while pending:
        callback, args = pending.pop(0)
        callback(*args)

    assert m._focus_on_remote is False
    assert m._pressed_keysyms == set()
    assert m.controller.synthesize_key_event.call_args_list == [
        mock.call(0xffe3, pressed=True), mock.call(0xffe3, pressed=False),
    ]


def test_legacy_host_releases_keys_left_down_by_a_dropped_link(monkeypatch):
    import sys
    from pathlib import Path
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "orca-scripts"))
    import local_machine

    machine = local_machine.LocalMachine()
    injected = []
    monkeypatch.setattr(machine, "_resolve_key", lambda name, vk, ext: name)
    monkeypatch.setattr(machine, "_inject", lambda key, pressed: injected.append((key, pressed)))
    machine.send_key(key_name="ctrl", pressed=True)
    machine.send_key(key_name="h", pressed=True)
    machine.send_key(key_name="h", pressed=False)
    injected.clear()

    machine.release_all_keys()

    assert injected == [("ctrl", False)]


def test_single_characters_reach_the_host_speech_mirror():
    import sys
    import types
    mod = _load_remote_module()
    m = _master(mod)
    m._char_speech_patch = None
    spoken = []
    m._on_speech_emitted = lambda text, *_: spoken.append(text)

    class SpeechServer:
        def speak_character(self, character, acss=None):
            pass

        def speak_key_event(self, event, acss=None):
            pass

    sys.modules["orca"].speechdispatcherfactory = types.SimpleNamespace(SpeechServer=SpeechServer)
    m._hook_character_speech()
    event = mock.Mock()
    event.get_key_name.return_value = "a"
    event.get_locking_state_string.return_value = ""
    SpeechServer().speak_character("x")
    SpeechServer().speak_key_event(event)
    event.get_key_name.return_value = "left control"
    SpeechServer().speak_key_event(event)  # already mirrored via speak()
    m._unhook_character_speech()
    SpeechServer().speak_character("y")

    assert spoken == ["x", "a"]


def test_switch_side_refuses_to_grab_the_keyboard_without_a_link():
    mod = _load_remote_module()
    for transport in (None, mock.Mock(connected=False)):
        m = _master(mod)
        m._focus_on_remote = False
        m._transport = transport
        m._enable_master_grab = mock.Mock()
        m.switch_side()
        assert m._focus_on_remote is False
        m._enable_master_grab.assert_not_called()
        m._say.assert_called_once_with("Orca Remote: not connected.")


def test_shifted_symbol_is_forwarded_as_its_physical_key(monkeypatch):
    mod = _load_remote_module()
    m = _master(mod)
    monkeypatch.setattr(
        mod, "_mapped_keysym_on_key", lambda code, sym: 0x31 if (code, sym) == (10, 0x21) else 0,
    )
    assert m._on_keyboard_event(True, 10, 0x21, 0x01, "!") is True
    # Shift let go first: the release arrives as plain "1".
    assert m._on_keyboard_event(False, 10, 0x31, 0, "1") is True
    assert _sent(m) == [(0x31, True), (0x31, False)]


def test_braille_line_is_cut_to_the_peer_display_around_the_cursor():
    mod = _load_remote_module()
    m = _master(mod)
    m._settings = {"role": "host"}
    m._loop = object()
    m._mirror_braille = True
    m._sent_braille_info = True
    m._last_outbound_braille = ("", -2)
    m._set_braille_width(3, 40)
    line = "a" * 40 + "b" * 40 + "c" * 5
    for cursor, letter, count in ((-1, "a", 40), (45, "b", 40), (84, "c", 5), (200, "c", 5)):
        m._on_braille_emitted(line, cursor)
        cells = m._schedule_send.call_args.args[0]["cells"]
        assert cells == mod.braille_table.text_to_cells(letter * count)


def test_damaged_settings_fall_back_and_a_failed_save_keeps_the_old_file(tmp_path, monkeypatch):
    mod = _load_remote_module()
    m = _master(mod)
    path = tmp_path / "settings.json"
    monkeypatch.setattr(mod, "_settings_path", lambda: str(path))
    for damaged in (b"\xff\xfe", b'{"port": 1e999}', b'{"port": 70000}'):
        path.write_bytes(damaged)
        m._settings = dict(mod.DEFAULT_SETTINGS)
        m._load_settings()
        assert m._settings == mod.DEFAULT_SETTINGS

    m._save_settings()
    good = path.read_bytes()
    if mod.os.name == "posix":
        assert path.stat().st_mode & 0o777 == 0o600
    m._settings = {"key": object()}
    try:
        m._save_settings()
    except TypeError:
        pass
    assert path.read_bytes() == good
    assert [p.name for p in tmp_path.iterdir()] == ["settings.json"]


def test_switch_side_needs_a_machine_to_control_and_returns_when_it_leaves(monkeypatch):
    import asyncio
    mod = _load_remote_module()
    monkeypatch.setattr(mod.GLib, "idle_add", lambda callback, *args: callback(*args), raising=False)
    m = _master(mod)
    m._focus_on_remote = False
    m._transport = mock.Mock(connected=True)
    m._enable_master_grab = mock.Mock()
    m._release_held_keys = mock.Mock()
    m._announced_join = True

    m._channel_peers = {4: "master"}
    m.switch_side()
    assert not m._focus_on_remote
    m._say.assert_called_once_with("Orca Remote: no controlled machine is connected.")

    m._channel_peers = {4: "master", 5: "slave"}
    m.switch_side()
    assert m._focus_on_remote
    asyncio.run(m._on_message({"type": "client_left", "client": {"id": 4}}))
    assert m._focus_on_remote
    asyncio.run(m._on_message({"type": "client_left", "client": {"id": 5}}))
    assert not m._focus_on_remote


def test_only_controllers_limit_the_braille_width(monkeypatch):
    import asyncio
    mod = _load_remote_module()
    m = _master(mod)
    monkeypatch.setattr(mod.GLib, "idle_add", lambda callback, *args: callback(*args), raising=False)
    m._peer_braille_cells = 0
    m._channel_peers = {1: "slave", 2: "master", 3: "master"}
    m._release_held_keys = mock.Mock()
    m._say_async = mock.Mock()

    def info(origin, cells):
        asyncio.run(m._on_message(
            {"type": "set_braille_info", "name": "x", "numCells": cells, "origin": origin}))
        return m._peer_braille_cells

    assert info(1, 9) == 0  # another controlled machine
    assert info(2, 80) == 80
    assert info(3, 40) == 40
    assert info(3, 0) == 80  # display unplugged
    asyncio.run(m._on_message({"type": "client_left", "client": {"id": 2}}))
    assert m._peer_braille_cells == 0


def test_caps_lock_is_held_while_it_is_the_orca_modifier():
    mod = _load_remote_module()
    m = _master(mod)
    keys = []
    m._synth = lambda keysym, pressed: keys.append((keysym, pressed)) or True
    m._caps_lock_is_orca_modifier = lambda: True
    for keysym, pressed in ((0xffe5, True), (0x68, True), (0x68, False), (0xffe5, False)):
        m._synthesize_key_idle_cb(keysym, pressed)
    assert keys == [(0xffe5, True), (0x68, True), (0x68, False), (0xffe5, False)]


def test_bad_port_from_the_dialog_keeps_the_old_one_and_says_so():
    mod = _load_remote_module()
    m = _master(mod)
    m._settings = dict(mod.DEFAULT_SETTINGS)
    m._save_settings = mock.Mock()
    m._on_settings_result({"port": 70000})
    assert m._settings["port"] == 6837
    assert "1 to 65535" in m._say.call_args.args[0]


def test_unusable_key_injection_is_spoken_once():
    mod = _load_remote_module()
    m = _master(mod)
    m.controller = mock.Mock(spec=[])
    assert not m._synth(0x61, True) and not m._synth(0x61, False)
    m._say.assert_called_once()
    assert "xdotool" in m._say.call_args.args[0]

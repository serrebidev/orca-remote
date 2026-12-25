"""The threaded relay transport in orca-scripts releases what it holds."""

from __future__ import annotations

import sys
import threading
import json
import ssl
import time
from unittest import mock
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "orca-scripts"))
sys.path.insert(0, str(ROOT / "tests"))

import transport  # noqa: E402


class FakeSocket:
    def __init__(self):
        self.closed = False
        self.sent: list[bytes] = []

    def sendall(self, data: bytes) -> None:
        self.sent.append(data)

    def close(self) -> None:
        self.closed = True


def test_disconnect_after_connection_drop_closes_socket_and_sender():
    tcp = transport.TCPTransport(serializer=None, address=("example.invalid", 6837))
    sock = FakeSocket()
    tcp.server_sock = sock
    sender = threading.Thread(target=tcp.send_queue, daemon=True)
    tcp.queue_thread = sender
    sender.start()
    # run() clears the flag before it disconnects.
    tcp.connected = False

    tcp._disconnect()

    sender.join(timeout=2)
    assert not sender.is_alive()
    assert sock.closed is True
    assert tcp.server_sock is None
    assert tcp.queue_thread is None


def test_eof_discards_an_unterminated_frame():
    tcp = transport.TCPTransport(serializer=None, address=("example.invalid", 6837))
    sock = mock.Mock()
    sock.recv.return_value = b""
    tcp.server_sock = sock
    tcp.buffer = b'{"type":"speak"'

    tcp.handle_server_data()

    assert tcp.server_sock is None
    assert tcp.buffer == b""


def test_disconnect_unblocks_sender_before_joining():
    tcp = transport.TCPTransport(serializer=None, address=("example.invalid", 6837))
    sock = mock.Mock()
    tcp.server_sock = sock
    sender = mock.Mock()
    tcp.queue_thread = sender
    sender.join.side_effect = lambda: sock.shutdown.assert_called_once()

    tcp._disconnect()

    sock.close.assert_called_once()


def test_non_string_message_type_does_not_kill_legacy_reader():
    tcp = transport.TCPTransport(serializer=mock.Mock(), address=("example.invalid", 6837))
    tcp.serializer.deserialize.side_effect = json.loads
    received = mock.Mock()
    tcp.callback_manager.register_callback("msg_ping", received)

    tcp.parse(b'{"type":[]}')
    tcp.parse(b'{"type":"ping"}')

    received.assert_called_once_with()


def test_tls_session_ticket_want_read_is_not_a_disconnect():
    tcp = transport.TCPTransport(serializer=None, address=("example.invalid", 6837))
    sock = mock.Mock()
    sock.gettimeout.return_value = 7
    sock.recv.side_effect = ssl.SSLWantReadError()
    tcp.server_sock = sock

    tcp.handle_server_data()

    assert tcp.server_sock is sock
    sock.setblocking.assert_called_once_with(False)
    sock.settimeout.assert_called_once_with(7)


def test_tls_io_is_serialized_between_reader_and_sender():
    tcp = transport.TCPTransport(serializer=None, address=("example.invalid", 6837))
    sock = mock.Mock()
    sock.recv.side_effect = lambda _size: b"partial" if tcp._io_lock.locked() else None
    sock.sendall.side_effect = lambda _data: locked.append(tcp._io_lock.locked())
    tcp.server_sock = sock
    locked = []
    tcp.queue.put(b"probe")
    tcp.queue.put(None)

    tcp.send_queue()
    tcp.handle_server_data()

    assert locked == [True]
    assert tcp.buffer == b"partial"


def test_reader_drains_decrypted_pending_bytes_before_select(monkeypatch):
    tcp = transport.TCPTransport(serializer=mock.Mock(), address=("example.invalid", 6837))
    tcp.serializer.deserialize.side_effect = json.loads
    sock = mock.Mock()
    sock.pending.return_value = 1
    sock.recv.side_effect = [b'{"type":"ping"}\n', b""]
    received = mock.Mock()
    tcp.callback_manager.register_callback("msg_ping", received)
    monkeypatch.setattr(tcp, "create_outbound_socket", lambda _address: sock)
    select = mock.Mock(side_effect=AssertionError("pending TLS plaintext should be read first"))
    monkeypatch.setattr(transport.select, "select", select)
    try:
        tcp.run()
    finally:
        tcp._disconnect()

    received.assert_called_once_with()
    select.assert_not_called()


def test_remembered_certificate_must_not_change(tmp_path, monkeypatch):
    """Real TLS to 127.0.0.2, which does not count as this machine's own relay."""

    import test_local_server as relay_tests

    monkeypatch.setattr(transport, "KNOWN_SERVERS_PATH", str(tmp_path / "known.json"))
    port = relay_tests._free_port()
    server = relay_tests._load().LocalRelayServer(port)
    server.start()
    try:
        relay_tests._wait_listening(port, time.monotonic() + 15)
        address = ("127.0.0.2", port)
        tcp = transport.TCPTransport(serializer=None, address=address)
        remembered, changed = mock.Mock(), mock.Mock()
        tcp.callback_manager.register_callback("transport_certificate_remembered", remembered)
        tcp.callback_manager.register_callback("transport_certificate_changed", changed)
        for _ in range(2):
            tcp.create_outbound_socket(address).close()
        remembered.assert_called_once_with(address)

        good = transport._load_known_servers()["127.0.0.2:%d" % port]
        for other in ("0" * 64, "ca"):
            tcp.trust_certificate(address, other)
            tcp.reconnector_thread.run()  # returns: it must not keep dialing
            changed.assert_called_once_with(address, good)
            changed.reset_mock()
        tcp.trust_certificate(address, good)
        tcp.create_outbound_socket(address).close()
    finally:
        server.stop()


def test_a_connection_finished_after_close_is_dropped(monkeypatch):
    tcp = transport.TCPTransport(serializer=None, address=("example.invalid", 6837))
    late, current = mock.Mock(), mock.Mock()

    def connect(_address):
        tcp.close()  # the user reconnected elsewhere meanwhile
        tcp.server_sock = current
        return late

    monkeypatch.setattr(tcp, "create_outbound_socket", connect)
    tcp.run()
    late.close.assert_called_once()
    assert tcp.server_sock is current
    current.close.assert_not_called()


def _controller(monkeypatch, **state):
    import remote_controller

    said = []
    link = mock.Mock(connection_type="master", connected=True, **state)
    controller = remote_controller.RemoteController(link, speech_callback=said.append)
    controller._play_cue = mock.Mock()
    controller.local_machine = mock.Mock()
    return controller, said


def test_legacy_clipboard_is_not_announced_as_sent_while_offline(monkeypatch):
    controller, said = _controller(monkeypatch)
    controller.transport.connected = False
    controller.push_clipboard()
    controller.transport.send.assert_not_called()
    assert said == ["Not connected; clipboard not sent"]


def test_legacy_returns_to_local_when_the_last_machine_leaves(monkeypatch):
    controller, _said = _controller(monkeypatch)
    controller._on_channel_joined(channel="t", clients=[
        {"id": 1}, {"id": 2, "connection_type": "slave"}, {"id": 3, "connection_type": "master"}])
    controller.toggle_control()
    controller._on_client_left(client={"id": 1})
    assert controller.controlling_remote
    controller._on_client_left(user_id=2)
    assert not controller.controlling_remote


def test_legacy_controlled_machine_ignores_output_of_other_machines(monkeypatch):
    controller, _said = _controller(monkeypatch)
    for role, calls in (("slave", 0), ("master", 1)):
        controller.transport.connection_type = role
        controller._on_remote_cancel()
        controller._on_remote_tone(hz=440, length=10)
        controller._on_remote_braille_display(cells=[1])
        machine = controller.local_machine
        for method in (machine.cancel_speech, machine.beep, machine.braille_display):
            assert method.call_count == calls


def test_legacy_remote_speech_waits_for_the_main_thread(monkeypatch):
    import types

    import local_machine

    pending = []
    repository = types.ModuleType("gi.repository")
    repository.GLib = types.SimpleNamespace(idle_add=pending.append)
    monkeypatch.setitem(sys.modules, "gi.repository", repository)
    machine = local_machine.LocalMachine()
    machine._local_speak = mock.Mock()
    worker = threading.Thread(target=machine.speak, kwargs={"sequence": ["hello"]})
    worker.start()
    worker.join()
    machine._local_speak.assert_not_called()
    assert pending.pop()() is False
    machine._local_speak.assert_called_once_with("hello")


def test_debug_log_is_private_and_does_not_grow_forever(tmp_path, monkeypatch):
    import orca_remote_debug as log

    path = tmp_path / "debug.log"
    monkeypatch.setattr(log, "LOG_PATH", str(path))
    monkeypatch.setattr(log, "MAX_BYTES", 100)
    for _ in range(50):
        log.dbg("x" * 20)
    assert path.stat().st_size < 200
    assert sorted(p.name for p in tmp_path.iterdir()) == ["debug.log", "debug.log.old"]
    if log.os.name == "posix":
        assert path.stat().st_mode & 0o777 == 0o600

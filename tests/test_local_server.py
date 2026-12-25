"""The bundled relay keeps serving while one peer stalls its handshake."""

from __future__ import annotations

import importlib.util
import json
import socket
import ssl
import sys
import time
from pathlib import Path

import pytest

_PATH = Path(__file__).resolve().parent.parent / "orca-scripts" / "local_server.py"
sys.path.insert(0, str(_PATH.parent))


def _load():
    spec = importlib.util.spec_from_file_location("orca_remote_local_server", _PATH)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def _wait_listening(port: int, deadline: float) -> None:
    while time.monotonic() < deadline:
        try:
            socket.create_connection(("127.0.0.1", port), timeout=0.2).close()
            return
        except OSError:
            time.sleep(0.05)
    pytest.skip("relay did not start (no certificate tooling?)")


def _tls_join(port: int) -> dict:
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    ctx.check_hostname = False
    ctx.verify_mode = ssl.CERT_NONE
    with socket.create_connection(("127.0.0.1", port), timeout=3) as raw:
        with ctx.wrap_socket(raw) as tls:
            tls.sendall(b'{"type":"protocol_version","version":2}\n'
                        b'{"type":"join","channel":"t","connection_type":"master"}\n')
            buf = b""
            while b"\n" not in buf:
                chunk = tls.recv(4096)
                if not chunk:
                    break
                buf += chunk
    return json.loads(buf.split(b"\n", 1)[0])


def test_silent_peer_does_not_block_other_clients():
    mod = _load()
    port = _free_port()
    server = mod.LocalRelayServer(port)
    server.start()
    try:
        _wait_listening(port, time.monotonic() + 15)
        # Opens TCP and never says anything, like a port scanner. Before
        # the fix the accept loop sat in this peer's handshake forever.
        silent = socket.create_connection(("127.0.0.1", port))
        try:
            time.sleep(0.2)
            started = time.monotonic()
            reply = _tls_join(port)
            assert reply["type"] == "channel_joined"
            assert time.monotonic() - started < mod.HANDSHAKE_TIMEOUT
        finally:
            silent.close()
    finally:
        server.stop()


def test_relay_names_the_sender_and_protects_its_key(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    mod = _load()
    port = _free_port()
    server = mod.LocalRelayServer(port)
    server.start()
    try:
        _wait_listening(port, time.monotonic() + 15)
        ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
        ctx.check_hostname = False
        ctx.verify_mode = ssl.CERT_NONE
        peers = []
        for kind in ("slave", "master"):
            tls = ctx.wrap_socket(socket.create_connection(("127.0.0.1", port), timeout=3))
            stream = tls.makefile("rwb")
            stream.write(json.dumps(
                {"type": "join", "channel": "t", "connection_type": kind},
            ).encode() + b"\n")
            stream.flush()
            peers.append((tls, stream, json.loads(stream.readline())))
        slave, master = peers[0][1], peers[1][1]
        master_id = json.loads(slave.readline())["client"]["id"]
        # Larger than one TLS record, so the relay has to reassemble it.
        text = "x" * 100_000
        master.write(json.dumps({"type": "set_clipboard_text", "text": text}).encode() + b"\n")
        master.flush()
        assert json.loads(slave.readline()) == {
            "type": "set_clipboard_text", "text": text, "origin": master_id,
        }
        key = tmp_path / ".local/share/orca/orca-remote-key.pem"
        if mod.os.name == "posix":
            assert key.stat().st_mode & 0o777 == 0o600
        for tls, _stream, _joined in peers:
            tls.close()
    finally:
        server.stop()


def test_stop_ends_sessions_frees_the_port_and_a_busy_port_is_reported():
    mod = _load()
    port = _free_port()
    server = mod.LocalRelayServer(port)
    server.start()
    _wait_listening(port, time.monotonic() + 15)
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    ctx.check_hostname = False
    ctx.verify_mode = ssl.CERT_NONE
    peer = ctx.wrap_socket(socket.create_connection(("127.0.0.1", port), timeout=3))
    peer.sendall(b'[]\nnull\n{\n{"type":"join","channel":"t"}\n')
    assert b"channel_joined" in peer.recv(4096)

    errors = []
    second = mod.LocalRelayServer(port, on_error=errors.append)
    second.start()
    second._thread.join(5)
    assert errors == ["Could not start local server on port %d" % port]
    assert second._running is False

    server.stop()
    try:
        assert peer.recv(4096) == b""
    except OSError:
        pass  # reset instead of a clean close
    peer.close()

    errors.clear()
    second.start()  # the same port, straight away
    try:
        _wait_listening(port, time.monotonic() + 5)
        assert errors == []
        assert _tls_join(port)["type"] == "channel_joined"
    finally:
        second.stop()

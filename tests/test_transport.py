"""Unit tests for the asyncio transport helpers.

These tests avoid real sockets. They cover the pure TLS/fingerprint
helpers and the send-path behavior that protects Orca from unbounded
writer backlog.
"""

from __future__ import annotations

import asyncio
import hashlib
import importlib.util
import ssl
import sys
import types
from pathlib import Path
from unittest import mock

import pytest


ROOT = Path(__file__).resolve().parent.parent
PKG_NAME = "orca_remote_transport_test"


def _load_transport_module():
    """Load transport.py as a package module so relative imports work."""

    pkg = types.ModuleType(PKG_NAME)
    pkg.__path__ = [str(ROOT)]  # type: ignore[attr-defined]
    sys.modules[PKG_NAME] = pkg

    protocol_spec = importlib.util.spec_from_file_location(
        f"{PKG_NAME}.protocol",
        str(ROOT / "protocol.py"),
    )
    protocol = importlib.util.module_from_spec(protocol_spec)
    sys.modules[f"{PKG_NAME}.protocol"] = protocol
    protocol_spec.loader.exec_module(protocol)

    transport_spec = importlib.util.spec_from_file_location(
        f"{PKG_NAME}.transport",
        str(ROOT / "transport.py"),
    )
    transport = importlib.util.module_from_spec(transport_spec)
    sys.modules[f"{PKG_NAME}.transport"] = transport
    transport_spec.loader.exec_module(transport)
    return transport


class FakeAsyncioTransport:
    def __init__(self, buffered: int = 0):
        self.buffered = buffered

    def get_write_buffer_size(self) -> int:
        return self.buffered


class FakeWriter:
    def __init__(self, buffered: int = 0):
        self.transport = FakeAsyncioTransport(buffered)
        self.writes: list[bytes] = []
        self.drains = 0
        self.closed = False

    def write(self, data: bytes) -> None:
        self.writes.append(data)

    async def drain(self) -> None:
        self.drains += 1

    def close(self) -> None:
        self.closed = True

    async def wait_closed(self) -> None:
        return None


class FakeSSLObject:
    def __init__(self, der: bytes):
        self.der = der

    def getpeercert(self, binary_form=False):
        assert binary_form is True
        return self.der


class FakeFingerprintWriter:
    def __init__(self, ssl_object):
        self.ssl_object = ssl_object

    def get_extra_info(self, name):
        return self.ssl_object if name == "ssl_object" else None


async def _noop_message(_message):
    return None


class TestFingerprintHelpers:
    def test_normalize_fingerprint(self):
        transport = _load_transport_module()
        assert transport._normalize_fingerprint("AA:bb cc-12") == "aabbcc12"

    def test_peer_fingerprint_hashes_der_cert(self):
        transport = _load_transport_module()
        der = b"certificate bytes"
        writer = FakeFingerprintWriter(FakeSSLObject(der))
        assert transport._peer_fingerprint(writer) == hashlib.sha256(der).hexdigest()

    def test_peer_fingerprint_without_ssl_object(self):
        transport = _load_transport_module()
        writer = FakeFingerprintWriter(None)
        assert transport._peer_fingerprint(writer) == ""

    def test_ssl_context_uses_pin_based_trust(self):
        transport = _load_transport_module()
        ctx = transport._make_ssl_context()
        assert ctx.check_hostname is False
        assert ctx.verify_mode == ssl.CERT_NONE
        assert ctx.minimum_version >= ssl.TLSVersion.TLSv1_2


class TestRemoteTransportSend:
    def test_congestion_does_not_drop_a_key_release(self):
        transport_mod = _load_transport_module()
        remote = transport_mod.RemoteTransport(
            host="example.invalid", port=6837, channel="key", fingerprint="aa",
            connection_type="master", on_message=_noop_message,
        )
        writer = FakeWriter(buffered=transport_mod._MAX_WRITE_BUFFER + 1)
        remote._writer = writer
        message = {"type": "key", "vk_code": 0x11, "pressed": False}

        asyncio.run(remote.send(message))

        assert writer.writes == [transport_mod.protocol.encode(message)]

    def test_send_without_writer_is_noop(self):
        transport_mod = _load_transport_module()
        statuses: list[str] = []
        remote = transport_mod.RemoteTransport(
            host="example.invalid",
            port=6837,
            channel="key",
            fingerprint="aa:bb",
            connection_type="master",
            on_message=_noop_message,
            on_status=statuses.append,
        )

        asyncio.run(remote.send({"type": "ping"}))

        assert statuses == []
        assert remote._dropped_outbound == 0

    def test_send_writes_encoded_message_and_drains(self):
        transport_mod = _load_transport_module()
        remote = transport_mod.RemoteTransport(
            host="example.invalid",
            port=6837,
            channel="key",
            fingerprint="aa:bb",
            connection_type="master",
            on_message=_noop_message,
        )
        writer = FakeWriter(buffered=0)
        remote._writer = writer

        asyncio.run(remote.send({"type": "ping"}))

        assert writer.writes == [transport_mod.protocol.encode({"type": "ping"})]
        assert writer.drains == 1
        assert remote._dropped_outbound == 0

    def test_send_drops_when_writer_buffer_is_congested(self):
        transport_mod = _load_transport_module()
        statuses: list[str] = []
        remote = transport_mod.RemoteTransport(
            host="example.invalid",
            port=6837,
            channel="key",
            fingerprint="aa:bb",
            connection_type="master",
            on_message=_noop_message,
            on_status=statuses.append,
        )
        writer = FakeWriter(buffered=transport_mod._MAX_WRITE_BUFFER + 1)
        remote._writer = writer

        asyncio.run(remote.send({"type": "speak", "sequence": ["stale"]}))

        assert writer.writes == []
        assert writer.drains == 0
        assert remote._dropped_outbound == 1
        assert statuses
        assert "outbound buffer congested" in statuses[0]

    def test_constructor_normalizes_expected_fingerprint(self):
        transport_mod = _load_transport_module()
        remote = transport_mod.RemoteTransport(
            host="example.invalid",
            port=6837,
            channel="key",
            fingerprint="AA:BB CC",
            connection_type="master",
            on_message=_noop_message,
        )
        assert remote._expected_fp == "aabbcc"


class ResettingReader:
    async def readline(self) -> bytes:
        raise ConnectionResetError("reset by peer")


class TestRemoteTransportConnection:
    def test_disconnect_notification_does_not_wait_for_tls_close(self, monkeypatch):
        transport_mod = _load_transport_module()
        der = b"relay certificate"
        writer = FakeWriter()
        writer.get_extra_info = FakeFingerprintWriter(FakeSSLObject(der)).get_extra_info
        disconnected = mock.Mock()

        async def run_once():
            closing = asyncio.Event()
            async def wait_closed():
                closing.set()
                await asyncio.Event().wait()
            writer.wait_closed = wait_closed
            async def open_connection(*_args, **_kwargs):
                return ResettingReader(), writer
            monkeypatch.setattr(transport_mod.asyncio, "open_connection", open_connection)
            remote = transport_mod.RemoteTransport(
                host="example.invalid", port=6837, channel="key",
                fingerprint=hashlib.sha256(der).hexdigest(), connection_type="master",
                on_message=_noop_message, on_disconnected=disconnected,
            )
            remote._stop_event = asyncio.Event()
            task = asyncio.create_task(remote._connect_and_read())
            await asyncio.wait_for(closing.wait(), timeout=1)
            try:
                assert remote.connected is False
                disconnected.assert_called_once_with()
            finally:
                task.cancel()
                try:
                    await task
                except asyncio.CancelledError:
                    pass

        asyncio.run(run_once())

    def test_reset_connection_drops_the_dead_writer(self, monkeypatch):
        transport_mod = _load_transport_module()
        disconnected = mock.Mock()
        der = b"relay certificate"
        writer = FakeWriter()
        writer.get_extra_info = FakeFingerprintWriter(FakeSSLObject(der)).get_extra_info

        async def fake_open_connection(*_args, **_kwargs):
            return ResettingReader(), writer

        monkeypatch.setattr(transport_mod.asyncio, "open_connection", fake_open_connection)
        remote = transport_mod.RemoteTransport(
            host="example.invalid",
            port=6837,
            channel="key",
            fingerprint=hashlib.sha256(der).hexdigest(),
            connection_type="master",
            on_message=_noop_message,
            on_disconnected=disconnected,
        )

        async def run_once():
            remote._stop_event = asyncio.Event()
            try:
                await remote._connect_and_read()
            except ConnectionResetError:
                pass

        asyncio.run(run_once())

        assert remote._writer is None
        assert writer.closed is True
        disconnected.assert_called_once_with()


class TestRemoteTransportStop:
    def test_stop_does_not_wait_for_a_hanging_connect(self, monkeypatch):
        transport_mod = _load_transport_module()

        async def hanging_open_connection(*_args, **_kwargs):
            await asyncio.sleep(3600)

        monkeypatch.setattr(transport_mod.asyncio, "open_connection", hanging_open_connection)
        remote = transport_mod.RemoteTransport(
            host="example.invalid",
            port=6837,
            channel="key",
            fingerprint="aa",
            connection_type="master",
            on_message=_noop_message,
        )

        async def start_then_stop():
            remote.start()
            await asyncio.sleep(0.05)
            await asyncio.wait_for(remote.stop(), timeout=1.0)

        asyncio.run(start_then_stop())
        assert remote._task is None


def test_untrusted_relay_that_ignores_tls_close_still_prompts(monkeypatch):
    transport_mod = _load_transport_module()
    monkeypatch.setattr(transport_mod, "_CLOSE_TIMEOUT", 0.05)
    writer = FakeWriter()
    writer.get_extra_info = FakeFingerprintWriter(FakeSSLObject(b"cert")).get_extra_info
    writer.close = mock.Mock()
    writer.transport = mock.Mock()

    async def run():
        async def never():
            await asyncio.Event().wait()
        writer.wait_closed = never
        monkeypatch.setattr(
            transport_mod.asyncio, "open_connection",
            mock.AsyncMock(return_value=(None, writer)),
        )
        remote = transport_mod.RemoteTransport(
            host="example.invalid", port=6837, channel="key", fingerprint="",
            connection_type="master", on_message=_noop_message,
        )
        with pytest.raises(transport_mod.FingerprintMismatch):
            await asyncio.wait_for(remote._connect_and_read(), timeout=2)

    asyncio.run(run())
    writer.transport.abort.assert_called_once()


@pytest.mark.parametrize("stable,expected", [(0.0, [1, 1, 1]), (99.0, [1, 2, 4])])
def test_backoff_starts_over_only_after_a_link_that_lasted(monkeypatch, stable, expected):
    transport_mod = _load_transport_module()
    monkeypatch.setattr(transport_mod, "_STABLE_LINK", stable)
    monkeypatch.setattr(transport_mod, "_BACKOFF_SCHEDULE", (1, 2, 4))
    remote = transport_mod.RemoteTransport(
        host="example.invalid", port=6837, channel="key", fingerprint="aa",
        connection_type="master", on_message=_noop_message,
    )
    delays = []

    async def link():
        remote._connected_at = transport_mod.time.monotonic()
        raise ConnectionResetError

    async def fake_wait_for(awaitable, timeout):
        awaitable.close()
        delays.append(round(timeout))
        if len(delays) == 3:
            remote._stop_event.set()
        raise asyncio.TimeoutError

    async def run():
        remote._stop_event = asyncio.Event()
        remote._connect_and_read = link
        monkeypatch.setattr(transport_mod.asyncio, "wait_for", fake_wait_for)
        await remote._run()

    asyncio.run(run())
    assert delays == expected

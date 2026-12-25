"""Local relay server for Orca Remote.

Implements a minimal NVDA Remote-compatible relay server so remote clients
(NVDA or another Orca Remote) can connect directly to this machine without
needing a public relay server.

The server speaks the same JSON-over-SSL protocol as the official NVDA Remote
relay, supporting protocol_version, join, generate_key, and arbitrary message
relay within a channel.
"""

import json
import os
import select
import socket
import ssl
import subprocess
import threading
import time
import secrets
from logging import getLogger
from orca_remote_debug import dbg
from transport import _enable_keepalive

log = getLogger('local_server')


# Seconds a new connection gets to finish the TLS handshake.
HANDSHAKE_TIMEOUT = 10.0
# Seconds a peer may stall a send before it is dropped. Without a limit
# one sleeping laptop blocked everyone else on the channel.
SEND_TIMEOUT = 10.0
# Longest unterminated line kept for one client.
MAX_LINE = 8 * 1024 * 1024

def _dbg(msg):
    dbg("SRV: %s" % msg)


def _ensure_ssl_cert():
    """Generate a persistent self-signed cert/key pair if not already present.

    Uses the Python 'cryptography' package (always available with Orca's deps).
    Falls back to the 'openssl' binary if the package is unavailable.
    Returns (cert_path, key_path).
    """
    cert_dir = os.path.expanduser("~/.local/share/orca")
    os.makedirs(cert_dir, exist_ok=True)
    cert_path = os.path.join(cert_dir, "orca-remote-cert.pem")
    key_path = os.path.join(cert_dir, "orca-remote-key.pem")
    if not (os.path.exists(cert_path) and os.path.exists(key_path)):
        try:
            _generate_cert_python(cert_path, key_path)
            log.info("Generated SSL certificate (Python) at %s" % cert_path)
        except Exception as py_exc:
            log.warning("Python cert gen failed (%s), trying openssl binary" % py_exc)
            try:
                subprocess.run(
                    [
                        "openssl", "req", "-x509", "-newkey", "rsa:2048",
                        "-keyout", key_path, "-out", cert_path,
                        "-days", "3650", "-nodes", "-subj", "/CN=orca-remote",
                    ],
                    check=True,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                )
                log.info("Generated SSL certificate (openssl) at %s" % cert_path)
            except (subprocess.CalledProcessError, FileNotFoundError) as exc:
                raise RuntimeError(
                    "Cannot generate SSL certificate. Install the Python "
                    "'cryptography' package or the 'openssl' binary.\n%s" % exc
                )
    try:
        os.chmod(key_path, 0o600)  # older versions left it world-readable
    except OSError as exc:
        log.warning("Cannot restrict %s: %s" % (key_path, exc))
    return cert_path, key_path


def _generate_cert_python(cert_path, key_path):
    """Generate a self-signed RSA certificate using the cryptography package."""
    import datetime
    from cryptography import x509
    from cryptography.x509.oid import NameOID
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import rsa

    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)

    with os.fdopen(os.open(key_path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "wb") as f:
        f.write(key.private_bytes(
            encoding=serialization.Encoding.PEM,
            format=serialization.PrivateFormat.TraditionalOpenSSL,
            encryption_algorithm=serialization.NoEncryption(),
        ))

    subject = issuer = x509.Name([
        x509.NameAttribute(NameOID.COMMON_NAME, "orca-remote"),
    ])
    now = datetime.datetime.now(datetime.timezone.utc)
    cert = (
        x509.CertificateBuilder()
        .subject_name(subject)
        .issuer_name(issuer)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now)
        .not_valid_after(now + datetime.timedelta(days=3650))
        .sign(key, hashes.SHA256())
    )

    with open(cert_path, "wb") as f:
        f.write(cert.public_bytes(serialization.Encoding.PEM))


class _Client:
    """Represents one connected remote client."""

    def __init__(self, sock, addr, client_id, server):
        self.sock = sock
        self.addr = addr
        self.client_id = client_id
        self.server = server
        self.channel = None
        self.connection_type = None
        self._buf = b""
        self._lock = threading.Lock()

    def send(self, obj):
        """Send a JSON object to this client (thread-safe)."""
        data = (json.dumps(obj) + "\n").encode("utf-8")
        with self._lock:
            try:
                self.sock.sendall(data)
            except Exception:
                # Possibly half a line sent: the stream is unusable.
                # handle() sees the shutdown and cleans up.
                try:
                    self.sock.shutdown(socket.SHUT_RDWR)
                except Exception:
                    pass

    def _recv(self):
        """Read what is available; None when that is no whole TLS record yet.

        Shares the lock with send(): OpenSSL calls on one connection must
        not overlap. Non-blocking, so a partial record cannot hold it.
        """
        with self._lock:
            timeout = self.sock.gettimeout()
            self.sock.setblocking(False)
            try:
                return self.sock.recv(16384)
            except (ssl.SSLWantReadError, ssl.SSLWantWriteError):
                return None
            finally:
                self.sock.settimeout(timeout)

    def handle(self):
        """Read loop — runs in its own daemon thread."""
        try:
            while True:
                try:
                    readable, _, errored = select.select(
                        [self.sock], [], [self.sock], 10.0
                    )
                except Exception:
                    break
                if errored:
                    break
                if not readable:
                    continue
                try:
                    chunk = self._recv()
                except Exception:
                    break
                if chunk is None:
                    continue
                if not chunk:
                    break
                self._buf += chunk
                if len(self._buf) > MAX_LINE and b"\n" not in self._buf:
                    log.warning("client %s: line too long, dropping" % self.client_id)
                    break
                while b"\n" in self._buf:
                    line, _, self._buf = self._buf.partition(b"\n")
                    self._dispatch(line.strip())
        finally:
            self.server._on_client_gone(self)
            try:
                self.sock.close()
            except Exception:
                pass

    def _dispatch(self, line):
        if not line:
            return
        try:
            obj = json.loads(line)
        except Exception:
            obj = None
        if not isinstance(obj, dict):
            _dbg("client %s: dropped a malformed line" % self.client_id)
            return
        msg_type = obj.pop("type", None)
        if msg_type == "protocol_version":
            pass  # Accept any version
        elif msg_type == "join":
            self._do_join(obj.get("channel"), obj.get("connection_type", "slave"))
        elif msg_type == "generate_key":
            key = str(1000000 + secrets.randbelow(9000000))
            self.send({"type": "generate_key", "key": key})
        elif msg_type is not None and self.channel is not None:
            obj["type"] = msg_type
            # NVDA ignores set_braille_info that does not say who sent it.
            obj["origin"] = self.client_id
            self.server._relay(self, obj)

    def _do_join(self, channel, connection_type):
        if not channel:
            self.send({"type": "error", "message": "no_channel"})
            return
        if self.channel is not None:
            self.send({"type": "error", "message": "already_joined"})
            return
        self.channel = channel
        self.connection_type = connection_type
        existing = self.server._add_to_channel(self, channel)
        # Tell this client about existing channel members
        self.send({
            "type": "channel_joined",
            "channel": channel,
            "user_ids": [c.client_id for c in existing],
            "clients": [
                {"id": c.client_id, "connection_type": c.connection_type}
                for c in existing
            ],
        })
        # Tell existing members that this client joined
        for peer in existing:
            peer.send({
                "type": "client_joined",
                "client": {
                    "id": self.client_id,
                    "connection_type": self.connection_type,
                },
            })


class LocalRelayServer:
    """A minimal NVDA Remote-compatible relay server.

    Starts an SSL TCP listener on *port*. Remote clients (NVDA or another
    Orca Remote instance) connect directly to this machine and communicate
    through channels identified by a shared connection code (channel key).

    Usage::

        server = LocalRelayServer(port=6837)
        server.start()
        # ... later ...
        server.stop()
    """

    def __init__(self, port, on_error=None):
        self.port = port
        self._on_error = on_error  # called with a sentence to speak
        self._lock = threading.Lock()
        self._channels = {}   # channel -> [_Client, ...]
        self._clients = {}    # client_id -> _Client
        self._next_id = 1
        self._server_sock = None
        self._running = False
        self._thread = None

    def start(self):
        """Start the relay server in a background daemon thread."""
        if self._running:
            return
        self._running = True
        self._thread = threading.Thread(
            target=self._serve,
            name="orca_local_relay",
            daemon=True,
        )
        self._thread.start()
        log.info("LocalRelayServer starting on port %d" % self.port)

    def stop(self):
        """Stop the relay server and close all connections."""
        with self._lock:
            self._running = False
            open_socks = [client.sock for client in self._clients.values()]
        if self._server_sock is not None:
            open_socks.append(self._server_sock)
        for sock in open_socks:
            # shutdown() wakes the thread that owns the socket; it closes it.
            try:
                sock.shutdown(socket.SHUT_RDWR)
            except Exception:
                pass
        if self._thread is not None:
            self._thread.join(timeout=2.0)  # so the port is free again
        log.info("LocalRelayServer stopped")

    # ---- internal ----

    def _fail(self, message):
        log.error(message)
        self._running = False
        if self._on_error is not None:
            self._on_error(message)

    def _serve(self):
        try:
            cert, key = _ensure_ssl_cert()
        except RuntimeError as exc:
            log.error(str(exc))
            self._fail("Could not start local server: no certificate")
            return

        ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        try:
            ctx.load_cert_chain(cert, key)
        except Exception as exc:
            log.error("SSL cert load failed: %s" % exc)
            self._fail("Could not start local server: bad certificate")
            return

        if not self._running:
            return  # stopped while the certificate was being made
        # Prefer a dual-stack IPv6 socket (IPV6_V6ONLY=0) so the server
        # accepts connections on all interfaces over both IPv4 and IPv6.
        # Fall back to IPv4-only if IPv6 is unavailable on this system.
        try:
            raw = socket.socket(socket.AF_INET6, socket.SOCK_STREAM)
            raw.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            raw.setsockopt(socket.IPPROTO_IPV6, socket.IPV6_V6ONLY, 0)
            raw.bind(("::", self.port))
        except OSError:
            try:
                raw.close()
            except Exception:
                pass
            raw = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            raw.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            if raw.family == socket.AF_INET:
                raw.bind(("", self.port))
            raw.listen(10)
        except OSError as exc:
            log.error("Cannot bind to port %d: %s" % (self.port, exc))
            self._fail("Could not start local server on port %d" % self.port)
            raw.close()
            return

        self._server_sock = raw
        log.info("LocalRelayServer listening on port %d" % self.port)

        while self._running:
            try:
                readable, _, _ = select.select([raw], [], [], 1.0)
            except Exception:
                break
            if not readable:
                continue
            try:
                conn, addr = raw.accept()
            except Exception:
                if self._running:
                    log.exception("accept() error")
                break
            # The TLS handshake runs on the client's own thread with a
            # deadline. Done here on the accept loop, one peer that opens
            # TCP and never sends a ClientHello (a port scanner, a dead
            # NAT entry) blocked every later connection forever.
            threading.Thread(
                target=self._handshake_and_serve,
                args=(ctx, conn, addr),
                name="orca_handshake",
                daemon=True,
            ).start()

        raw.close()

    def _handshake_and_serve(self, ctx, conn, addr):
        """TLS-wrap one accepted socket, then run its read loop."""
        try:
            conn.settimeout(HANDSHAKE_TIMEOUT)
            _enable_keepalive(conn)
            ssl_conn = ctx.wrap_socket(conn, server_side=True)
            ssl_conn.settimeout(SEND_TIMEOUT)
        except Exception as exc:
            log.warning("SSL handshake failed from %s: %s" % (addr, exc))
            try:
                conn.close()
            except Exception:
                pass
            return
        with self._lock:
            if not self._running:
                ssl_conn.close()
                return
            client_id = self._next_id
            self._next_id += 1
            client = _Client(ssl_conn, addr, client_id, self)
            self._clients[client_id] = client
        _dbg("new client %s from %s" % (client_id, addr))
        threading.current_thread().name = "orca_client_%d" % client_id
        client.handle()

    def _add_to_channel(self, client, channel):
        """Add *client* to *channel*, return list of previously existing clients."""
        with self._lock:
            peers = self._channels.setdefault(channel, [])
            existing = list(peers)
            peers.append(client)
        return existing

    def _on_client_gone(self, client):
        """Called when a client disconnects; notifies remaining channel members."""
        peers_to_notify = []
        with self._lock:
            self._clients.pop(client.client_id, None)
            ch = self._channels.get(client.channel)
            if ch:
                try:
                    ch.remove(client)
                except ValueError:
                    pass
                peers_to_notify = list(ch)
                if not ch:
                    del self._channels[client.channel]
        for peer in peers_to_notify:
            peer.send({"type": "client_left", "client": {"id": client.client_id}})

    def _relay(self, sender, obj):
        """Relay *obj* to all other clients in the sender's channel."""
        with self._lock:
            peers = [
                c for c in self._channels.get(sender.channel, [])
                if c is not sender
            ]
        for peer in peers:
            peer.send(obj)

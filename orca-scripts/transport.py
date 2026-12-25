import hashlib
import json
import os
import threading
import time
import queue
import ssl
import socket
import select
from collections import defaultdict
from logging import getLogger
log = getLogger('transport')
import callback_manager

PROTOCOL_VERSION: int = 2
# Seconds to connect and finish the TLS handshake.
CONNECT_TIMEOUT = 15.0
# Seconds one send may stall before the link counts as dead.
SEND_TIMEOUT = 10.0
KNOWN_SERVERS_PATH = os.path.join(
	os.environ.get("XDG_DATA_HOME") or os.path.expanduser("~/.local/share"),
	"orca", "orca-remote-known-servers.json")


class CertificateChanged(Exception):
	"""The relay's certificate is not the one remembered for it."""

	def __init__(self, address, seen):
		super().__init__("certificate of %s port %s changed" % tuple(address))
		self.address = address
		self.seen = seen


def _load_known_servers():
	try:
		with open(KNOWN_SERVERS_PATH, encoding="utf-8") as f:
			known = json.load(f)
	except FileNotFoundError:
		return {}
	except (OSError, ValueError) as exc:
		log.warning("cannot read %s: %s" % (KNOWN_SERVERS_PATH, exc))
		return {}
	return known if isinstance(known, dict) else {}


def _enable_keepalive(sock):
	"""Notice a peer that vanished without closing (suspend, Wi-Fi change)."""
	sock.setsockopt(socket.SOL_SOCKET, socket.SO_KEEPALIVE, 1)
	for name, value in (("TCP_KEEPIDLE", 60), ("TCP_KEEPINTVL", 15), ("TCP_KEEPCNT", 4)):
		if hasattr(socket, name):
			sock.setsockopt(socket.IPPROTO_TCP, getattr(socket, name), value)


class Transport:
	connected: bool
	successful_connects: int

	def __init__(self, serializer):
		self.serializer = serializer
		self.callback_manager = callback_manager.CallbackManager()
		self.connected = False
		self.successful_connects = 0

	def transport_connected(self):
		self.successful_connects += 1
		self.connected = True
		self.callback_manager.call_callbacks('transport_connected')

class TCPTransport(Transport):
	buffer: bytes
	closed: bool

	def __init__(self, serializer, address, timeout=0):
		super().__init__(serializer=serializer)
		self.closed = False
		#Buffer to hold partially received data
		self.buffer = B''
		self.queue = queue.Queue()
		self.address = address
		self.server_sock = None
		self.queue_thread = None
		self._io_lock = threading.Lock()
		self._read_wants_write = False
		# Goes up on close(), so a thread still connecting or winding down
		# leaves the connection that replaced its own alone.
		self._epoch = 0
		self.timeout = timeout
		self.reconnector_thread = ConnectorThread(self)

	def run(self):
		self.closed = False
		epoch = self._epoch
		try:
			sock = self.create_outbound_socket(self.address)
		except Exception:
			self.callback_manager.call_callbacks('transport_connection_failed')
			raise
		if epoch != self._epoch:
			sock.close()
			return
		self.server_sock = sock
		self.transport_connected()
		self.queue_thread = threading.Thread(target=self.send_queue)
		self.queue_thread.daemon = True
		self.queue_thread.start()
		while self.server_sock is sock:
			try:
				with self._io_lock:
					pending = sock.pending()
				if pending:
					readers, writers, error = [sock], [], []
				else:
					readers, writers, error = select.select(
						[sock], [sock] if self._read_wants_write else [], [sock])
			except (OSError, ValueError, TypeError):
				self.buffer = b''
				break
			if sock in error:
				self.buffer = b""
				break
			if sock in readers or sock in writers:
				try:
					self.handle_server_data()
				except socket.error:
					self.buffer = b''
					break
		if epoch == self._epoch:
			self.connected = False
		self.callback_manager.call_callbacks('transport_disconnected')
		if epoch == self._epoch:
			self._disconnect()

	def create_outbound_socket(self, address):
		"""Connect and check the relay's certificate before anything is sent.

		A certificate that is valid for the host name is accepted, so
		renewals go unnoticed. Any other is remembered on first use and has
		to stay the same. This machine's own relay needs no check.
		"""
		if address[0] in ("localhost", "127.0.0.1", "::1"):
			return self._open(address, verify=False)
		try:
			sock, seen = self._open(address, verify=True), "ca"
		except ssl.SSLCertVerificationError:
			sock = self._open(address, verify=False)
			seen = hashlib.sha256(sock.getpeercert(True)).hexdigest()
		known = _load_known_servers().get("%s:%s" % tuple(address))
		if seen not in ("ca", known) and known is not None:
			sock.close()
			raise CertificateChanged(address, seen)
		if seen != known:
			self.trust_certificate(address, seen)
			if seen != "ca":
				self.callback_manager.call_callbacks('transport_certificate_remembered', address)
		return sock

	def _open(self, address, verify):
		context = ssl.create_default_context()
		if not verify:
			context.check_hostname = False
			context.verify_mode = ssl.CERT_NONE
		# Tries every address of the host, so broken IPv6 falls back to IPv4.
		raw = socket.create_connection(tuple(address), timeout=self.timeout or CONNECT_TIMEOUT)
		try:
			raw.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
			_enable_keepalive(raw)
			sock = context.wrap_socket(raw, server_hostname=address[0])
		except Exception:
			raw.close()
			raise
		sock.settimeout(SEND_TIMEOUT)  # reads never block, see handle_server_data
		return sock

	def trust_certificate(self, address, seen):
		"""Remember *seen* ("ca" or a SHA-256 fingerprint) for this server."""
		known = _load_known_servers()
		known["%s:%s" % tuple(address)] = seen
		temporary = KNOWN_SERVERS_PATH + ".new"
		try:
			with open(temporary, "w", encoding="utf-8") as f:
				json.dump(known, f, indent=2)
			os.replace(temporary, KNOWN_SERVERS_PATH)
		except OSError as exc:
			log.warning("cannot save %s: %s" % (KNOWN_SERVERS_PATH, exc))

	def handle_server_data(self):
		# This approach may be problematic:
		# See also server.py handle_data in class Client.
		buffSize = 16384
		sock = self.server_sock
		if sock is None:
			return
		# OpenSSL calls must not overlap across the reader/sender threads.
		# A TLS session ticket can make select readable without any app
		# data: never hold the lock in a blocking recv while join waits.
		with self._io_lock:
			timeout = sock.gettimeout()
			sock.setblocking(False)
			self._read_wants_write = False
			try:
				chunk = sock.recv(buffSize)
			except ssl.SSLWantReadError:
				return
			except ssl.SSLWantWriteError:
				self._read_wants_write = True
				return
			finally:
				sock.settimeout(timeout)
		if not chunk:
			self._disconnect()
			return
		data = self.buffer + chunk
		self.buffer = b''
		if b'\n' not in data:
			self.buffer += data
			return
		while b'\n' in data:
			line, sep, data = data.partition(b'\n')
			self.parse(line)
		self.buffer += data

	def parse(self, line):
		# A bad line raised out of run(), which ConnectorThread does not
		# catch, so the connection died for good. Drop the line instead.
		try:
			obj = self.serializer.deserialize(line)
		except ValueError:
			log.warning("dropped a malformed line of %d bytes" % len(line))
			return
		if not isinstance(obj, dict) or not isinstance(obj.get('type'), str):
			return
		callback = "msg_"+obj['type']
		del obj['type']
		self.callback_manager.call_callbacks(callback, **obj)

	def send_queue(self):
		while True:
			item = self.queue.get()
			if item is None:
				return
			sock = self.server_sock
			if sock is None:
				return
			try:
				with self._io_lock:
					sock.sendall(item)
			except socket.error:
				# Possibly half a message sent: end the link so the
				# reader notices and the connector dials again.
				try:
					sock.shutdown(socket.SHUT_RDWR)
				except Exception:
					pass
				return

	def send(self, type, **kwargs):
		obj = self.serializer.serialize(type=type, **kwargs)
		if self.connected:
			self.queue.put(obj)

	def _disconnect(self):
		"""Disconnect the transport due to an error, without closing the connector thread."""
		# run() clears `connected` before calling this, so guard on what is
		# still open instead; checking the flag left the socket and the
		# sender thread behind after every dropped connection.
		self.connected = False
		self.buffer = b''
		sock = self.server_sock
		self.server_sock = None
		if sock is not None:
			try:
				sock.shutdown(socket.SHUT_RDWR)
			except Exception:
				pass
			try:
				sock.close()
			except Exception:
				pass
		if self.queue_thread is not None:
			self.queue.put(None)
			if self.queue_thread is not threading.current_thread():
				self.queue_thread.join()
			self.queue_thread = None
		clear_queue(self.queue)

	def close(self):
		self.callback_manager.call_callbacks('transport_closing')
		self.reconnector_thread.running = False
		self._epoch += 1
		self._disconnect()
		self.closed = True
		self.reconnector_thread = ConnectorThread(self)

class RelayTransport(TCPTransport):

	def __init__(self, serializer, address, timeout=0, channel=None, connection_type=None, protocol_version=PROTOCOL_VERSION):
		super().__init__(address=address, serializer=serializer, timeout=timeout)
		log.info("Connecting to %s channel %s" % (address, channel))
		self.channel = channel
		self.connection_type = connection_type
		self.protocol_version = protocol_version
		self.callback_manager.register_callback('transport_connected', self.on_connected)

	def on_connected(self):
		self.send('protocol_version', version=self.protocol_version)
		if self.channel is not None:
			self.send('join', channel=self.channel, connection_type=self.connection_type)
		else:
			self.send('generate_key')

	def reconnect(self, address, channel, connection_type=None):
		"""Reconnect to a new server with new parameters."""
		self.close()
		self.address = address
		self.channel = channel
		if connection_type:
			self.connection_type = connection_type
		self.reconnector_thread = ConnectorThread(self)
		self.reconnector_thread.start()

class ConnectorThread(threading.Thread):

	def __init__(self, connector, connect_delay=5):
		super().__init__()
		self.connect_delay = connect_delay
		self.running = True
		self.connector = connector
		self.name = self.name + "_connector_loop"
		self.daemon = True

	def run(self):
		while self.running:
			try:
				self.connector.run()
			except CertificateChanged as exc:
				log.warning(str(exc))
				if self.running:
					self.connector.callback_manager.call_callbacks(
						'transport_certificate_changed', exc.address, exc.seen)
				return  # retrying cannot help; the user has to decide
			except socket.error:
				pass
			except Exception:
				# Anything else ended this thread, and with it reconnecting.
				log.exception("connection attempt failed")
			time.sleep(self.connect_delay)
		log.info("Ending control connector thread %s" % self.name)

def clear_queue(queue):
	try:
		while True:
			queue.get_nowait()
	except Exception:
		pass

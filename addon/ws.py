# Minimal dependency-free RFC 6455 WebSocket server (Blender ships without one)

import base64
import hashlib
import hmac
import ipaddress
import json
import queue
import socket
import struct
import threading

GUID = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"
MAX_MESSAGE = 64 * 1024 * 1024
MAX_CONNECTIONS = 32
HANDSHAKE_TIMEOUT = 10.0
TOKEN_HEADER = "x-blenderbridge-token"

OP_CONT, OP_TEXT, OP_BIN, OP_CLOSE, OP_PING, OP_PONG = 0x0, 0x1, 0x2, 0x8, 0x9, 0xA


def _is_loopback(ip):
    try:
        return ipaddress.ip_address(ip).is_loopback
    except ValueError:
        return False


def _host_name(host):
    # -- "localhost:51580" / "[::1]:51580" -> bare lower-case name
    host = host.strip().lower()
    if host.startswith("["):
        return host[1:].split("]", 1)[0]
    return host.rsplit(":", 1)[0] if host.count(":") == 1 else host


def _host_allowed(host):
    # -- A rebinding attack needs a DNS name the attacker controls, so only names that can't be one are accepted
    name = _host_name(host)
    if name == "localhost" or name == socket.gethostname().lower():
        return True
    try:
        ipaddress.ip_address(name)
        return True
    except ValueError:
        return False


def refusal(headers, peer_ip, token):
    """Why this request must be refused as (status, message), or None when it's allowed."""
    # -- Browsers always send Origin on WebSocket handshakes and page scripts can't remove it, so this keeps web
    # -- pages out. Browser navigations and no-cors fetches carry Sec-Fetch-* instead. Studio sends neither.
    if "origin" in headers or any(k.startswith("sec-fetch-") for k in headers):
        return b"403 Forbidden", b"BlenderBridge doesn't accept connections from web pages"
    if not _host_allowed(headers.get("host", "")):
        return b"403 Forbidden", b"Unexpected Host header"
    if not _is_loopback(peer_ip):
        given = headers.get(TOKEN_HEADER, "")
        if not token or not hmac.compare_digest(given.encode("utf-8"), token.encode("utf-8")):
            return b"401 Unauthorized", b"Connecting over the network needs the add-on's access token"
    return None


class Client:
    def __init__(self, server, sock, addr, cid):
        self.server = server
        self.sock = sock
        self.addr = addr
        self.id = cid
        self.alive = True
        self.opened = False
        self.out = queue.Queue()
        self.pending_bytes = 0
        self._lock = threading.Lock()

    # -- Thread-safe enqueue of a text message
    def send_text(self, text):
        if not self.alive:
            return
        data = text.encode("utf-8")
        with self._lock:
            self.pending_bytes += len(data)
        self.out.put((OP_TEXT, data))

    def send_ping(self):
        if self.alive:
            self.out.put((OP_PING, b"bb"))

    def close(self):
        if self.alive:
            self.alive = False
            self.out.put(None)
            try:
                self.sock.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass

    def _recv_exact(self, n):
        buf = bytearray()
        while len(buf) < n:
            chunk = self.sock.recv(min(n - len(buf), 1 << 20))
            if not chunk:
                raise ConnectionError("socket closed")
            buf += chunk
        return bytes(buf)

    def _handshake(self):
        data = b""
        while b"\r\n\r\n" not in data:
            chunk = self.sock.recv(4096)
            if not chunk:
                raise ConnectionError("closed during handshake")
            data += chunk
            if len(data) > 65536:
                raise ConnectionError("handshake too large")
        head = data.split(b"\r\n\r\n", 1)[0].decode("latin-1")
        headers = {}
        for line in head.split("\r\n")[1:]:
            if ":" in line:
                k, v = line.split(":", 1)
                headers[k.strip().lower()] = v.strip()
        refused = refusal(headers, self.addr[0], self.server.token)
        if refused:
            self._reply(refused[0], "text/plain", refused[1])
            raise ConnectionError("refused")
        key = headers.get("sec-websocket-key")
        if not key or "websocket" not in headers.get("upgrade", "").lower():
            # -- Plain GET /info lets Studio list every open Blender window before connecting
            request = head.split("\r\n", 1)[0].split(" ")
            if len(request) >= 2 and request[0] == "GET" and request[1].split("?")[0] == "/info":
                info = dict(self.server.info)
                info["port"] = self.server.port
                info["clients"] = len(self.server.clients)
                self._reply(b"200 OK", "application/json", json.dumps(info).encode())
            else:
                self._reply(b"400 Bad Request", "text/plain", b"BlenderBridge WebSocket endpoint")
            raise ConnectionError("not a websocket request")
        accept = base64.b64encode(hashlib.sha1((key + GUID).encode()).digest()).decode()
        self.sock.sendall(
            (
                "HTTP/1.1 101 Switching Protocols\r\n"
                "Upgrade: websocket\r\n"
                "Connection: Upgrade\r\n"
                f"Sec-WebSocket-Accept: {accept}\r\n\r\n"
            ).encode()
        )

    def _reply(self, status, ctype, body):
        self.sock.sendall(
            b"HTTP/1.1 " + status + b"\r\nContent-Type: " + ctype.encode() + b"\r\nCache-Control: no-store\r\nContent-Length: "
            + str(len(body)).encode() + b"\r\nConnection: close\r\n\r\n" + body
        )

    def _read_frame(self):
        b1, b2 = self._recv_exact(2)
        fin = bool(b1 & 0x80)
        op = b1 & 0x0F
        masked = bool(b2 & 0x80)
        n = b2 & 0x7F
        if n == 126:
            n = struct.unpack(">H", self._recv_exact(2))[0]
        elif n == 127:
            n = struct.unpack(">Q", self._recv_exact(8))[0]
        if n > MAX_MESSAGE:
            raise ConnectionError("frame too large")
        mask = self._recv_exact(4) if masked else None
        payload = self._recv_exact(n) if n else b""
        if mask:
            payload = _unmask(payload, mask)
        return fin, op, payload

    def reader(self):
        try:
            self.sock.settimeout(HANDSHAKE_TIMEOUT)
            self._handshake()
            self.sock.settimeout(None)
            self.opened = True
            self.server._event(self.id, "open", self)
            parts, part_op, size = [], None, 0
            while self.alive:
                fin, op, payload = self._read_frame()
                if op == OP_PING:
                    self.out.put((OP_PONG, payload))
                    continue
                if op == OP_PONG:
                    continue
                if op == OP_CLOSE:
                    self.out.put((OP_CLOSE, payload[:2]))
                    break
                if op in (OP_TEXT, OP_BIN):
                    parts, part_op, size = [payload], op, len(payload)
                elif op == OP_CONT and part_op is not None:
                    parts.append(payload)
                    size += len(payload)
                else:
                    continue
                if size > MAX_MESSAGE:
                    raise ConnectionError("message too large")
                if fin:
                    msg = b"".join(parts)
                    parts, part_op, size = [], None, 0
                    if len(msg) < 256 and b'"ping"' in msg and self._pong(msg):
                        continue
                    self.server._event(self.id, "message", msg.decode("utf-8", "replace"))
        except (OSError, ConnectionError, ValueError):
            pass
        finally:
            self.close()
            self.server._release()
            try:
                self.sock.close()
            except OSError:
                pass
            if self.opened:
                self.server._event(self.id, "close", None)

    def _pong(self, msg):
        # -- Answered here, not on Blender's main thread, so a long bake or render doesn't look like a dead connection
        try:
            d = json.loads(msg)
        except ValueError:
            return False
        if not isinstance(d, dict) or d.get("t") != "ping":
            return False
        self.send_text(json.dumps({"t": "pong", "ts": d.get("ts")}, separators=(",", ":")))
        return True

    def writer(self):
        try:
            while True:
                item = self.out.get()
                if item is None:
                    break
                op, data = item
                self.sock.sendall(_frame(op, data))
                if op == OP_TEXT:
                    with self._lock:
                        self.pending_bytes -= len(data)
                if op == OP_CLOSE:
                    break
        except OSError:
            pass
        finally:
            self.alive = False


def _unmask(payload, mask):
    # -- XOR unmask using int arithmetic (fast for large payloads)
    n = len(payload)
    if n == 0:
        return payload
    key = (mask * (n // 4 + 1))[:n]
    return (int.from_bytes(payload, "little") ^ int.from_bytes(key, "little")).to_bytes(n, "little")


def _frame(op, data):
    n = len(data)
    head = bytes([0x80 | op])
    if n < 126:
        head += bytes([n])
    elif n < 65536:
        head += bytes([126]) + struct.pack(">H", n)
    else:
        head += bytes([127]) + struct.pack(">Q", n)
    return head + data


class Server:
    def __init__(self, host, port, token=""):
        self.host = host
        self.port = port
        # -- Required from every peer that isn't this computer
        self.token = token
        self._slots = threading.BoundedSemaphore(MAX_CONNECTIONS)
        self.events = queue.Queue()
        self.clients = {}
        self._sock = None
        self._stop = threading.Event()
        self._thread = None
        self._next_id = 1
        self.error = ""
        # -- Served at GET /info; replaced (never mutated) from Blender's main thread
        self.info = {}

    @property
    def running(self):
        return self._thread is not None and self._thread.is_alive()

    def start(self):
        self.stop()
        self._stop.clear()
        s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        # -- Windows would let a second Blender share the port with SO_REUSEADDR, so claim it exclusively there
        if hasattr(socket, "SO_EXCLUSIVEADDRUSE"):
            s.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        else:
            s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            s.bind((self.host, self.port))
        except OSError as e:
            s.close()
            self.error = f"Port {self.port} unavailable: {e.strerror or e}"
            raise
        s.listen(8)
        s.settimeout(0.25)
        self._sock = s
        self.error = ""
        self._thread = threading.Thread(target=self._accept_loop, name="BlenderBridgeAccept", daemon=True)
        self._thread.start()

    def stop(self):
        self._stop.set()
        for c in list(self.clients.values()):
            c.close()
        self.clients.clear()
        if self._sock:
            try:
                self._sock.close()
            except OSError:
                pass
            self._sock = None
        if self._thread:
            self._thread.join(timeout=1.0)
            self._thread = None

    def _accept_loop(self):
        while not self._stop.is_set():
            try:
                sock, addr = self._sock.accept()
            except socket.timeout:
                continue
            except OSError:
                break
            if not self._slots.acquire(blocking=False):
                sock.close()
                continue
            sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
            cid = self._next_id
            self._next_id += 1
            c = Client(self, sock, addr, cid)
            threading.Thread(target=c.reader, name=f"BlenderBridgeRead{cid}", daemon=True).start()
            threading.Thread(target=c.writer, name=f"BlenderBridgeWrite{cid}", daemon=True).start()

    def _release(self):
        self._slots.release()

    def _event(self, cid, kind, data):
        if kind == "open":
            self.clients[cid] = data
        elif kind == "close":
            self.clients.pop(cid, None)
        self.events.put((cid, kind, data))

    def poll(self, limit=512):
        out = []
        for _ in range(limit):
            try:
                out.append(self.events.get_nowait())
            except queue.Empty:
                break
        return out

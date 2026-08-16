"""A minimal RFC 6455 WebSocket client.

Only what the Discord gateway needs: a TLS `wss://` connection, text frames,
ping/pong, and clean closes. Written against the standard library so the
project keeps its single dependency (`anthropic`, used elsewhere).

The reader is buffered rather than blocking-per-frame: `recv(timeout)` returns
`None` when the timeout expires with no complete message, which is what lets
the gateway loop send heartbeats on schedule without a second thread.
"""

from __future__ import annotations

import base64
import hashlib
import logging
import os
import socket
import ssl
import struct
import urllib.parse
from dataclasses import dataclass

log = logging.getLogger(__name__)

# Opcodes (RFC 6455 section 5.2).
OP_CONTINUATION = 0x0
OP_TEXT = 0x1
OP_BINARY = 0x2
OP_CLOSE = 0x8
OP_PING = 0x9
OP_PONG = 0xA

_HANDSHAKE_GUID = "258EAFA5-E914-47DA-95CA-C5AB0DC85B10"
# A READY payload for a large account is a few hundred KB; 32 MiB is far above
# anything legitimate and stops a corrupt length field from eating memory.
MAX_PAYLOAD = 32 * 1024 * 1024
_RECV_CHUNK = 65536


class WebSocketError(RuntimeError):
    """Protocol or transport failure."""


class WebSocketClosed(WebSocketError):
    """The peer closed the connection.

    `code` is the RFC 6455 / Discord close code, or 1006 when the socket
    dropped without a close frame.
    """

    def __init__(self, code: int = 1006, reason: str = "") -> None:
        super().__init__(f"websocket closed ({code}){f': {reason}' if reason else ''}")
        self.code = code
        self.reason = reason


@dataclass
class Frame:
    fin: bool
    opcode: int
    payload: bytes


def _apply_mask(payload: bytes, mask: bytes) -> bytes:
    """XOR `payload` with the repeating 4-byte `mask` (a no-op if unmasked)."""
    if not mask or not payload:
        return payload
    size = len(payload)
    key = (mask * (size // 4 + 1))[:size]
    return (int.from_bytes(payload, "big") ^ int.from_bytes(key, "big")).to_bytes(size, "big")


def encode_frame(opcode: int, payload: bytes = b"", *, mask: bytes | None = None, fin: bool = True) -> bytes:
    """Encode one frame. Client frames must be masked, so `mask` defaults to random."""
    if mask is None:
        mask = os.urandom(4)
    if len(mask) not in (0, 4):
        raise ValueError("mask must be 4 bytes (or empty for a server frame)")
    header = bytearray()
    header.append((0x80 if fin else 0x00) | (opcode & 0x0F))
    flag = 0x80 if mask else 0x00
    size = len(payload)
    if size < 126:
        header.append(flag | size)
    elif size < 1 << 16:
        header.append(flag | 126)
        header += struct.pack("!H", size)
    else:
        header.append(flag | 127)
        header += struct.pack("!Q", size)
    header += mask
    return bytes(header) + _apply_mask(payload, mask)


def parse_frame(buf: bytes) -> tuple[Frame, int] | None:
    """Parse the first frame in `buf`. Returns (frame, bytes consumed), or None
    if `buf` doesn't yet hold a complete frame."""
    if len(buf) < 2:
        return None
    first, second = buf[0], buf[1]
    masked = bool(second & 0x80)
    size = second & 0x7F
    offset = 2
    if size == 126:
        if len(buf) < 4:
            return None
        size = struct.unpack_from("!H", buf, 2)[0]
        offset = 4
    elif size == 127:
        if len(buf) < 10:
            return None
        size = struct.unpack_from("!Q", buf, 2)[0]
        offset = 10
    if size > MAX_PAYLOAD:
        raise WebSocketError(f"frame payload of {size} bytes exceeds the {MAX_PAYLOAD} byte limit")
    mask = b""
    if masked:
        if len(buf) < offset + 4:
            return None
        mask = bytes(buf[offset : offset + 4])
        offset += 4
    if len(buf) < offset + size:
        return None
    payload = _apply_mask(bytes(buf[offset : offset + size]), mask)
    return Frame(bool(first & 0x80), first & 0x0F, payload), offset + size


class WebSocket:
    """A connected client. Create one with `connect()`."""

    def __init__(self, sock: socket.socket, *, buffered: bytes = b"") -> None:
        self._sock = sock
        self._buf = bytearray(buffered)
        self._fragments: list[bytes] = []
        self._fragment_opcode = 0
        self.closed = False

    # --- reading ---

    def recv(self, timeout: float) -> str | None:
        """Return the next complete text message, or None if `timeout` elapses."""
        deadline = _now() + max(0.0, timeout)
        while True:
            message = self._drain_buffer()
            if message is not None:
                return message
            remaining = deadline - _now()
            if remaining <= 0:
                return None
            if not self._fill(remaining):
                return None

    def _fill(self, timeout: float) -> bool:
        """Read more bytes into the buffer. False if the timeout expired first."""
        try:
            self._sock.settimeout(timeout)
            chunk = self._sock.recv(_RECV_CHUNK)
        except (socket.timeout, ssl.SSLWantReadError):
            return False
        except OSError as exc:
            raise WebSocketClosed(1006, str(exc)) from exc
        if not chunk:
            raise WebSocketClosed(1006, "connection closed by peer")
        self._buf += chunk
        return True

    def _drain_buffer(self) -> str | None:
        """Consume whole frames from the buffer, answering control frames.

        Returns the first complete data message, or None when more bytes are needed.
        """
        while True:
            parsed = parse_frame(bytes(self._buf))
            if parsed is None:
                return None
            frame, consumed = parsed
            del self._buf[:consumed]

            if frame.opcode == OP_CLOSE:
                code, reason = 1005, ""
                if len(frame.payload) >= 2:
                    code = struct.unpack_from("!H", frame.payload, 0)[0]
                    reason = frame.payload[2:].decode("utf-8", "replace")
                self.closed = True
                raise WebSocketClosed(code, reason)
            if frame.opcode == OP_PING:
                self._send_frame(OP_PONG, frame.payload)
                continue
            if frame.opcode == OP_PONG:
                continue

            if frame.opcode == OP_CONTINUATION:
                if not self._fragments:
                    raise WebSocketError("continuation frame with nothing to continue")
            elif frame.opcode in (OP_TEXT, OP_BINARY):
                if self._fragments:
                    raise WebSocketError("new data frame arrived mid-fragment")
                self._fragment_opcode = frame.opcode
            else:
                raise WebSocketError(f"unsupported opcode 0x{frame.opcode:x}")

            self._fragments.append(frame.payload)
            if not frame.fin:
                continue
            payload = b"".join(self._fragments)
            self._fragments = []
            return payload.decode("utf-8", "replace")

    # --- writing ---

    def send(self, message: str) -> None:
        self._send_frame(OP_TEXT, message.encode("utf-8"))

    def _send_frame(self, opcode: int, payload: bytes = b"") -> None:
        if self.closed:
            raise WebSocketClosed(1006, "cannot write to a closed websocket")
        try:
            self._sock.settimeout(30.0)
            self._sock.sendall(encode_frame(opcode, payload))
        except OSError as exc:
            self.closed = True
            raise WebSocketClosed(1006, str(exc)) from exc

    def close(self, code: int = 1000, reason: str = "") -> None:
        """Send a close frame (best effort) and drop the socket."""
        if not self.closed:
            try:
                self._send_frame(OP_CLOSE, struct.pack("!H", code) + reason.encode("utf-8"))
            except (WebSocketError, OSError):
                pass
        self.closed = True
        try:
            self._sock.close()
        except OSError:
            pass


def _now() -> float:
    import time

    return time.monotonic()


def connect(url: str, *, timeout: float = 30.0, headers: dict[str, str] | None = None) -> WebSocket:
    """Open a WebSocket to `url` (ws:// or wss://) and complete the handshake."""
    parts = urllib.parse.urlsplit(url)
    if parts.scheme not in ("ws", "wss"):
        raise ValueError(f"not a websocket url: {url}")
    secure = parts.scheme == "wss"
    host = parts.hostname or ""
    port = parts.port or (443 if secure else 80)
    target = parts.path or "/"
    if parts.query:
        target = f"{target}?{parts.query}"

    sock: socket.socket = socket.create_connection((host, port), timeout=timeout)
    try:
        if secure:
            sock = ssl.create_default_context().wrap_socket(sock, server_hostname=host)

        key = base64.b64encode(os.urandom(16)).decode("ascii")
        lines = [
            f"GET {target} HTTP/1.1",
            f"Host: {host}:{port}" if parts.port else f"Host: {host}",
            "Upgrade: websocket",
            "Connection: Upgrade",
            f"Sec-WebSocket-Key: {key}",
            "Sec-WebSocket-Version: 13",
        ]
        for name, value in (headers or {}).items():
            lines.append(f"{name}: {value}")
        sock.sendall(("\r\n".join(lines) + "\r\n\r\n").encode("ascii"))

        raw = bytearray()
        while b"\r\n\r\n" not in raw:
            chunk = sock.recv(_RECV_CHUNK)
            if not chunk:
                raise WebSocketError("server closed the connection during the handshake")
            raw += chunk
            if len(raw) > 64 * 1024:
                raise WebSocketError("handshake response header is implausibly large")
        head, _, rest = bytes(raw).partition(b"\r\n\r\n")
        _check_handshake(head.decode("latin-1"), key)
        # `rest` can already hold the first frames — keep them.
        return WebSocket(sock, buffered=rest)
    except Exception:
        sock.close()
        raise


def _check_handshake(head: str, key: str) -> None:
    status_line, _, header_block = head.partition("\r\n")
    fields = status_line.split(" ", 2)
    if len(fields) < 2 or fields[1] != "101":
        raise WebSocketError(f"handshake rejected: {status_line.strip()}")
    headers = {}
    for line in header_block.split("\r\n"):
        name, sep, value = line.partition(":")
        if sep:
            headers[name.strip().lower()] = value.strip()
    if headers.get("upgrade", "").lower() != "websocket":
        raise WebSocketError("handshake response is missing `Upgrade: websocket`")
    expected = base64.b64encode(hashlib.sha1((key + _HANDSHAKE_GUID).encode("ascii")).digest()).decode("ascii")
    if headers.get("sec-websocket-accept") != expected:
        raise WebSocketError("handshake response has a bad Sec-WebSocket-Accept")

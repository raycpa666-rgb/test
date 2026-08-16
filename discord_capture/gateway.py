"""The Discord gateway protocol: connect, identify, heartbeat, resume, dispatch.

One blocking loop, no threads. `recv` is given a deadline that expires when the
next heartbeat is due, so a quiet connection still gets its keepalives.

Reference: https://discord.com/developers/docs/topics/gateway
"""

from __future__ import annotations

import json
import logging
import random
import time
import urllib.error
import urllib.request
from typing import Callable

from . import ws

log = logging.getLogger(__name__)

API_BASE = "https://discord.com/api/v10"
DEFAULT_GATEWAY = "wss://gateway.discord.gg"
GATEWAY_QUERY = "?v=10&encoding=json"

OP_DISPATCH = 0
OP_HEARTBEAT = 1
OP_IDENTIFY = 2
OP_RESUME = 6
OP_RECONNECT = 7
OP_INVALID_SESSION = 9
OP_HELLO = 10
OP_HEARTBEAT_ACK = 11

# Close codes Discord will never let us recover from — reconnecting just loops.
FATAL_CLOSE_CODES = {
    4004: "authentication failed — check DISCORD_BOT_TOKEN",
    4010: "invalid shard sent in IDENTIFY",
    4011: "sharding required: this bot is in too many guilds for one connection",
    4012: "invalid API version",
    4013: "invalid gateway intents",
    4014: (
        "disallowed gateway intents — enable the MESSAGE CONTENT INTENT for this bot at "
        "https://discord.com/developers/applications (Bot > Privileged Gateway Intents)"
    ),
}
# A session can only be resumed for a few minutes after it drops; past that
# Discord answers with INVALID_SESSION and we start clean.
RESUMABLE_CLOSE_CODES = {1000, 1001, 1005, 1006, 4000, 4001, 4002, 4003, 4005, 4007, 4008, 4009}
MAX_BACKOFF = 60.0


class FatalGatewayError(RuntimeError):
    """Reconnecting cannot help: bad token, missing intents, sharding required."""


class GatewayClient:
    """Maintains one gateway session, reconnecting until told to stop.

    `on_event(name, data)` is called for every DISPATCH. Everything Discord-
    specific stops here; the listener above only sees event names and payloads.
    """

    def __init__(
        self,
        token: str,
        intents: int,
        on_event: Callable[[str, dict], None],
        *,
        base_url: str = DEFAULT_GATEWAY,
        connect: Callable[..., ws.WebSocket] = ws.connect,
        sleep: Callable[[float], None] = time.sleep,
        monotonic: Callable[[], float] = time.monotonic,
    ) -> None:
        self.token = token
        self.intents = intents
        self.on_event = on_event
        self.base_url = base_url or DEFAULT_GATEWAY
        self._connect = connect
        self._sleep = sleep
        self._monotonic = monotonic

        self.session_id = ""
        self.resume_url = ""
        self.sequence: int | None = None
        self.user_id = ""
        self._stopped = False

    def stop(self) -> None:
        """Ask the loop to return after the current iteration (signal-safe)."""
        self._stopped = True

    @property
    def stopped(self) -> bool:
        return self._stopped

    # --- connection lifecycle ---

    def run(self, *, max_reconnects: int | None = None) -> None:
        """Connect and dispatch events until stopped, reconnecting on failure.

        `max_reconnects` caps how many times the connection is re-established;
        None (the default) means reconnect forever. Backoff is driven by a
        separate count of *consecutive* failures, so a connection that ran
        fine before dropping retries immediately rather than waiting a minute.
        """
        reconnects = 0
        failures = 0
        while not self._stopped:
            socket = None
            progressed = False
            try:
                url = (self.resume_url or self.base_url) + GATEWAY_QUERY
                log.info("connecting to %s", url.split("?")[0])
                socket = self._connect(url)
                progressed = self._session(socket)
            except FatalGatewayError:
                raise
            except ws.WebSocketClosed as exc:
                reason = FATAL_CLOSE_CODES.get(exc.code)
                if reason:
                    raise FatalGatewayError(f"gateway closed with {exc.code}: {reason}") from exc
                if exc.code not in RESUMABLE_CLOSE_CODES:
                    # Unknown code: keep the session id but don't assume it resumes.
                    log.warning("gateway closed with an unrecognized code %s: %s", exc.code, exc.reason)
                log.warning("connection lost (%s), reconnecting", exc)
            except (ws.WebSocketError, OSError) as exc:
                log.warning("connection error (%s), reconnecting", exc)
            finally:
                if socket is not None:
                    socket.close()

            if self._stopped:
                break
            failures = 0 if progressed else failures + 1
            if max_reconnects is not None and reconnects >= max_reconnects:
                log.warning("giving up after %d reconnect(s)", reconnects)
                return
            reconnects += 1
            delay = self._backoff(max(failures, 1)) if failures else 0.0
            log.info("reconnecting in %.1fs (reconnect %d)", delay, reconnects)
            self._sleep(delay)

    def _backoff(self, attempts: int) -> float:
        """Exponential backoff with jitter, so a gateway blip doesn't stampede."""
        return min(MAX_BACKOFF, 2.0 ** min(attempts, 6)) * (0.5 + random.random() / 2)

    def _session(self, socket: ws.WebSocket) -> bool:
        """Run one connection from HELLO until it drops or we're stopped.

        Returns whether the session got far enough to dispatch anything — the
        signal that this was a working connection rather than a failing one.
        """
        interval = self._await_hello(socket)
        resuming = bool(self.session_id and self.sequence is not None)
        if resuming:
            log.info("resuming session %s at sequence %s", self.session_id, self.sequence)
            self._send(socket, OP_RESUME, {
                "token": self.token,
                "session_id": self.session_id,
                "seq": self.sequence,
            })
        else:
            self._send(socket, OP_IDENTIFY, {
                "token": self.token,
                "intents": self.intents,
                "properties": {"os": "linux", "browser": "discord_capture", "device": "discord_capture"},
            })

        # Discord asks for a random offset on the first beat to spread load.
        next_heartbeat = self._monotonic() + interval * random.random()
        acknowledged = True
        progressed = False

        while not self._stopped:
            raw = socket.recv(max(0.0, next_heartbeat - self._monotonic()))
            if raw is None:
                if not acknowledged:
                    # No ACK for a full interval: the connection is a zombie.
                    # Drop it so RESUME can replay whatever we missed.
                    log.warning("no heartbeat ack within %.0fs, reconnecting", interval)
                    socket.close(1002, "heartbeat ack timeout")
                    return progressed
                self._send(socket, OP_HEARTBEAT, self.sequence)
                acknowledged = False
                next_heartbeat = self._monotonic() + interval
                continue

            payload = _decode(raw)
            if payload is None:
                continue
            op = payload.get("op")
            if op == OP_DISPATCH:
                progressed = True
                if payload.get("s") is not None:
                    self.sequence = payload["s"]
                self._dispatch(payload.get("t") or "", payload.get("d") or {})
            elif op == OP_HEARTBEAT:
                self._send(socket, OP_HEARTBEAT, self.sequence)
                next_heartbeat = self._monotonic() + interval
            elif op == OP_HEARTBEAT_ACK:
                acknowledged = True
            elif op == OP_RECONNECT:
                log.info("gateway asked us to reconnect")
                return progressed
            elif op == OP_INVALID_SESSION:
                if not payload.get("d"):
                    log.info("session is not resumable, starting a fresh one")
                    self._reset_session()
                else:
                    log.info("session invalidated but resumable")
                self._sleep(1.0 + random.random() * 4.0)
                return progressed
            elif op == OP_HELLO:
                log.debug("ignoring a second HELLO")
            else:
                log.debug("ignoring opcode %s", op)
        return progressed

    def _await_hello(self, socket: ws.WebSocket, timeout: float = 30.0) -> float:
        """Read frames until HELLO arrives; return the heartbeat interval in seconds."""
        deadline = self._monotonic() + timeout
        while True:
            remaining = deadline - self._monotonic()
            if remaining <= 0:
                raise ws.WebSocketError("gateway did not send HELLO in time")
            raw = socket.recv(remaining)
            if raw is None:
                continue
            payload = _decode(raw)
            if payload and payload.get("op") == OP_HELLO:
                interval_ms = (payload.get("d") or {}).get("heartbeat_interval", 41250)
                return max(1.0, float(interval_ms) / 1000.0)

    def _dispatch(self, name: str, data: dict) -> None:
        if name == "READY":
            self.session_id = str(data.get("session_id") or "")
            self.resume_url = str(data.get("resume_gateway_url") or "")
            self.user_id = str((data.get("user") or {}).get("id") or "")
            user = data.get("user") or {}
            log.info(
                "connected as %s (%s), watching %d guild(s)",
                user.get("username", "?"), self.user_id, len(data.get("guilds") or []),
            )
        elif name == "RESUMED":
            log.info("session resumed")
        try:
            self.on_event(name, data)
        except Exception:  # noqa: BLE001 - a handler bug must not kill the connection
            log.exception("error handling %s event", name)

    def _reset_session(self) -> None:
        self.session_id = ""
        self.resume_url = ""
        self.sequence = None

    def _send(self, socket: ws.WebSocket, op: int, data) -> None:
        socket.send(json.dumps({"op": op, "d": data}))


def _decode(raw: str) -> dict | None:
    try:
        payload = json.loads(raw)
    except json.JSONDecodeError:
        log.warning("ignoring unparseable gateway frame")
        return None
    return payload if isinstance(payload, dict) else None


def fetch_gateway_url(token: str, *, timeout: float = 15.0) -> str:
    """Ask the REST API where to connect.

    Also the cheapest way to verify the token before opening a socket, so a bad
    one fails with a clear message instead of a close code. Falls back to the
    documented default URL if the call fails for any other reason.
    """
    request = urllib.request.Request(
        f"{API_BASE}/gateway/bot",
        headers={"Authorization": f"Bot {token}", "User-Agent": "DiscordBot (discord_capture, 0.1.0)"},
    )
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            data = json.loads(response.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        if exc.code == 401:
            raise FatalGatewayError(
                "Discord rejected the bot token (401). Copy a fresh token from "
                "https://discord.com/developers/applications > Bot > Reset Token."
            ) from exc
        log.warning("could not fetch the gateway url (HTTP %s), using the default", exc.code)
        return DEFAULT_GATEWAY
    except (urllib.error.URLError, OSError, json.JSONDecodeError) as exc:
        log.warning("could not fetch the gateway url (%s), using the default", exc)
        return DEFAULT_GATEWAY

    remaining = (data.get("session_start_limit") or {}).get("remaining")
    if isinstance(remaining, int) and remaining < 10:
        log.warning("only %d gateway session starts left today; avoid restart loops", remaining)
    return str(data.get("url") or DEFAULT_GATEWAY)

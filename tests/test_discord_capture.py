"""Offline tests for the Discord capture bot — no network, no bot token.

Run with: python -m unittest discover -s tests -v
"""

from __future__ import annotations

import io
import json
import os
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from discord_capture import cli, gateway, listener as listener_mod, ws  # noqa: E402
from discord_capture.config import (  # noqa: E402
    INTENT_DIRECT_MESSAGES,
    INTENT_MESSAGE_CONTENT,
    Config,
)
from discord_capture.models import DiscordMessage, parse_timestamp  # noqa: E402
from discord_capture.store import MessageStore  # noqa: E402

MESSAGE_PAYLOAD = {
    "id": "1200000000000000001",
    "channel_id": "900000000000000001",
    "guild_id": "800000000000000001",
    "content": "Lake Mead is up three feet this week",
    "timestamp": "2026-08-16T18:30:00.000000+00:00",
    "edited_timestamp": None,
    "type": 0,
    "author": {
        "id": "700000000000000001",
        "username": "riverwatcher",
        "global_name": "River Watcher",
        "bot": False,
    },
    "attachments": [{"id": "1"}],
    "embeds": [],
    "message_reference": {"message_id": "1100000000000000009"},
}

GUILD_CREATE = {
    "id": "800000000000000001",
    "name": "Hydrology Nerds",
    "channels": [
        {"id": "900000000000000001", "name": "general", "type": 0},
        {"id": "900000000000000002", "name": "random", "type": 0},
    ],
}


def make_message(**overrides) -> DiscordMessage:
    payload = dict(MESSAGE_PAYLOAD)
    payload.update({k: v for k, v in overrides.items() if k in payload})
    message = DiscordMessage.from_payload(payload, channel_name="general", guild_name="Hydrology Nerds")
    for key, value in overrides.items():
        if key not in payload:
            setattr(message, key, value)
    return message


# --------------------------------------------------------------------------
# models
# --------------------------------------------------------------------------


class ModelTests(unittest.TestCase):
    def test_from_payload_reads_text_and_metadata(self):
        message = DiscordMessage.from_payload(MESSAGE_PAYLOAD, channel_name="general", guild_name="Hydrology Nerds")
        self.assertEqual(message.id, "1200000000000000001")
        self.assertEqual(message.content, "Lake Mead is up three feet this week")
        self.assertEqual(message.channel_name, "general")
        self.assertEqual(message.guild_name, "Hydrology Nerds")
        self.assertEqual(message.author_name, "riverwatcher")
        self.assertEqual(message.author_display_name, "River Watcher")
        self.assertFalse(message.author_is_bot)
        self.assertEqual(message.reply_to_id, "1100000000000000009")
        self.assertEqual(message.attachment_count, 1)
        self.assertEqual(message.created_at, datetime(2026, 8, 16, 18, 30, tzinfo=timezone.utc))
        self.assertIsNone(message.edited_at)

    def test_author_display_name_falls_back_to_username(self):
        payload = dict(MESSAGE_PAYLOAD, author={"id": "1", "username": "plainuser"})
        self.assertEqual(DiscordMessage.from_payload(payload).author_display_name, "plainuser")

    def test_timestamps_accept_z_suffix_and_bad_input(self):
        self.assertEqual(
            parse_timestamp("2026-08-16T18:30:00Z"),
            datetime(2026, 8, 16, 18, 30, tzinfo=timezone.utc),
        )
        self.assertIsNone(parse_timestamp("not a date"))
        self.assertIsNone(parse_timestamp(None))

    def test_jump_url_and_where(self):
        message = make_message()
        self.assertEqual(
            message.jump_url,
            "https://discord.com/channels/800000000000000001/900000000000000001/1200000000000000001",
        )
        self.assertEqual(message.where, "Hydrology Nerds #general")

    def test_row_roundtrip(self):
        original = make_message()
        restored = DiscordMessage.from_row(original.to_row())
        self.assertEqual(restored.content, original.content)
        self.assertEqual(restored.created_at, original.created_at)
        self.assertEqual(restored.author_is_bot, original.author_is_bot)
        self.assertEqual(restored.attachment_count, original.attachment_count)


# --------------------------------------------------------------------------
# config
# --------------------------------------------------------------------------


class ConfigTests(unittest.TestCase):
    def test_intents_include_message_content(self):
        config = Config()
        self.assertTrue(config.intents & INTENT_MESSAGE_CONTENT)
        self.assertFalse(config.intents & INTENT_DIRECT_MESSAGES)
        config.include_dms = True
        self.assertTrue(config.intents & INTENT_DIRECT_MESSAGES)

    def test_from_env_parses_id_lists(self):
        env = {
            "DISCORD_BOT_TOKEN": "token-123",
            "DISCORD_CHANNEL_IDS": "111, 222;333",
            "DISCORD_GUILD_IDS": "800",
            "DISCORD_DB_PATH": "/tmp/x.db",
        }
        with mock.patch.dict(os.environ, env, clear=False):
            config = Config.from_env()
        self.assertEqual(config.token, "token-123")
        self.assertEqual(config.channels, ["111", "222", "333"])
        self.assertEqual(config.guilds, ["800"])
        self.assertEqual(config.db_path, "/tmp/x.db")
        self.assertEqual(config.missing_settings(), [])

    def test_missing_token_is_reported(self):
        self.assertEqual(Config().missing_settings(), ["DISCORD_BOT_TOKEN"])

    def test_filters(self):
        message = make_message()
        self.assertTrue(Config().wants(message))
        self.assertFalse(Config(channels=["999"]).wants(message))
        self.assertTrue(Config(channels=[message.channel_id]).wants(message))
        self.assertFalse(Config(guilds=["999"]).wants(message))

        bot_message = make_message(author={"id": "7", "username": "webhook", "bot": True})
        self.assertTrue(Config().wants(bot_message))
        self.assertFalse(Config(capture_bots=False).wants(bot_message))

        empty = make_message(content="   ")
        self.assertFalse(Config().wants(empty))
        self.assertTrue(Config(capture_empty=True).wants(empty))


# --------------------------------------------------------------------------
# store
# --------------------------------------------------------------------------


class StoreTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.store = MessageStore(Path(self.tmp.name) / "archive.db")
        self.addCleanup(self.store.close)

    def test_save_is_idempotent_on_message_id(self):
        message = make_message()
        self.assertTrue(self.store.save(message))
        self.assertFalse(self.store.save(message))
        self.assertEqual(self.store.count(), 1)

    def test_resaving_applies_an_edit(self):
        message = make_message()
        self.store.save(message)
        edited = make_message(content="Lake Mead is up four feet, corrected")
        edited.edited_at = datetime(2026, 8, 16, 19, 0, tzinfo=timezone.utc)
        self.store.save(edited)
        stored = self.store.get(message.id)
        self.assertEqual(stored.content, "Lake Mead is up four feet, corrected")
        self.assertEqual(stored.edited_at, datetime(2026, 8, 16, 19, 0, tzinfo=timezone.utc))
        self.assertEqual(self.store.count(), 1)

    def test_later_events_fill_in_missing_channel_names(self):
        nameless = make_message()
        nameless.channel_name = ""
        nameless.guild_name = ""
        self.store.save(nameless)
        self.store.save(make_message())
        stored = self.store.get(nameless.id)
        self.assertEqual(stored.channel_name, "general")
        self.assertEqual(stored.guild_name, "Hydrology Nerds")

    def test_save_requires_an_id(self):
        with self.assertRaises(ValueError):
            self.store.save(make_message(id=""))

    def test_mark_deleted_keeps_the_text(self):
        message = make_message()
        self.store.save(message)
        self.assertTrue(self.store.mark_deleted(message.id))
        self.assertFalse(self.store.mark_deleted("does-not-exist"))
        stored = self.store.get(message.id)
        self.assertTrue(stored.deleted)
        self.assertEqual(stored.content, message.content)
        self.assertEqual(self.store.count(include_deleted=False), 0)

    def test_iter_messages_filters(self):
        old = make_message(id="1", content="old news")
        old.created_at = datetime(2026, 8, 1, tzinfo=timezone.utc)
        new = make_message(id="2", content="fresh runoff numbers")
        new.created_at = datetime(2026, 8, 15, tzinfo=timezone.utc)
        other_channel = make_message(id="3", content="off topic", channel_id="900000000000000002")
        other_channel.created_at = datetime(2026, 8, 16, tzinfo=timezone.utc)
        self.assertEqual(self.store.save_many([new, old, other_channel]), 3)

        ids = [m.id for m in self.store.iter_messages()]
        self.assertEqual(ids, ["1", "2", "3"], "oldest first")

        since = datetime(2026, 8, 10, tzinfo=timezone.utc)
        self.assertEqual([m.id for m in self.store.iter_messages(since=since)], ["2", "3"])
        self.assertEqual([m.id for m in self.store.iter_messages(until=since)], ["1"])
        self.assertEqual([m.id for m in self.store.iter_messages(channels=["900000000000000002"])], ["3"])
        self.assertEqual([m.id for m in self.store.iter_messages(contains="runoff")], ["2"])
        self.assertEqual([m.id for m in self.store.iter_messages(limit=1)], ["1"])

        self.store.mark_deleted("2")
        self.assertEqual([m.id for m in self.store.iter_messages(include_deleted=False)], ["1", "3"])

    def test_export_jsonl_and_csv(self):
        self.store.save(make_message())
        buffer = io.StringIO()
        self.assertEqual(self.store.export_jsonl(buffer), 1)
        row = json.loads(buffer.getvalue().strip())
        self.assertEqual(row["content"], "Lake Mead is up three feet this week")
        self.assertEqual(row["created_at"], "2026-08-16T18:30:00+00:00")
        self.assertIn("jump_url", row)

        buffer = io.StringIO()
        self.assertEqual(self.store.export_csv(buffer), 1)
        lines = buffer.getvalue().strip().split("\n")
        self.assertTrue(lines[0].startswith("id,channel_id,channel_name"))
        self.assertIn("Lake Mead is up three feet this week", lines[1])

    def test_export_to_file_and_unknown_format(self):
        self.store.save(make_message())
        target = Path(self.tmp.name) / "out" / "messages.jsonl"
        self.assertEqual(self.store.export(target, fmt="jsonl"), 1)
        self.assertEqual(len(target.read_text(encoding="utf-8").strip().split("\n")), 1)
        with self.assertRaises(ValueError):
            self.store.export(target, fmt="parquet")

    def test_stats(self):
        self.store.save(make_message())
        self.store.save(make_message(id="9", content="another", channel_id="900000000000000002"))
        self.store.mark_deleted("9")
        stats = self.store.stats()
        self.assertEqual(stats["messages"], 2)
        self.assertEqual(stats["deleted"], 1)
        self.assertEqual(len(stats["channels"]), 2)
        self.assertIn("Archive:", cli.format_stats(stats))

    def test_meta_roundtrip(self):
        self.assertEqual(self.store.get_meta("last_started_at", "never"), "never")
        self.store.set_meta("last_started_at", "2026-08-16T00:00:00+00:00")
        self.store.set_meta("last_started_at", "2026-08-17T00:00:00+00:00")
        self.assertEqual(self.store.get_meta("last_started_at"), "2026-08-17T00:00:00+00:00")


# --------------------------------------------------------------------------
# websocket framing
# --------------------------------------------------------------------------


class FakeTransport:
    """Stands in for a socket: replays canned bytes, records what was sent."""

    def __init__(self, chunks: list[bytes]) -> None:
        self.chunks = list(chunks)
        self.sent = bytearray()
        self.closed = False

    def settimeout(self, timeout):
        pass

    def recv(self, size):
        if not self.chunks:
            import socket as _socket

            raise _socket.timeout()
        return self.chunks.pop(0)

    def sendall(self, data):
        self.sent += data

    def close(self):
        self.closed = True


def server_frame(opcode: int, payload: bytes, *, fin: bool = True) -> bytes:
    """A server->client frame, which RFC 6455 says must be unmasked."""
    return ws.encode_frame(opcode, payload, mask=b"", fin=fin)


class WebSocketFramingTests(unittest.TestCase):
    def test_encode_parse_roundtrip_across_length_boundaries(self):
        for size in (0, 5, 125, 126, 200, 65535, 65536):
            payload = b"x" * size
            frame, consumed = ws.parse_frame(ws.encode_frame(ws.OP_TEXT, payload))
            self.assertEqual(frame.payload, payload, f"size {size}")
            self.assertEqual(frame.opcode, ws.OP_TEXT)
            self.assertTrue(frame.fin)
            self.assertGreater(consumed, size)

    def test_client_frames_are_masked(self):
        encoded = ws.encode_frame(ws.OP_TEXT, b"hello")
        self.assertTrue(encoded[1] & 0x80, "the mask bit must be set")
        self.assertNotIn(b"hello", encoded)
        self.assertEqual(ws.parse_frame(encoded)[0].payload, b"hello")

    def test_parse_frame_needs_a_complete_frame(self):
        encoded = ws.encode_frame(ws.OP_TEXT, b"hello world")
        self.assertIsNone(ws.parse_frame(encoded[:1]))
        self.assertIsNone(ws.parse_frame(encoded[:6]))
        self.assertIsNotNone(ws.parse_frame(encoded))

    def test_oversized_length_is_rejected(self):
        header = bytes([0x81, 127]) + (ws.MAX_PAYLOAD + 1).to_bytes(8, "big")
        with self.assertRaises(ws.WebSocketError):
            ws.parse_frame(header)

    def test_recv_reassembles_fragments_and_split_reads(self):
        frames = server_frame(ws.OP_TEXT, b"Lake ", fin=False) + server_frame(ws.OP_CONTINUATION, b"Mead")
        # Deliver the bytes in awkward chunks to exercise the buffering.
        transport = FakeTransport([frames[:3], frames[3:9], frames[9:]])
        socket = ws.WebSocket(transport)
        self.assertEqual(socket.recv(1.0), "Lake Mead")

    def test_recv_answers_ping_with_pong(self):
        transport = FakeTransport([server_frame(ws.OP_PING, b"ka") + server_frame(ws.OP_TEXT, b"hi")])
        socket = ws.WebSocket(transport)
        self.assertEqual(socket.recv(1.0), "hi")
        pong, _ = ws.parse_frame(bytes(transport.sent))
        self.assertEqual(pong.opcode, ws.OP_PONG)
        self.assertEqual(pong.payload, b"ka")

    def test_recv_returns_none_on_timeout(self):
        socket = ws.WebSocket(FakeTransport([]))
        self.assertIsNone(socket.recv(0.01))

    def test_close_frame_raises_with_the_code(self):
        payload = (4014).to_bytes(2, "big") + b"disallowed intents"
        socket = ws.WebSocket(FakeTransport([server_frame(ws.OP_CLOSE, payload)]))
        with self.assertRaises(ws.WebSocketClosed) as caught:
            socket.recv(1.0)
        self.assertEqual(caught.exception.code, 4014)
        self.assertEqual(caught.exception.reason, "disallowed intents")

    def test_peer_hangup_raises(self):
        socket = ws.WebSocket(FakeTransport([b""]))
        with self.assertRaises(ws.WebSocketClosed) as caught:
            socket.recv(1.0)
        self.assertEqual(caught.exception.code, 1006)

    def test_send_masks_and_writes(self):
        transport = FakeTransport([])
        ws.WebSocket(transport).send("ping")
        frame, _ = ws.parse_frame(bytes(transport.sent))
        self.assertEqual(frame.payload, b"ping")

    def test_handshake_validation(self):
        import base64
        import hashlib

        key = "dGhlIHNhbXBsZSBub25jZQ=="
        accept = base64.b64encode(
            hashlib.sha1((key + ws._HANDSHAKE_GUID).encode("ascii")).digest()
        ).decode("ascii")
        good = (
            "HTTP/1.1 101 Switching Protocols\r\nUpgrade: websocket\r\n"
            f"Connection: Upgrade\r\nSec-WebSocket-Accept: {accept}"
        )
        ws._check_handshake(good, key)  # does not raise
        with self.assertRaises(ws.WebSocketError):
            ws._check_handshake("HTTP/1.1 401 Unauthorized\r\n", key)
        with self.assertRaises(ws.WebSocketError):
            ws._check_handshake(good.replace(accept, "wrong"), key)
        with self.assertRaises(ws.WebSocketError):
            ws._check_handshake(good.replace("Upgrade: websocket", "Upgrade: h2c"), key)


# --------------------------------------------------------------------------
# gateway protocol
# --------------------------------------------------------------------------


class ScriptedSocket:
    """A gateway connection driven by a canned list of events.

    Each entry is a payload dict to deliver, None to simulate the recv timeout
    that makes a heartbeat due, or an exception to raise.
    """

    def __init__(self, script: list) -> None:
        self.script = list(script)
        self.sent: list[dict] = []
        self.closed = False
        self.close_code = None

    def recv(self, timeout):
        if not self.script:
            raise ws.WebSocketClosed(1000, "script exhausted")
        item = self.script.pop(0)
        if isinstance(item, BaseException):
            raise item
        if item is RAW_GARBAGE:
            return "{not json"
        return None if item is None else json.dumps(item)

    def send(self, message):
        self.sent.append(json.loads(message))

    def close(self, code=1000, reason=""):
        self.closed = True
        self.close_code = code

    def ops(self, op: int) -> list[dict]:
        return [frame for frame in self.sent if frame["op"] == op]


HELLO = {"op": gateway.OP_HELLO, "d": {"heartbeat_interval": 41250}}
READY = {
    "op": gateway.OP_DISPATCH,
    "s": 1,
    "t": "READY",
    "d": {
        "session_id": "sess-abc",
        "resume_gateway_url": "wss://resume.example",
        "user": {"id": "600000000000000001", "username": "capture-bot"},
        "guilds": [{"id": "800000000000000001"}],
    },
}
MESSAGE_CREATE = {"op": gateway.OP_DISPATCH, "s": 2, "t": "MESSAGE_CREATE", "d": MESSAGE_PAYLOAD}
RAW_GARBAGE = object()  # a frame the gateway loop must skip without dying


class GatewayTests(unittest.TestCase):
    def run_client(self, script, *, events=None, **kwargs):
        socket = ScriptedSocket(script)
        recorded = events if events is not None else []
        client = gateway.GatewayClient(
            "token-123",
            33281,
            lambda name, data: recorded.append((name, data)),
            connect=lambda url: socket,
            sleep=lambda seconds: None,
            **kwargs,
        )
        client.run(max_reconnects=0)
        return client, socket, recorded

    def test_identify_then_dispatch(self):
        events = []
        client, socket, _ = self.run_client([HELLO, READY, MESSAGE_CREATE], events=events)
        identify = socket.ops(gateway.OP_IDENTIFY)
        self.assertEqual(len(identify), 1)
        self.assertEqual(identify[0]["d"]["token"], "token-123")
        self.assertEqual(identify[0]["d"]["intents"], 33281)
        self.assertEqual([name for name, _ in events], ["READY", "MESSAGE_CREATE"])
        self.assertEqual(client.session_id, "sess-abc")
        self.assertEqual(client.user_id, "600000000000000001")
        self.assertEqual(client.sequence, 2)

    def test_heartbeat_carries_the_sequence_and_needs_an_ack(self):
        _, socket, _ = self.run_client([HELLO, READY, None, {"op": gateway.OP_HEARTBEAT_ACK}, None])
        beats = socket.ops(gateway.OP_HEARTBEAT)
        self.assertEqual(len(beats), 2)
        self.assertEqual(beats[0]["d"], 1, "heartbeat sends the last sequence number")

    def test_unacknowledged_heartbeat_drops_the_connection(self):
        # Two timeouts with no ACK in between: the second must close the socket.
        _, socket, _ = self.run_client([HELLO, READY, None, None, MESSAGE_CREATE])
        self.assertTrue(socket.closed)
        self.assertEqual(len(socket.ops(gateway.OP_HEARTBEAT)), 1)

    def test_server_requested_heartbeat_is_answered_immediately(self):
        _, socket, _ = self.run_client([HELLO, READY, {"op": gateway.OP_HEARTBEAT}])
        self.assertEqual(len(socket.ops(gateway.OP_HEARTBEAT)), 1)

    def test_resume_after_a_dropped_connection(self):
        first = ScriptedSocket([HELLO, READY, MESSAGE_CREATE, ws.WebSocketClosed(1006, "dropped")])
        second = ScriptedSocket([HELLO, {"op": gateway.OP_DISPATCH, "s": 3, "t": "RESUMED", "d": {}}])
        sockets = [first, second]
        urls = []

        def connect(url):
            urls.append(url)
            return sockets.pop(0)

        client = gateway.GatewayClient(
            "token-123", 33281, lambda name, data: None, connect=connect, sleep=lambda s: None
        )
        client.run(max_reconnects=1)

        resume = second.ops(gateway.OP_RESUME)
        self.assertEqual(len(resume), 1)
        self.assertEqual(resume[0]["d"], {"token": "token-123", "session_id": "sess-abc", "seq": 2})
        self.assertEqual(second.ops(gateway.OP_IDENTIFY), [], "a resume must not re-identify")
        self.assertEqual(len(urls), 2, "max_reconnects=1 allows exactly one reconnect")
        self.assertTrue(urls[1].startswith("wss://resume.example"), urls)

    def test_invalid_session_that_is_not_resumable_starts_fresh(self):
        first = ScriptedSocket([HELLO, READY, {"op": gateway.OP_INVALID_SESSION, "d": False}])
        second = ScriptedSocket([HELLO, READY])
        sockets = [first, second]
        client = gateway.GatewayClient(
            "token-123", 33281, lambda name, data: None,
            connect=lambda url: sockets.pop(0), sleep=lambda s: None,
        )
        client.run(max_reconnects=1)
        self.assertEqual(len(second.ops(gateway.OP_IDENTIFY)), 1)
        self.assertEqual(second.ops(gateway.OP_RESUME), [])

    def test_reconnect_opcode_keeps_the_session_for_a_resume(self):
        first = ScriptedSocket([HELLO, READY, {"op": gateway.OP_RECONNECT}])
        second = ScriptedSocket([HELLO])
        sockets = [first, second]
        client = gateway.GatewayClient(
            "token-123", 33281, lambda name, data: None,
            connect=lambda url: sockets.pop(0), sleep=lambda s: None,
        )
        client.run(max_reconnects=1)
        self.assertEqual(len(second.ops(gateway.OP_RESUME)), 1)

    def test_fatal_close_codes_do_not_reconnect(self):
        for code in (4004, 4014):
            with self.subTest(code=code):
                socket = ScriptedSocket([HELLO, READY, ws.WebSocketClosed(code, "nope")])
                client = gateway.GatewayClient(
                    "token-123", 33281, lambda name, data: None,
                    connect=lambda url: socket, sleep=lambda s: None,
                )
                with self.assertRaises(gateway.FatalGatewayError):
                    client.run()

    def test_a_handler_exception_does_not_kill_the_session(self):
        def explode(name, data):
            raise RuntimeError("handler bug")

        socket = ScriptedSocket([HELLO, READY, MESSAGE_CREATE])
        client = gateway.GatewayClient(
            "token-123", 33281, explode, connect=lambda url: socket, sleep=lambda s: None
        )
        with self.assertLogs("discord_capture.gateway", level="ERROR"):
            client.run(max_reconnects=0)
        self.assertEqual(client.sequence, 2)

    def test_unparseable_frames_are_ignored(self):
        events = []
        client, _, _ = self.run_client([HELLO, READY, RAW_GARBAGE, MESSAGE_CREATE], events=events)
        self.assertEqual([name for name, _ in events], ["READY", "MESSAGE_CREATE"])

    def test_stop_ends_the_loop(self):
        socket = ScriptedSocket([HELLO, READY] + [MESSAGE_CREATE] * 50)
        client = gateway.GatewayClient(
            "token-123", 33281, lambda name, data: None,
            connect=lambda url: socket, sleep=lambda s: None,
        )
        client.on_event = lambda name, data: client.stop() if name == "MESSAGE_CREATE" else None
        client.run()
        self.assertTrue(client.stopped)
        self.assertGreater(len(socket.script), 40, "the loop stopped promptly")

    def test_backoff_is_bounded(self):
        client = gateway.GatewayClient("t", 1, lambda n, d: None)
        for attempt in range(1, 12):
            self.assertLessEqual(client._backoff(attempt), gateway.MAX_BACKOFF)
            self.assertGreater(client._backoff(attempt), 0)


class GatewayUrlTests(unittest.TestCase):
    def test_bad_token_is_fatal(self):
        import urllib.error

        error = urllib.error.HTTPError("url", 401, "Unauthorized", {}, None)
        with mock.patch("urllib.request.urlopen", side_effect=error):
            with self.assertRaises(gateway.FatalGatewayError):
                gateway.fetch_gateway_url("bad-token")

    def test_network_failure_falls_back_to_the_default_url(self):
        import urllib.error

        with mock.patch("urllib.request.urlopen", side_effect=urllib.error.URLError("offline")):
            self.assertEqual(gateway.fetch_gateway_url("token"), gateway.DEFAULT_GATEWAY)


# --------------------------------------------------------------------------
# listener
# --------------------------------------------------------------------------


class ListenerTests(unittest.TestCase):
    def setUp(self):
        self.store = MessageStore(":memory:")
        self.addCleanup(self.store.close)

    def make(self, config: Config | None = None) -> listener_mod.Listener:
        client = gateway.GatewayClient("t", 1, lambda n, d: None, sleep=lambda s: None)
        listener = listener_mod.Listener(config or Config(), self.store, client=client)
        listener.handle("READY", READY["d"])
        listener.handle("GUILD_CREATE", GUILD_CREATE)
        return listener

    def test_captures_a_message_with_resolved_names(self):
        listener = self.make()
        listener.handle("MESSAGE_CREATE", MESSAGE_PAYLOAD)
        stored = self.store.get(MESSAGE_PAYLOAD["id"])
        self.assertEqual(stored.content, "Lake Mead is up three feet this week")
        self.assertEqual(stored.channel_name, "general")
        self.assertEqual(stored.guild_name, "Hydrology Nerds")
        self.assertEqual(listener.stats.captured, 1)

    def test_redelivered_message_is_not_double_counted(self):
        listener = self.make()
        listener.handle("MESSAGE_CREATE", MESSAGE_PAYLOAD)
        listener.handle("MESSAGE_CREATE", MESSAGE_PAYLOAD)
        self.assertEqual(self.store.count(), 1)
        self.assertEqual(listener.stats.captured, 1)
        self.assertEqual(listener.stats.updated, 1)

    def test_edit_updates_the_stored_text(self):
        listener = self.make()
        listener.handle("MESSAGE_CREATE", MESSAGE_PAYLOAD)
        edit = dict(MESSAGE_PAYLOAD, content="corrected: four feet", edited_timestamp="2026-08-16T19:00:00Z")
        listener.handle("MESSAGE_UPDATE", edit)
        stored = self.store.get(MESSAGE_PAYLOAD["id"])
        self.assertEqual(stored.content, "corrected: four feet")
        self.assertEqual(stored.edited_at, datetime(2026, 8, 16, 19, 0, tzinfo=timezone.utc))

    def test_edit_that_empties_a_known_message_is_still_recorded(self):
        listener = self.make()
        listener.handle("MESSAGE_CREATE", MESSAGE_PAYLOAD)
        listener.handle("MESSAGE_UPDATE", dict(MESSAGE_PAYLOAD, content=""))
        self.assertEqual(self.store.get(MESSAGE_PAYLOAD["id"]).content, "")

    def test_delete_flags_the_message_but_keeps_it(self):
        listener = self.make()
        listener.handle("MESSAGE_CREATE", MESSAGE_PAYLOAD)
        listener.handle("MESSAGE_DELETE", {"id": MESSAGE_PAYLOAD["id"]})
        stored = self.store.get(MESSAGE_PAYLOAD["id"])
        self.assertTrue(stored.deleted)
        self.assertEqual(stored.content, "Lake Mead is up three feet this week")
        self.assertEqual(listener.stats.deleted, 1)

    def test_bulk_delete(self):
        listener = self.make()
        listener.handle("MESSAGE_CREATE", MESSAGE_PAYLOAD)
        listener.handle("MESSAGE_DELETE_BULK", {"ids": [MESSAGE_PAYLOAD["id"], "unknown"]})
        self.assertTrue(self.store.get(MESSAGE_PAYLOAD["id"]).deleted)
        self.assertEqual(listener.stats.deleted, 1)

    def test_channel_filter_skips_other_channels(self):
        listener = self.make(Config(channels=["900000000000000002"]))
        listener.handle("MESSAGE_CREATE", MESSAGE_PAYLOAD)
        self.assertEqual(self.store.count(), 0)
        self.assertEqual(listener.stats.skipped, 1)

    def test_the_bots_own_messages_are_never_stored(self):
        listener = self.make()
        own = dict(MESSAGE_PAYLOAD, id="999", author={"id": "600000000000000001", "username": "capture-bot", "bot": True})
        listener.handle("MESSAGE_CREATE", own)
        self.assertEqual(self.store.count(), 0)

    def test_channel_created_after_connect_is_learned(self):
        listener = self.make()
        listener.handle("CHANNEL_CREATE", {"id": "900000000000000009", "name": "new-channel", "guild_id": "800000000000000001"})
        payload = dict(MESSAGE_PAYLOAD, id="1201", channel_id="900000000000000009")
        payload.pop("guild_id")
        listener.handle("MESSAGE_CREATE", payload)
        stored = self.store.get("1201")
        self.assertEqual(stored.channel_name, "new-channel")
        self.assertEqual(stored.guild_id, "800000000000000001", "guild inferred from the channel registry")

    def test_unknown_channel_is_still_captured(self):
        listener = self.make()
        payload = dict(MESSAGE_PAYLOAD, id="1202", channel_id="900000000000009999")
        listener.handle("MESSAGE_CREATE", payload)
        self.assertEqual(self.store.get("1202").channel_name, "")

    def test_malformed_payload_is_ignored(self):
        listener = self.make()
        listener.handle("MESSAGE_CREATE", {"content": "no ids here"})
        self.assertEqual(self.store.count(), 0)

    def test_stats_summary(self):
        listener = self.make()
        listener.handle("MESSAGE_CREATE", MESSAGE_PAYLOAD)
        self.assertIn("1 captured", listener.stats.summary())


# --------------------------------------------------------------------------
# cli
# --------------------------------------------------------------------------


class CliTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.db = str(Path(self.tmp.name) / "archive.db")
        with MessageStore(self.db) as store:
            store.save(make_message())
        self.env = mock.patch.dict(os.environ, {"DISCORD_BOT_TOKEN": "", "DISCORD_CHANNEL_IDS": "", "DISCORD_GUILD_IDS": ""})
        self.env.start()
        self.addCleanup(self.env.stop)

    def test_parse_when_accepts_dates_and_offsets(self):
        now = datetime(2026, 8, 16, 12, 0, tzinfo=timezone.utc)
        self.assertEqual(cli.parse_when("7d", now=now), now - timedelta(days=7))
        self.assertEqual(cli.parse_when("24h", now=now), now - timedelta(hours=24))
        self.assertEqual(cli.parse_when("2w", now=now), now - timedelta(weeks=2))
        self.assertEqual(cli.parse_when("2026-08-01"), datetime(2026, 8, 1, tzinfo=timezone.utc))
        with self.assertRaises(Exception):
            cli.parse_when("last tuesday")

    def test_export_writes_jsonl(self):
        out = str(Path(self.tmp.name) / "out.jsonl")
        with mock.patch("sys.stderr", new=io.StringIO()):
            self.assertEqual(cli.main(["--db", self.db, "--export", out]), 0)
        rows = [json.loads(line) for line in Path(out).read_text(encoding="utf-8").splitlines()]
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["author_name"], "riverwatcher")

    def test_export_respects_filters(self):
        out = str(Path(self.tmp.name) / "out.csv")
        with mock.patch("sys.stderr", new=io.StringIO()):
            code = cli.main(["--db", self.db, "--export", out, "--format", "csv", "--contains", "nothing matches"])
        self.assertEqual(code, 0)
        self.assertEqual(len(Path(out).read_text(encoding="utf-8").strip().split("\n")), 1, "header only")

    def test_stats_prints_a_summary(self):
        out = io.StringIO()
        with mock.patch("sys.stdout", new=out):
            self.assertEqual(cli.main(["--db", self.db, "--stats"]), 0)
        self.assertIn("Messages: 1", out.getvalue())
        self.assertIn("#general", out.getvalue())

    def test_listening_without_a_token_fails_clearly(self):
        err = io.StringIO()
        with mock.patch("sys.stderr", new=err):
            self.assertEqual(cli.main(["--db", self.db]), 2)
        self.assertIn("DISCORD_BOT_TOKEN", err.getvalue())

    def test_flags_reach_the_config(self):
        captured = {}

        def fake_listen(config, store):
            captured["config"] = config
            return 0

        with mock.patch.dict(os.environ, {"DISCORD_BOT_TOKEN": "token-123"}), \
             mock.patch.object(cli, "listen", fake_listen):
            code = cli.main(["--db", self.db, "-c", "111", "-g", "800", "--no-bots", "--dms", "--max-reconnects", "3"])
        self.assertEqual(code, 0)
        config = captured["config"]
        self.assertEqual(config.channels, ["111"])
        self.assertEqual(config.guilds, ["800"])
        self.assertFalse(config.capture_bots)
        self.assertTrue(config.include_dms)
        self.assertEqual(config.max_reconnects, 3)

    def test_fatal_gateway_error_exits_nonzero(self):
        class Boom:
            stats = listener_mod.CaptureStats()

            def run(self):
                raise gateway.FatalGatewayError("bad token")

            def stop(self):
                pass

        err = io.StringIO()
        with mock.patch.object(listener_mod, "build", lambda config, store: Boom()), \
             mock.patch("sys.stderr", new=err), \
             MessageStore(self.db) as store:
            self.assertEqual(cli.listen(Config(token="t"), store), 1)
        self.assertIn("bad token", err.getvalue())


if __name__ == "__main__":  # pragma: no cover
    unittest.main()

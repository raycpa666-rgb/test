"""Turn gateway events into stored messages.

Message payloads carry ids, not names, so guild and channel names are learned
from GUILD_CREATE / CHANNEL_CREATE (which the gateway sends on connect) and
kept in a small registry. A message from a channel we haven't been told about
is still captured — just with an empty `channel_name`.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from datetime import datetime, timezone

from .config import Config
from .gateway import GatewayClient, fetch_gateway_url
from .models import DiscordMessage
from .store import MessageStore

log = logging.getLogger(__name__)

# Text preview length when echoing a captured message to the log.
PREVIEW = 90


@dataclass
class CaptureStats:
    captured: int = 0
    updated: int = 0
    deleted: int = 0
    skipped: int = 0
    started_at: datetime = field(default_factory=lambda: datetime.now(timezone.utc))

    def summary(self) -> str:
        return (
            f"{self.captured} captured, {self.updated} edited, "
            f"{self.deleted} deleted, {self.skipped} skipped by filters"
        )


class Listener:
    """Wires a `GatewayClient` to a `MessageStore` under a `Config`."""

    def __init__(self, config: Config, store: MessageStore, *, client: GatewayClient | None = None) -> None:
        self.config = config
        self.store = store
        self.stats = CaptureStats()
        self.bot_user_id = ""
        self.channel_names: dict[str, str] = {}
        self.guild_names: dict[str, str] = {}
        self.channel_guilds: dict[str, str] = {}
        self.client = client or GatewayClient(config.token, config.intents, self.handle)
        if client is not None:
            # An injected client (tests, custom transport) still needs our handler.
            self.client.on_event = self.handle

    # --- events ---

    def handle(self, name: str, data: dict) -> None:
        if name in ("READY", "GUILD_CREATE", "CHANNEL_CREATE", "CHANNEL_UPDATE", "THREAD_CREATE"):
            self._learn_names(name, data)
        if name in ("MESSAGE_CREATE", "MESSAGE_UPDATE"):
            self._on_message(name, data)
        elif name == "MESSAGE_DELETE":
            self._on_delete(data)
        elif name == "MESSAGE_DELETE_BULK":
            for message_id in data.get("ids") or []:
                self._on_delete({"id": message_id})

    def _learn_names(self, name: str, data: dict) -> None:
        if name == "READY":
            # Remembered so we never archive our own messages.
            self.bot_user_id = str((data.get("user") or {}).get("id") or "")
        elif name == "GUILD_CREATE":
            guild_id = str(data.get("id") or "")
            if guild_id:
                self.guild_names[guild_id] = str(data.get("name") or "")
            for channel in (data.get("channels") or []) + (data.get("threads") or []):
                self._remember_channel(channel, guild_id)
        elif name in ("CHANNEL_CREATE", "CHANNEL_UPDATE", "THREAD_CREATE"):
            self._remember_channel(data, str(data.get("guild_id") or ""))

    def _remember_channel(self, channel: dict, guild_id: str) -> None:
        channel_id = str(channel.get("id") or "")
        if not channel_id:
            return
        if channel.get("name"):
            self.channel_names[channel_id] = str(channel["name"])
        if guild_id:
            self.channel_guilds[channel_id] = guild_id

    def _on_message(self, event: str, data: dict) -> None:
        channel_id = str(data.get("channel_id") or "")
        guild_id = str(data.get("guild_id") or "") or self.channel_guilds.get(channel_id, "")
        message = DiscordMessage.from_payload(
            data,
            channel_name=self.channel_names.get(channel_id, ""),
            guild_name=self.guild_names.get(guild_id, ""),
        )
        if not message.id or not message.channel_id:
            return
        message.guild_id = message.guild_id or guild_id

        # Our own messages are never captured — they'd only echo the bot back.
        own_id = self.bot_user_id or self.client.user_id
        if message.author_id and message.author_id == own_id:
            return
        # A MESSAGE_UPDATE for a message we already hold is always worth applying,
        # even if a filter (e.g. --no-empty) would reject the edited payload.
        known = event == "MESSAGE_UPDATE" and self.store.get(message.id) is not None
        if not known and not self.config.wants(message):
            self.stats.skipped += 1
            return

        is_new = self.store.save(message)
        if is_new:
            self.stats.captured += 1
        else:
            self.stats.updated += 1
        log.info(
            "%s %s <%s> %s",
            "captured" if is_new else "edited",
            message.where,
            message.author_display_name or message.author_name or message.author_id,
            _preview(message.content),
        )

    def _on_delete(self, data: dict) -> None:
        message_id = str(data.get("id") or "")
        if message_id and self.store.mark_deleted(message_id):
            self.stats.deleted += 1
            log.info("message %s was deleted in Discord (kept in the archive)", message_id)

    # --- running ---

    def run(self) -> CaptureStats:
        """Listen until stopped (Ctrl-C) or the reconnect budget runs out."""
        self.store.set_meta("last_started_at", datetime.now(timezone.utc).isoformat())
        try:
            self.client.run(max_reconnects=self.config.max_reconnects)
        finally:
            self.store.set_meta("last_stopped_at", datetime.now(timezone.utc).isoformat())
        return self.stats

    def stop(self) -> None:
        self.client.stop()


def build(config: Config, store: MessageStore) -> Listener:
    """Create a Listener with the gateway URL resolved from the REST API."""
    return Listener(
        config,
        store,
        client=GatewayClient(
            config.token,
            config.intents,
            lambda name, data: None,  # replaced by Listener.__init__
            base_url=fetch_gateway_url(config.token),
        ),
    )


def _preview(text: str) -> str:
    flat = " ".join(text.split())
    if not flat:
        return "(no text)"
    return flat if len(flat) <= PREVIEW else flat[: PREVIEW - 1] + "…"

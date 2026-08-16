"""Configuration, sourced from CLI flags and environment variables."""

from __future__ import annotations

import os
from dataclasses import dataclass, field

DEFAULT_DB_PATH = "discord_capture.db"

# Gateway intent bits (https://discord.com/developers/docs/topics/gateway#gateway-intents).
INTENT_GUILDS = 1 << 0            # channel/guild names, so messages aren't just numeric ids
INTENT_GUILD_MESSAGES = 1 << 9
INTENT_DIRECT_MESSAGES = 1 << 12
INTENT_MESSAGE_CONTENT = 1 << 15  # privileged: must be enabled in the Developer Portal


def _env_list(name: str) -> list[str]:
    raw = os.environ.get(name, "").replace(";", ",").replace(" ", ",")
    return [item.strip() for item in raw.split(",") if item.strip()]


@dataclass
class Config:
    # --- connection ---
    token: str = ""
    include_dms: bool = False

    # --- what to keep ---
    # Empty allowlists mean "everything the bot can see".
    channels: list[str] = field(default_factory=list)
    guilds: list[str] = field(default_factory=list)
    capture_bots: bool = True   # other bots' messages; our own are always skipped
    capture_empty: bool = False  # messages whose text is empty (attachment-only, joins, ...)

    # --- storage ---
    db_path: str = DEFAULT_DB_PATH

    # --- runtime ---
    # None means reconnect forever; a number bounds it (used by tests and CI smoke runs).
    max_reconnects: int | None = None

    @classmethod
    def from_env(cls) -> "Config":
        return cls(
            token=os.environ.get("DISCORD_BOT_TOKEN", "").strip(),
            channels=_env_list("DISCORD_CHANNEL_IDS"),
            guilds=_env_list("DISCORD_GUILD_IDS"),
            db_path=os.environ.get("DISCORD_DB_PATH", "").strip() or DEFAULT_DB_PATH,
        )

    @property
    def intents(self) -> int:
        """The intent bitmask to IDENTIFY with."""
        bits = INTENT_GUILDS | INTENT_GUILD_MESSAGES | INTENT_MESSAGE_CONTENT
        if self.include_dms:
            bits |= INTENT_DIRECT_MESSAGES
        return bits

    def wants(self, message) -> bool:
        """Whether a captured message passes the configured filters."""
        if self.channels and message.channel_id not in self.channels:
            return False
        if self.guilds and message.guild_id not in self.guilds:
            return False
        if not self.capture_bots and message.author_is_bot:
            return False
        if not self.capture_empty and not message.content.strip():
            return False
        return True

    def missing_settings(self) -> list[str]:
        """Names of the settings required to connect that aren't set."""
        return [] if self.token else ["DISCORD_BOT_TOKEN"]

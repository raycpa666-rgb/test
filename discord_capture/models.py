"""The one record this bot captures: a Discord message."""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone


def parse_timestamp(value: str | None) -> datetime | None:
    """Parse a Discord ISO-8601 timestamp into an aware UTC datetime."""
    if not value:
        return None
    text = value.strip()
    if text.endswith(("Z", "z")):
        text = text[:-1] + "+00:00"
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def _iso(moment: datetime | None) -> str:
    return moment.astimezone(timezone.utc).isoformat() if moment else ""


@dataclass
class DiscordMessage:
    """A captured message: its text, and enough metadata to place it.

    Attachments and embeds are not downloaded — only counted, so a reader can
    tell when a message carried more than the text recorded here.
    """

    id: str
    channel_id: str
    content: str = ""
    channel_name: str = ""
    guild_id: str = ""
    guild_name: str = ""
    author_id: str = ""
    author_name: str = ""
    author_display_name: str = ""
    author_is_bot: bool = False
    created_at: datetime | None = None
    edited_at: datetime | None = None
    reply_to_id: str = ""
    message_type: int = 0
    attachment_count: int = 0
    embed_count: int = 0
    deleted: bool = False
    captured_at: datetime | None = field(default=None)

    @classmethod
    def from_payload(
        cls,
        payload: dict,
        *,
        channel_name: str = "",
        guild_name: str = "",
        captured_at: datetime | None = None,
    ) -> "DiscordMessage":
        """Build a message from a MESSAGE_CREATE / MESSAGE_UPDATE payload."""
        author = payload.get("author") or {}
        reference = payload.get("message_reference") or {}
        username = str(author.get("username") or "")
        return cls(
            id=str(payload.get("id") or ""),
            channel_id=str(payload.get("channel_id") or ""),
            content=payload.get("content") or "",
            channel_name=channel_name,
            guild_id=str(payload.get("guild_id") or ""),
            guild_name=guild_name,
            author_id=str(author.get("id") or ""),
            author_name=username,
            author_display_name=str(author.get("global_name") or "") or username,
            author_is_bot=bool(author.get("bot", False)),
            created_at=parse_timestamp(payload.get("timestamp")),
            edited_at=parse_timestamp(payload.get("edited_timestamp")),
            reply_to_id=str(reference.get("message_id") or ""),
            message_type=int(payload.get("type") or 0),
            attachment_count=len(payload.get("attachments") or []),
            embed_count=len(payload.get("embeds") or []),
            captured_at=captured_at or datetime.now(timezone.utc),
        )

    @property
    def jump_url(self) -> str:
        """Link that opens the message in the Discord client."""
        if not self.id or not self.channel_id:
            return ""
        return f"https://discord.com/channels/{self.guild_id or '@me'}/{self.channel_id}/{self.id}"

    @property
    def where(self) -> str:
        """Human-readable location, e.g. `My Server #general`."""
        channel = f"#{self.channel_name}" if self.channel_name else f"channel {self.channel_id}"
        return f"{self.guild_name} {channel}".strip() if self.guild_name else channel

    def to_row(self) -> dict:
        """Flat dict for SQLite / JSONL / CSV: datetimes become ISO strings."""
        row = asdict(self)
        for key in ("created_at", "edited_at", "captured_at"):
            row[key] = _iso(row[key])
        row["author_is_bot"] = int(self.author_is_bot)
        row["deleted"] = int(self.deleted)
        row["jump_url"] = self.jump_url
        return row

    @classmethod
    def from_row(cls, row) -> "DiscordMessage":
        """Rebuild a message from a SQLite row (or any mapping)."""
        data = dict(row)
        data.pop("jump_url", None)
        return cls(
            id=data.get("id", ""),
            channel_id=data.get("channel_id", ""),
            content=data.get("content") or "",
            channel_name=data.get("channel_name") or "",
            guild_id=data.get("guild_id") or "",
            guild_name=data.get("guild_name") or "",
            author_id=data.get("author_id") or "",
            author_name=data.get("author_name") or "",
            author_display_name=data.get("author_display_name") or "",
            author_is_bot=bool(data.get("author_is_bot")),
            created_at=parse_timestamp(data.get("created_at")),
            edited_at=parse_timestamp(data.get("edited_at")),
            reply_to_id=data.get("reply_to_id") or "",
            message_type=int(data.get("message_type") or 0),
            attachment_count=int(data.get("attachment_count") or 0),
            embed_count=int(data.get("embed_count") or 0),
            deleted=bool(data.get("deleted")),
            captured_at=parse_timestamp(data.get("captured_at")),
        )

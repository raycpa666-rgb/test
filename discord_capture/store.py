"""SQLite storage for captured messages, plus JSONL / CSV export.

The message id is the primary key, so replaying the same events — a gateway
RESUME redelivering a message, or two runs overlapping — never duplicates a
row. A re-seen message updates its text and edit timestamp instead, which is
also how MESSAGE_UPDATE (an edit) is recorded.
"""

from __future__ import annotations

import csv
import json
import logging
import sqlite3
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path
from typing import IO, Iterable, Iterator

from .models import DiscordMessage

log = logging.getLogger(__name__)

# Column order is also the CSV column order.
COLUMNS = [
    "id",
    "channel_id",
    "channel_name",
    "guild_id",
    "guild_name",
    "author_id",
    "author_name",
    "author_display_name",
    "author_is_bot",
    "content",
    "created_at",
    "edited_at",
    "reply_to_id",
    "message_type",
    "attachment_count",
    "embed_count",
    "deleted",
    "captured_at",
]

SCHEMA = """
CREATE TABLE IF NOT EXISTS messages (
    id                  TEXT PRIMARY KEY,
    channel_id          TEXT NOT NULL,
    channel_name        TEXT DEFAULT '',
    guild_id            TEXT DEFAULT '',
    guild_name          TEXT DEFAULT '',
    author_id           TEXT DEFAULT '',
    author_name         TEXT DEFAULT '',
    author_display_name TEXT DEFAULT '',
    author_is_bot       INTEGER DEFAULT 0,
    content             TEXT DEFAULT '',
    created_at          TEXT DEFAULT '',
    edited_at           TEXT DEFAULT '',
    reply_to_id         TEXT DEFAULT '',
    message_type        INTEGER DEFAULT 0,
    attachment_count    INTEGER DEFAULT 0,
    embed_count         INTEGER DEFAULT 0,
    deleted             INTEGER DEFAULT 0,
    captured_at         TEXT DEFAULT ''
);
CREATE INDEX IF NOT EXISTS idx_messages_created ON messages (created_at);
CREATE INDEX IF NOT EXISTS idx_messages_channel ON messages (channel_id, created_at);
CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT);
"""

_INSERT = f"""
INSERT INTO messages ({", ".join(COLUMNS)})
VALUES ({", ".join(":" + name for name in COLUMNS)})
ON CONFLICT(id) DO UPDATE SET
    content      = excluded.content,
    edited_at    = excluded.edited_at,
    -- Later events know channel and guild names the first one may have lacked.
    channel_name = CASE WHEN excluded.channel_name != '' THEN excluded.channel_name ELSE messages.channel_name END,
    guild_name   = CASE WHEN excluded.guild_name   != '' THEN excluded.guild_name   ELSE messages.guild_name END,
    attachment_count = excluded.attachment_count,
    embed_count      = excluded.embed_count
"""


class MessageStore:
    """A SQLite-backed archive. Usable as a context manager."""

    def __init__(self, path: str | Path = "discord_capture.db") -> None:
        self.path = str(path)
        if self.path != ":memory:":
            Path(self.path).parent.mkdir(parents=True, exist_ok=True)
        self.conn = sqlite3.connect(self.path)
        self.conn.row_factory = sqlite3.Row
        # A capture run is a long series of small writes; WAL keeps them cheap
        # and lets you query the archive while the listener is still running.
        if self.path != ":memory:":
            self.conn.execute("PRAGMA journal_mode=WAL")
        self.conn.executescript(SCHEMA)
        self.conn.commit()

    def __enter__(self) -> "MessageStore":
        return self

    def __exit__(self, *exc_info) -> None:
        self.close()

    def close(self) -> None:
        try:
            self.conn.commit()
        finally:
            self.conn.close()

    # --- writing ---

    def save(self, message: DiscordMessage) -> bool:
        """Insert or update a message. True if it wasn't already stored."""
        if not message.id:
            raise ValueError("cannot store a message without an id")
        if message.captured_at is None:
            message.captured_at = datetime.now(timezone.utc)
        is_new = self.get(message.id) is None
        row = message.to_row()
        self.conn.execute(_INSERT, {name: row[name] for name in COLUMNS})
        self.conn.commit()
        return is_new

    def save_many(self, messages: Iterable[DiscordMessage]) -> int:
        """Store a batch in one transaction. Returns the number of new rows."""
        new = 0
        for message in messages:
            if message.captured_at is None:
                message.captured_at = datetime.now(timezone.utc)
            if self.get(message.id) is None:
                new += 1
            row = message.to_row()
            self.conn.execute(_INSERT, {name: row[name] for name in COLUMNS})
        self.conn.commit()
        return new

    def mark_deleted(self, message_id: str) -> bool:
        """Flag a message as deleted in Discord, keeping the captured text.

        False if we never captured it (deletes arrive for messages posted
        before the listener started).
        """
        cursor = self.conn.execute("UPDATE messages SET deleted = 1 WHERE id = ?", (str(message_id),))
        self.conn.commit()
        return cursor.rowcount > 0

    def set_meta(self, key: str, value: str) -> None:
        self.conn.execute(
            "INSERT INTO meta (key, value) VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value = excluded.value",
            (key, value),
        )
        self.conn.commit()

    def get_meta(self, key: str, default: str = "") -> str:
        row = self.conn.execute("SELECT value FROM meta WHERE key = ?", (key,)).fetchone()
        return row["value"] if row else default

    # --- reading ---

    def get(self, message_id: str) -> DiscordMessage | None:
        row = self.conn.execute("SELECT * FROM messages WHERE id = ?", (str(message_id),)).fetchone()
        return DiscordMessage.from_row(row) if row else None

    def count(self, *, include_deleted: bool = True) -> int:
        sql = "SELECT COUNT(*) AS n FROM messages"
        if not include_deleted:
            sql += " WHERE deleted = 0"
        return int(self.conn.execute(sql).fetchone()["n"])

    def iter_messages(
        self,
        *,
        channels: Iterable[str] | None = None,
        authors: Iterable[str] | None = None,
        since: datetime | None = None,
        until: datetime | None = None,
        contains: str = "",
        include_deleted: bool = True,
        limit: int | None = None,
    ) -> Iterator[DiscordMessage]:
        """Yield stored messages oldest-first, applying the given filters."""
        clauses: list[str] = []
        params: list[object] = []
        channels = list(channels or [])
        if channels:
            clauses.append(f"channel_id IN ({', '.join('?' * len(channels))})")
            params.extend(str(c) for c in channels)
        authors = list(authors or [])
        if authors:
            clauses.append(f"author_id IN ({', '.join('?' * len(authors))})")
            params.extend(str(a) for a in authors)
        if since is not None:
            clauses.append("created_at >= ?")
            params.append(_iso(since))
        if until is not None:
            clauses.append("created_at <= ?")
            params.append(_iso(until))
        if contains:
            clauses.append("content LIKE ?")
            params.append(f"%{contains}%")
        if not include_deleted:
            clauses.append("deleted = 0")

        sql = "SELECT * FROM messages"
        if clauses:
            sql += " WHERE " + " AND ".join(clauses)
        # Snowflake ids are time-ordered, so they break ties consistently.
        sql += " ORDER BY created_at ASC, id ASC"
        if limit is not None:
            sql += " LIMIT ?"
            params.append(int(limit))

        with closing(self.conn.execute(sql, params)) as cursor:
            for row in cursor:
                yield DiscordMessage.from_row(row)

    def stats(self) -> dict:
        """Totals, date range, and per-channel counts — what `--stats` prints."""
        totals = self.conn.execute(
            """
            SELECT COUNT(*) AS messages,
                   SUM(deleted) AS deleted,
                   COUNT(DISTINCT author_id) AS authors,
                   MIN(NULLIF(created_at, '')) AS first_at,
                   MAX(NULLIF(created_at, '')) AS last_at
            FROM messages
            """
        ).fetchone()
        channels = self.conn.execute(
            """
            SELECT channel_id, MAX(channel_name) AS channel_name, MAX(guild_name) AS guild_name,
                   COUNT(*) AS messages, MAX(NULLIF(created_at, '')) AS last_at
            FROM messages GROUP BY channel_id ORDER BY messages DESC
            """
        ).fetchall()
        return {
            "db_path": self.path,
            "messages": int(totals["messages"] or 0),
            "deleted": int(totals["deleted"] or 0),
            "authors": int(totals["authors"] or 0),
            "first_at": totals["first_at"] or "",
            "last_at": totals["last_at"] or "",
            "channels": [dict(row) for row in channels],
        }

    # --- export ---

    def export_jsonl(self, stream: IO[str], **filters) -> int:
        """Write one JSON object per message. Returns the number written."""
        written = 0
        for message in self.iter_messages(**filters):
            stream.write(json.dumps(message.to_row(), ensure_ascii=False) + "\n")
            written += 1
        return written

    def export_csv(self, stream: IO[str], **filters) -> int:
        """Write a CSV with a header row. Returns the number of data rows."""
        writer = csv.DictWriter(stream, fieldnames=COLUMNS, extrasaction="ignore", lineterminator="\n")
        writer.writeheader()
        written = 0
        for message in self.iter_messages(**filters):
            writer.writerow(message.to_row())
            written += 1
        return written

    def export(self, path: str | Path, *, fmt: str = "jsonl", **filters) -> int:
        """Export to `path` in `fmt` ('jsonl' or 'csv'), or to stdout for '-'."""
        if fmt not in ("jsonl", "csv"):
            raise ValueError(f"unknown export format: {fmt}")
        writer = self.export_jsonl if fmt == "jsonl" else self.export_csv
        if str(path) == "-":
            import sys

            return writer(sys.stdout, **filters)
        target = Path(path)
        if target.parent != Path(""):
            target.parent.mkdir(parents=True, exist_ok=True)
        with target.open("w", encoding="utf-8", newline="") as handle:
            return writer(handle, **filters)


def _iso(moment: datetime) -> str:
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)
    return moment.astimezone(timezone.utc).isoformat()

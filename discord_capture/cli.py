"""Command-line entry point: `python -m discord_capture`."""

from __future__ import annotations

import argparse
import logging
import re
import signal
import sys
from datetime import datetime, timedelta, timezone

from . import listener as listener_mod
from .config import DEFAULT_DB_PATH, Config
from .gateway import FatalGatewayError
from .models import parse_timestamp
from .store import MessageStore

RELATIVE_RE = re.compile(r"^(\d+)\s*([hdw])$", re.IGNORECASE)
_RELATIVE_UNITS = {"h": "hours", "d": "days", "w": "weeks"}


def parse_when(value: str, *, now: datetime | None = None) -> datetime:
    """Parse `2026-08-01`, a full ISO timestamp, or a relative `7d` / `24h` / `2w`."""
    text = value.strip()
    match = RELATIVE_RE.match(text)
    if match:
        now = now or datetime.now(timezone.utc)
        return now - timedelta(**{_RELATIVE_UNITS[match.group(2).lower()]: int(match.group(1))})
    parsed = parse_timestamp(text)
    if parsed is None:
        raise argparse.ArgumentTypeError(
            f"invalid time {value!r}: use 2026-08-01, an ISO timestamp, or a relative 24h / 7d / 2w"
        )
    return parsed


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="discord_capture",
        description=(
            "Capture messages from your Discord server as they are posted, into a "
            "SQLite archive you can export to JSONL or CSV."
        ),
        epilog="Set DISCORD_BOT_TOKEN before listening. See .env.example.",
    )
    parser.add_argument("--db", default=None, metavar="PATH",
                        help=f"SQLite archive path (default: DISCORD_DB_PATH or {DEFAULT_DB_PATH}).")

    modes = parser.add_argument_group("mode (default: listen)")
    modes.add_argument("--export", default=None, metavar="PATH",
                       help="Export stored messages and exit. Use - for stdout.")
    modes.add_argument("--format", default="jsonl", choices=["jsonl", "csv"],
                       help="Export format (default: jsonl).")
    modes.add_argument("--stats", action="store_true",
                       help="Print what's in the archive and exit.")

    capture = parser.add_argument_group("capture filters")
    capture.add_argument("-c", "--channel", dest="channels", action="append", metavar="ID",
                         help="Only capture this channel id; repeatable. Default: every visible channel.")
    capture.add_argument("-g", "--guild", dest="guilds", action="append", metavar="ID",
                         help="Only capture this server (guild) id; repeatable.")
    capture.add_argument("--no-bots", action="store_true",
                         help="Skip messages posted by other bots and webhooks.")
    capture.add_argument("--include-empty", action="store_true",
                         help="Also store messages with no text (attachment-only posts, joins).")
    capture.add_argument("--dms", action="store_true",
                         help="Also listen to direct messages sent to the bot.")
    capture.add_argument("--max-reconnects", type=int, default=None, metavar="N",
                         help="Stop after reconnecting N times (default: reconnect forever).")

    export = parser.add_argument_group("export filters")
    export.add_argument("--since", type=parse_when, default=None, metavar="WHEN",
                        help="Only messages posted at or after this time (e.g. 2026-08-01, 7d).")
    export.add_argument("--until", type=parse_when, default=None, metavar="WHEN",
                        help="Only messages posted at or before this time.")
    export.add_argument("--author", dest="authors", action="append", metavar="ID",
                        help="Only messages from this author id; repeatable.")
    export.add_argument("--contains", default="", metavar="TEXT",
                        help="Only messages whose text contains TEXT.")
    export.add_argument("--limit", type=int, default=None, metavar="N",
                        help="Export at most N messages.")
    export.add_argument("--skip-deleted", action="store_true",
                        help="Leave out messages that were later deleted in Discord.")

    parser.add_argument("-q", "--quiet", action="store_true", help="Only log warnings and errors.")
    parser.add_argument("-v", "--verbose", action="store_true", help="Log gateway protocol detail.")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    level = logging.DEBUG if args.verbose else logging.WARNING if args.quiet else logging.INFO
    logging.basicConfig(level=level, format="%(levelname)s %(name)s: %(message)s", stream=sys.stderr)

    config = Config.from_env()
    if args.db:
        config.db_path = args.db
    if args.channels:
        config.channels = args.channels
    if args.guilds:
        config.guilds = args.guilds
    config.capture_bots = not args.no_bots
    config.capture_empty = args.include_empty
    config.include_dms = args.dms
    config.max_reconnects = args.max_reconnects

    filters = {
        "channels": config.channels,
        "authors": args.authors or [],
        "since": args.since,
        "until": args.until,
        "contains": args.contains,
        "include_deleted": not args.skip_deleted,
        "limit": args.limit,
    }

    with MessageStore(config.db_path) as store:
        if args.stats:
            print(format_stats(store.stats()))
            return 0

        if args.export:
            written = store.export(args.export, fmt=args.format, **filters)
            where = "stdout" if args.export == "-" else args.export
            print(f"[exported {written} message(s) to {where}]", file=sys.stderr)
            return 0

        missing = config.missing_settings()
        if missing:
            print(
                f"error: listening requires these environment variables: {', '.join(missing)}\n"
                "Create a bot at https://discord.com/developers/applications, enable the\n"
                "MESSAGE CONTENT INTENT under Bot > Privileged Gateway Intents, and copy its\n"
                "token. See .env.example for the full list.",
                file=sys.stderr,
            )
            return 2

        return listen(config, store)


def listen(config: Config, store: MessageStore) -> int:
    listener = listener_mod.build(config, store)

    def request_stop(signum, frame):  # noqa: ARG001 - signal handler signature
        print("\n[stopping — finishing the current event]", file=sys.stderr)
        listener.stop()

    previous = signal.getsignal(signal.SIGINT)
    signal.signal(signal.SIGINT, request_stop)
    try:
        stats = listener.run()
    except FatalGatewayError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        stats = listener.stats
    finally:
        signal.signal(signal.SIGINT, previous)

    print(f"[{stats.summary()} -> {store.path}]", file=sys.stderr)
    return 0


def format_stats(stats: dict) -> str:
    lines = [
        f"Archive: {stats['db_path']}",
        f"Messages: {stats['messages']} ({stats['deleted']} later deleted in Discord)",
        f"Authors: {stats['authors']}",
    ]
    if stats["messages"]:
        lines.append(f"Range: {stats['first_at'] or '?'} .. {stats['last_at'] or '?'}")
        lines.append("")
        lines.append(f"{'Channel':<32} {'Messages':>9}  Last message")
        for channel in stats["channels"]:
            name = channel["channel_name"] or channel["channel_id"]
            if channel["guild_name"]:
                name = f"{channel['guild_name']} #{name}"
            elif channel["channel_name"]:
                name = f"#{name}"
            lines.append(f"{name[:32]:<32} {channel['messages']:>9}  {channel['last_at'] or '?'}")
    else:
        lines.append("")
        lines.append("Nothing captured yet — run `python -m discord_capture` to start listening.")
    return "\n".join(lines)


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())

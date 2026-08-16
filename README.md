This repository holds two standalone tools:

- **[`news_agent`](#colorado-river--lake-mead-hydrology-news-agent)** — a daily hydrology news digest, emailed.
- **[`discord_capture`](#discord-capture-bot)** — a bot that archives your Discord messages as they're posted.

---

# Colorado River / Lake Mead hydrology news agent

Searches the day's news for **"Colorado River"** and **"Lake Mead"**, keeps only the
articles that are genuinely about hydrology, picks the best 5 per keyword, writes a
short summary, and drafts (or sends) an email with every link.

```
search → assess relevance → select top 5 → summarize → draft/send email
```

## Quick start

```bash
pip install -r requirements.txt          # only dependency: anthropic
cp .env.example .env                     # fill in your keys
set -a; source .env; set +a

python -m news_agent                     # drafts digest.txt + digest.html
python -m news_agent --send              # ...and emails it
```

Nothing is emailed unless you pass `--send`. Without it the agent writes
`digest.txt` and `digest.html` and prints the digest to stdout, so you can read the
draft before anything leaves your machine.

## How each step works

| Step | What happens |
| --- | --- |
| **1. Search** | Google News RSS, exact-phrase, time-boxed with `when:1d`. No API key needed. Results are de-duplicated by URL and by headline+publisher. If a keyword yields fewer than `--per-keyword` hydrology articles in 24 hours, the search widens to 3 days, then 7 — already-assessed articles are never re-assessed. Disable with `--no-widen`. |
| **2. Assess** | Claude (`claude-opus-5`) judges each headline+snippet against a hydrology definition and returns `is_hydrology`, a 0–1 confidence, a topic label, and a one-line reason. Policy and litigation stories count when they concern water supply, allocation, or reservoir operations; a casino near Lake Mead or a boat crash does not. |
| **3. Select** | Top 5 hydrology articles per keyword by confidence, then recency. If fewer than 5 clear the confidence bar, the next-best fill the slots so a thin news day still yields 5. |
| **4. Summarize** | One Claude call writes an overall summary, a per-keyword summary, and a one-clause takeaway per article — grounded only in the snippets, with no invented numbers. |
| **5. Email** | Plain-text + HTML multipart message with every article's title, publisher, date, takeaway, and link. Sent over SMTP with STARTTLS (or implicit TLS via `SMTP_SSL=true`). |

**No API key? It still works.** Steps 2 and 4 fall back to a weighted hydrology-keyword
scorer and template summaries, and the digest says so in its footer. Useful for testing,
and it means a Claude outage degrades the digest instead of breaking it.

## Options

```
-k, --keyword KEYWORD      Search keyword; repeatable (default: Colorado River, Lake Mead)
-n, --per-keyword N        Articles to select per keyword (default: 5)
    --window 1d            How far back to search first: 1d, 2d, 7d ...
    --no-widen             Never widen the window, even if a keyword comes up short
    --max-candidates N     Max search results assessed per keyword (default: 30)
    --articles-file PATH   Read candidates from JSON instead of searching the web
    --model ID             Claude model id (default: claude-opus-5)
    --no-llm               Skip Claude; use keyword scoring + template summaries
    --no-resolve-links     Keep news.google.com redirects instead of publisher URLs
-o, --out PATH             Where to write the draft (default: digest.txt)
    --send                 Actually send the email
-q, --quiet                Only log warnings and errors
```

Examples:

```bash
# Weekly digest, 8 articles per keyword, extra keywords
python -m news_agent --window 7d -n 8 \
  -k "Colorado River" -k "Lake Mead" -k "Lake Powell snowpack"

# Preview without touching the network or Claude
python -m news_agent --no-llm --articles-file candidates.json
```

### `--articles-file` format

For plugging in a different search backend (NewsAPI, an internal feed) or running
where outbound RSS is blocked. A JSON list — `title` and `url` are required, the rest
optional. Entries without a `keyword` are matched to one by phrase.

```json
[
  {
    "keyword": "Lake Mead",
    "title": "Lake Mead Water Levels Set to Break Record Low",
    "url": "https://www.newsweek.com/lake-mead-water-levels-break-record-low-12078699",
    "source": "Newsweek",
    "published": "2026-07-21T11:00:00Z",
    "snippet": "Lake Mead is projected to fall to 1,035.86 feet in November..."
  }
]
```

## Running it daily

A GitHub Actions workflow is included at `.github/workflows/daily-digest.yml`; it runs
at 13:00 UTC each morning and needs these repository secrets: `ANTHROPIC_API_KEY`,
`SMTP_HOST`, `SMTP_USER`, `SMTP_PASSWORD`, `EMAIL_FROM`, `EMAIL_TO`.

Locally, cron works just as well:

```cron
0 6 * * *  cd /path/to/repo && . .env && /usr/bin/python3 -m news_agent --send --quiet
```

## Tests

No network, no API key:

```bash
python -m unittest discover -s tests -v
```

## Limitations

- Assessment reads **headlines and snippets only** — it does not fetch article text, so a
  story whose hydrology angle is buried below the fold can be missed. Raising
  `--max-candidates` helps more than lowering the confidence bar.
- Google News RSS returns roughly the last 100 results per query and rate-limits heavy
  polling; once a day per keyword is comfortably within that.
- A 24-hour window on a narrow phrase can genuinely have fewer than 5 hydrology stories.
  The window widens to 3 then 7 days to fill the quota, so on a quiet day some articles
  in the digest will be up to a week old. Their publication dates are always shown.
- Publisher-link resolution is best-effort. When Google's interstitial can't be
  unwrapped, the `news.google.com` link is kept — it still opens correctly in a browser.
- Summaries are grounded in snippets, not full articles. Treat them as triage, and open
  the links before citing a number.


---

# Discord capture bot

Connects to Discord as a bot, listens on the gateway, and writes every message it
sees into a SQLite archive you own. Export to JSONL or CSV whenever you want.

```
gateway (live) → filter → SQLite archive → JSONL / CSV export
```

Messages are stored with their text and the metadata needed to place them: author,
channel, server, timestamp, and reply target. Attachments are **not** downloaded —
each row carries an `attachment_count` so you can tell when a message had more to it
than the text.

## Setup

1. Create an application at <https://discord.com/developers/applications>, add a **Bot**,
   and copy its token.
2. Under **Bot → Privileged Gateway Intents**, enable **MESSAGE CONTENT INTENT**. Without
   it Discord delivers every message with an empty `content` field and the archive is useless.
3. Invite the bot to your server with the `bot` scope and the **View Channels** +
   **Read Message History** permissions. It only captures channels it can see, so channel
   permissions are your access control.
4. Put the token in `.env` (see `.env.example`).

```bash
cp .env.example .env                     # fill in DISCORD_BOT_TOKEN
set -a; source .env; set +a

python -m discord_capture                # listen; Ctrl-C to stop
python -m discord_capture --stats        # what's in the archive
python -m discord_capture --export out.jsonl
```

No third-party packages: the gateway connection is a small WebSocket client built on
the standard library, in `discord_capture/ws.py`.

## How it works

| Piece | What it does |
| --- | --- |
| **Connect** | Resolves the gateway URL from the REST API (which also catches a bad token up front), opens a `wss://` connection, and IDENTIFYs with the `GUILDS`, `GUILD_MESSAGES`, and `MESSAGE_CONTENT` intents. |
| **Stay connected** | Heartbeats on Discord's interval, and reconnects with exponential backoff when the connection drops. A dropped session RESUMEs from the last sequence number, so messages sent during a blip are replayed rather than lost. Bad-token and missing-intent close codes stop the process instead of looping. |
| **Capture** | `MESSAGE_CREATE` is stored; `MESSAGE_UPDATE` overwrites the text and records the edit time; `MESSAGE_DELETE` flags the row and **keeps the text** — that's the point of an archive. Channel and server names come from the `GUILD_CREATE` the gateway sends on connect. |
| **Store** | SQLite keyed on the Discord message id, so a replayed or re-seen message updates its row instead of duplicating it. WAL mode means you can query the archive while the listener is still running. |
| **Export** | `--export` writes JSONL (default) or CSV, oldest first, through the same `--since` / `--until` / `--author` / `--contains` filters. |

## Options

```
    --db PATH              SQLite archive (default: DISCORD_DB_PATH or discord_capture.db)

mode (default: listen)
    --export PATH          Export and exit; - for stdout
    --format jsonl|csv     Export format (default: jsonl)
    --stats                Print what's in the archive and exit

capture filters
-c, --channel ID           Only capture this channel id; repeatable
-g, --guild ID             Only capture this server id; repeatable
    --no-bots              Skip messages from other bots and webhooks
    --include-empty        Also store messages with no text (attachment-only posts, joins)
    --dms                  Also listen to direct messages sent to the bot
    --max-reconnects N     Stop after reconnecting N times (default: reconnect forever)

export filters
    --since WHEN           2026-08-01, an ISO timestamp, or a relative 24h / 7d / 2w
    --until WHEN
    --author ID            Repeatable
    --contains TEXT
    --limit N
    --skip-deleted         Leave out messages later deleted in Discord
```

Examples:

```bash
# Archive two channels only, ignoring other bots
python -m discord_capture -c 900000000000000001 -c 900000000000000002 --no-bots

# Last week from one channel, as CSV
python -m discord_capture --export week.csv --format csv \
  --since 7d -c 900000000000000001

# Everything one person said, to stdout
python -m discord_capture --export - --author 700000000000000001
```

## Running it continuously

The listener is a long-lived process, so it wants a supervisor rather than cron:

```ini
# /etc/systemd/system/discord-capture.service
[Service]
WorkingDirectory=/path/to/repo
EnvironmentFile=/path/to/repo/.env
ExecStart=/usr/bin/python3 -m discord_capture --quiet
Restart=always
RestartSec=10

[Install]
WantedBy=multi-user.target
```

Each message is committed as it arrives, so `Ctrl-C`, a restart, or a crash loses at
most the event in flight.

## Limitations

- **Live capture only.** The bot records what is posted while it is running; it does not
  backfill history from before it first connected. Start it before the conversation you
  care about.
- **Attachments are counted, not downloaded.** The file itself stays on Discord's CDN,
  and those URLs expire.
- Deletes and edits are only recorded for messages already in the archive — Discord
  sends a bare id for deletes, with no way to recover text we never saw.
- **Bot tokens only.** Driving a personal account token ("self-botting") is against
  Discord's Terms of Service and will get the account banned; this tool doesn't support it.
- Capture is bounded by what the bot can see. If it isn't in the channel, nothing arrives.
- One gateway connection, so no sharding — fine well past a hundred servers, but a very
  large bot would need it (Discord answers with close code `4011`, and the process says so).

## Tests

Both tools, no network and no tokens:

```bash
python -m unittest discover -s tests -v
```

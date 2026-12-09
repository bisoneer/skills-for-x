# seed-post

Part of [skills-for-x](../README.md).

Find the first mention of any phrase on X.

Give it a phrase. It searches the full archive through the official X API, pins down the earliest matching post, and can add a growth timeline and the first few mentions that followed.

```
╔══════════════════════════════════════════════════════════════════╗
║ SEED POST FOUND   first mention of "bitcoin"                     ║
╠══════════════════════════════════════════════════════════════════╣
║ @example                                                         ║
║ 2009-01-11 03:33:52 UTC                                          ║
║ https://x.com/example/status/1000000000000000000                 ║
╚══════════════════════════════════════════════════════════════════╝
```

(Layout sample. Run it to see real output.)

## Requirements

- Python 3.10 or newer. Standard library only, nothing to install.
- An X API bearer token on a plan that includes full-archive search (`/2/tweets/search/all` and `/2/tweets/counts/all`).

## Setup

```bash
git clone https://github.com/bisoneer/skills-for-x.git
cd skills-for-x/seed-post
cp .env.example .env
```

Put your bearer token in `.env`:

```
X_BEARER_TOKEN=your_token_here
```

Or export `X_BEARER_TOKEN` in your shell. The environment wins over the file.

## Usage

```bash
python3 scripts/seed-post.py "bitcoin"
python3 scripts/seed-post.py "bitcoin" --graph --annual
python3 scripts/seed-post.py "bitcoin" --shares 5
python3 scripts/seed-post.py "bitcoin" --after 2009-01-01 --before 2010-01-01
python3 scripts/seed-post.py "from:jack lang:en" --json
```

| Flag | What it does |
|---|---|
| `--graph`, `-g` | Growth timeline: post counts per window |
| `--annual` | Use calendar-year windows for the timeline |
| `--window DUR` | Custom window: `7d`, `30d`, `3m`, `1y` |
| `--shares N` | The first N mentions after the seed post (7-day window) |
| `--after DATE` | Search from this date, `YYYY-MM-DD`, inclusive |
| `--before DATE` | Search before this date, `YYYY-MM-DD`, exclusive |
| `--include-retweets` | Count reposts as mentions (default: originals only) |
| `--max-requests N` | Hard stop after N API requests (default 250) |
| `--delay SECONDS` | Pause between requests (default 1.1) |
| `--json`, `-j` | Machine-readable output |

A plain phrase is searched as an exact phrase. A query that already uses X search operators (`from:`, `lang:`, `has:links`, `OR`, parentheses) is passed through as written. See the [operator reference](https://docs.x.com/x-api/posts/search/integrate/operators).

## How it works

Full-archive search takes a start and end time. seed-post uses that to halve the date range until one post is left.

1. Search the whole range, 2006-03-21 to now. No results means the phrase isn't there.
2. Search the left half. Results mean the first post is in that half. None means it's in the right half.
3. Any page that comes back full tells it the oldest post it saw is an upper bound, so the range shrinks to that second.
4. Repeat until the range is one second wide, or a half returns fewer results than a full page.

That's about 30 searches for a 20-year range. Each one reads at most 10 posts.

The growth timeline uses the counts endpoint. One call per window returns daily totals, so it adds a handful of requests, not a crawl.

## What it costs

Every call counts against your X API usage. Typical runs:

| Run | Requests |
|---|---|
| First post only | 20 to 40 |
| `--graph --annual` | first post + 1 to 3 per year |
| `--shares 5` | first post + 1 to 5 |

`--max-requests` caps a run. When the cap hits, the tool stops and reports what it has. Check current rates and your balance in the X developer console.

## Errors

| Message | Fix |
|---|---|
| `X_BEARER_TOKEN is not set` | Add it to `.env` or export it |
| `rejected the bearer token (401)` | Token is wrong, revoked, or from a different project |
| `denied the request (403)` | Your project or plan doesn't include full-archive search |
| `rejected the query (400)` | Check operator syntax against the operator reference |
| `rate limited, waiting Ns` | Handled for you. It waits for the reset and retries |

## Tests

```bash
python3 -I -m unittest discover -s tests -v
```

The tests run against a local fake of the two endpoints. They make no network calls and need no token.

## License

MIT. See [LICENSE](../LICENSE).

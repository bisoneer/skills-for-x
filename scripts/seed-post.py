#!/usr/bin/env python3
"""
seed-post.py — Find the first mention of a phrase on X.

Uses the official X API v2:
  GET /2/tweets/search/all    full-archive search (finds the first post)
  GET /2/tweets/counts/all    full-archive counts (growth timeline)

The first post is located with a time-range binary chop: probe the left half
of the range, keep whichever half still holds a post, repeat down to one
second. Each probe is a single search request, so a full 2006-to-today scan
takes about 30 requests and reads at most ~10 posts per request.

Usage:
  python3 seed-post.py "bitcoin"
  python3 seed-post.py "bitcoin" --graph --annual
  python3 seed-post.py "bitcoin" --shares 5 --json

Requires:
  - Python >= 3.10 (standard library only)
  - X_BEARER_TOKEN: an X API bearer token with full-archive search access

License: MIT
"""

import argparse
import datetime as dt
import json
import os
import re
import sys
import textwrap
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

# ── Constants ──────────────────────────────────────────────────────────

SCRIPT_DIR = Path(__file__).resolve().parent
PROJECT_DIR = SCRIPT_DIR.parent
ENV_FILE_CANDIDATES = [PROJECT_DIR / ".env", Path.cwd() / ".env"]

API_BASE = "https://api.x.com/2"
UTC = dt.timezone.utc
X_LAUNCH = int(dt.datetime(2006, 3, 21, tzinfo=UTC).timestamp())
END_MARGIN_SECONDS = 30  # keep end_time safely in the past
DEFAULT_DELAY = 1.1
DEFAULT_MAX_REQUESTS = 250
MAX_AUTO_WINDOWS = 36
USER_AGENT = "seed-post-x/1.0"

CARD_WIDTH = 64

OPERATOR_PATTERN = re.compile(
    r'["()]|\bOR\b|(?:^|\s)-|(?:^|\s)[#@$]'
    r"|\b(?:from|to|retweets_of|url|lang|has|is|place|place_country|"
    r"point_radius|bounding_box|context|entity|conversation_id|list|"
    r"min_likes|min_replies|min_reposts|in_reply_to_tweet_id|"
    r"retweets_of_tweet_id|quotes_of_tweet_id):"
)


# ── Errors ─────────────────────────────────────────────────────────────

class ApiError(Exception):
    """The X API returned an error or could not be reached."""


class BudgetExceeded(ApiError):
    """The --max-requests cap was reached."""


# ── Time helpers ───────────────────────────────────────────────────────

def iso(epoch: int) -> str:
    return dt.datetime.fromtimestamp(epoch, tz=UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def parse_iso(value: str) -> int:
    """Parse an X API timestamp such as 2009-01-11T03:33:52.000Z to epoch seconds."""
    return int(dt.datetime.fromisoformat(value.replace("Z", "+00:00")).timestamp())


def date_epoch(date_str: str) -> int:
    y, m, d = (int(p) for p in date_str.split("-"))
    return int(dt.datetime(y, m, d, tzinfo=UTC).timestamp())


def now_epoch() -> int:
    return int(time.time()) - END_MARGIN_SECONDS


def fmt_stamp(epoch: int) -> str:
    return dt.datetime.fromtimestamp(epoch, tz=UTC).strftime("%Y-%m-%d %H:%M:%S UTC")


def parse_window_duration(dur_str: str) -> int | None:
    """Parse '30d', '3m', '1y' into days. Returns None if unparseable."""
    m = re.match(r"^(\d+)([dmy])$", dur_str.strip().lower())
    if not m:
        return None
    val, unit = int(m.group(1)), m.group(2)
    if val < 1:
        return None
    return val * {"d": 1, "m": 30, "y": 365}[unit]


# ── Credentials ────────────────────────────────────────────────────────

def load_token() -> str:
    """Read X_BEARER_TOKEN from the environment or a .env file."""
    token = os.environ.get("X_BEARER_TOKEN", "").strip()
    if not token:
        for path in ENV_FILE_CANDIDATES:
            if not path.exists():
                continue
            for line in path.read_text().splitlines():
                line = line.strip()
                if line.startswith("X_BEARER_TOKEN="):
                    token = line.split("=", 1)[1].strip().strip("\"'")
    if not token:
        raise ApiError(
            "X_BEARER_TOKEN is not set.\n"
            "Export it or copy .env.example to .env and add your bearer token.\n"
            "Files checked:\n  " + "\n  ".join(str(p) for p in ENV_FILE_CANDIDATES)
        )
    return token


# ── API client ─────────────────────────────────────────────────────────

def _error_detail(err: urllib.error.HTTPError) -> str:
    try:
        raw = err.read().decode("utf-8", "replace")
    except Exception:
        return ""
    finally:
        err.close()
    try:
        body = json.loads(raw)
    except json.JSONDecodeError:
        return raw[:300]
    parts = [str(body.get(k)) for k in ("title", "detail", "message") if body.get(k)]
    for item in body.get("errors") or []:
        parts.append(str(item.get("message") or item.get("detail") or ""))
    return "; ".join(p for p in parts if p)[:400]


def _explain(code: int, detail: str) -> str:
    if code == 401:
        return ("X API rejected the bearer token (401). Check X_BEARER_TOKEN: "
                "it must be a valid app-only bearer token for a current project.")
    if code == 403:
        return (f"X API denied the request (403): {detail}. Full-archive search "
                "(/2/tweets/search/all) must be enabled for your project and plan.")
    if code == 400:
        return f"X API rejected the query (400): {detail}"
    return f"X API error {code}: {detail}"


class XClient:
    """Minimal X API v2 client: bearer auth, throttling, retries, usage tally."""

    def __init__(self, token: str, base_url: str | None = None,
                 delay: float = DEFAULT_DELAY,
                 max_requests: int = DEFAULT_MAX_REQUESTS,
                 sleep=time.sleep, clock=time.monotonic, log=None):
        self.token = token
        self.base = (base_url or os.environ.get("X_API_BASE") or API_BASE).rstrip("/")
        self.delay = delay
        self.max_requests = max_requests
        self.sleep = sleep
        self.clock = clock
        self.log = log or (lambda msg: print(msg, file=sys.stderr))
        self.requests = 0
        self.posts_read = 0
        self._last: float | None = None
        self._fields_key = "tweet.fields"

    def _throttle(self) -> None:
        if self.delay > 0 and self._last is not None:
            wait = self.delay - (self.clock() - self._last)
            if wait > 0:
                self.sleep(wait)
        self._last = self.clock()

    def _params(self, params: dict) -> dict:
        out = dict(params)
        if "tweet.fields" in out and self._fields_key != "tweet.fields":
            out[self._fields_key] = out.pop("tweet.fields")
        return out

    def get(self, path: str, params: dict) -> dict:
        if self.requests >= self.max_requests:
            raise BudgetExceeded(
                f"Reached --max-requests ({self.max_requests}). Raise the cap to continue.")
        attempt = 0
        flipped = False
        while True:
            self._throttle()
            url = f"{self.base}/{path}?{urllib.parse.urlencode(self._params(params))}"
            req = urllib.request.Request(url, headers={
                "Authorization": f"Bearer {self.token}",
                "User-Agent": USER_AGENT,
            })
            try:
                with urllib.request.urlopen(req, timeout=30) as resp:
                    body = json.load(resp)
                self.requests += 1
                return body
            except urllib.error.HTTPError as err:
                detail = _error_detail(err)
                if err.code == 429 and attempt < 4:
                    wait = self._rate_limit_wait(err.headers)
                    self.log(f"  [rate limited, waiting {wait}s]")
                    self.sleep(wait)
                    attempt += 1
                    continue
                if err.code >= 500 and attempt < 3:
                    self.sleep(2 ** attempt * 2)
                    attempt += 1
                    continue
                if (err.code == 400 and not flipped
                        and ("tweet.fields" in detail or "post.fields" in detail)):
                    self._fields_key = ("post.fields" if self._fields_key == "tweet.fields"
                                        else "tweet.fields")
                    flipped = True
                    continue
                raise ApiError(_explain(err.code, detail)) from None
            except (urllib.error.URLError, TimeoutError) as err:
                if attempt < 3:
                    self.sleep(2 ** attempt * 2)
                    attempt += 1
                    continue
                raise ApiError(f"Could not reach the X API: {err}") from None

    @staticmethod
    def _rate_limit_wait(headers) -> int:
        reset = headers.get("x-rate-limit-reset") if headers else None
        if reset and str(reset).isdigit():
            return int(min(max(int(reset) - time.time(), 1), 960)) + 1
        return 60

    # ── Endpoints ──────────────────────────────────────────────────

    def search(self, query: str, start: int, end: int, max_results: int = 10,
               next_token: str | None = None) -> tuple[list, str | None]:
        """One page of full-archive search. Returns (posts, next_token)."""
        params = {
            "query": query,
            "start_time": iso(start),
            "end_time": iso(end),
            "max_results": max(10, min(500, max_results)),
            "tweet.fields": "created_at,public_metrics,author_id",
            "expansions": "author_id",
            "user.fields": "username,name",
        }
        if next_token:
            params["next_token"] = next_token
        body = self.get("tweets/search/all", params)
        users = {u.get("id"): u for u in (body.get("includes") or {}).get("users", [])}
        posts = [normalize_post(p, users) for p in body.get("data") or []]
        self.posts_read += len(posts)
        return posts, (body.get("meta") or {}).get("next_token")

    def count_window(self, query: str, start: int, end: int) -> int:
        """Total matching posts in [start, end) from the counts endpoint."""
        total = 0
        token = None
        while True:
            params = {"query": query, "start_time": iso(start),
                      "end_time": iso(end), "granularity": "day"}
            if token:
                params["next_token"] = token
            body = self.get("tweets/counts/all", params)
            for row in body.get("data") or []:
                total += int(row.get("post_count", row.get("tweet_count", 0)) or 0)
            token = (body.get("meta") or {}).get("next_token")
            if not token:
                return total


# ── Post normalization ─────────────────────────────────────────────────

def normalize_post(post: dict, users: dict) -> dict:
    user = users.get(post.get("author_id"), {})
    username = user.get("username") or post.get("username") or ""
    pm = post.get("public_metrics") or {}
    created = parse_iso(post["created_at"]) if post.get("created_at") else 0
    pid = str(post.get("id", ""))
    return {
        "id": pid,
        "text": post.get("text", ""),
        "created_at": post.get("created_at", ""),
        "created_epoch": created,
        "author": {"id": post.get("author_id", ""), "username": username,
                   "name": user.get("name", "")},
        "metrics": {
            "likes": pm.get("like_count", 0),
            "reposts": pm.get("repost_count", pm.get("retweet_count", 0)),
            "replies": pm.get("reply_count", 0),
            "quotes": pm.get("quote_count", 0),
            "views": pm.get("impression_count", 0),
        },
        "url": f"https://x.com/{username or 'i'}/status/{pid}",
    }


def post_sort_key(post: dict) -> tuple:
    return post["created_epoch"], int(post["id"]) if post["id"].isdigit() else 0


def earliest(posts: list) -> dict:
    return min(posts, key=post_sort_key)


# ── Query building ─────────────────────────────────────────────────────

def is_compound_query(phrase: str) -> bool:
    """True when the phrase already uses X search operators."""
    return bool(OPERATOR_PATTERN.search(phrase))


def build_query(phrase: str, include_retweets: bool = False) -> str:
    base = phrase if is_compound_query(phrase) else f'"{phrase}"'
    if include_retweets:
        return base
    return f"({base}) -is:retweet" if is_compound_query(phrase) else f"{base} -is:retweet"


# ── Core: time-range binary chop ───────────────────────────────────────

def fetch_all(client: XClient, query: str, lo: int, hi: int,
              max_posts: int = 1000) -> list:
    """Every post in [lo, hi), paged 100 at a time, capped at max_posts."""
    posts: list = []
    token = None
    while len(posts) < max_posts:
        page, token = client.search(query, lo, hi, max_results=100, next_token=token)
        posts.extend(page)
        if not token:
            break
    return posts


def find_first_post(client: XClient, query: str, lo: int, hi: int,
                    log=None) -> dict | None:
    """Earliest post matching `query` in [lo, hi), or None.

    Invariant: [lo, hi) holds at least one post. Probe the left half. A hit
    that returns fewer posts than a full page is the complete set for that
    half, so its earliest post is the answer. A full page only proves a post
    exists, but its oldest post tightens `hi` to that post's second.
    """
    log = log or (lambda msg: None)
    posts, token = client.search(query, lo, hi)
    if not posts:
        return None
    if not token:
        return earliest(posts)
    hi = min(hi, min(p["created_epoch"] for p in posts) + 1)

    while True:
        if hi - lo <= 1:
            return earliest(fetch_all(client, query, lo, hi))
        mid = (lo + hi) // 2
        log(f"  Checking {iso(lo)} .. {iso(mid)}")
        posts, token = client.search(query, lo, mid)
        if not posts:
            lo = mid
            continue
        if not token:
            return earliest(posts)
        hi = min(mid, min(p["created_epoch"] for p in posts) + 1)


def earliest_after(client: XClient, query: str, lo: int, hi: int,
                   n: int, exclude_id: str) -> list:
    """The first n posts in [lo, hi) other than exclude_id, oldest first.

    Reads one 100-post page per window. If a window overflows the page the
    window halves until it fits, so dense terms cost a few extra requests
    rather than a full crawl.
    """
    out: list = []
    cur = lo
    width = hi - lo
    while cur < hi and len(out) < n:
        win_hi = min(cur + width, hi)
        posts, token = client.search(query, cur, win_hi, max_results=100)
        if token and win_hi - cur > 1:
            width = max((win_hi - cur) // 2, 1)
            continue
        out.extend(p for p in posts if p["id"] != exclude_id)
        cur = win_hi
    out.sort(key=post_sort_key)
    return out[:n]


# ── Growth scan ────────────────────────────────────────────────────────

def _range_label(lo: int, hi: int) -> str:
    months = ["", "Jan", "Feb", "Mar", "Apr", "May", "Jun",
              "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"]
    a = dt.datetime.fromtimestamp(lo, tz=UTC)
    b = dt.datetime.fromtimestamp(max(hi - 1, lo), tz=UTC)
    if (a.year, a.month) == (b.year, b.month):
        return f"{months[a.month]} {a.day}-{b.day} {a.year}"
    if a.year == b.year:
        return f"{months[a.month]} {a.day} - {months[b.month]} {b.day} {a.year}"
    return f"{months[a.month]} {a.day} {a.year} - {months[b.month]} {b.day} {b.year}"


def build_windows(first_epoch: int, end_epoch: int,
                  window_days: int | None = None, annual: bool = False,
                  log=None) -> list:
    """Growth windows as (label, lo_epoch, hi_epoch), first post's day to end."""
    log = log or (lambda msg: None)
    day = 86400
    start = first_epoch - first_epoch % day

    def yearly() -> list:
        out = []
        first_year = dt.datetime.fromtimestamp(start, tz=UTC).year
        last_year = dt.datetime.fromtimestamp(end_epoch, tz=UTC).year
        for year in range(first_year, last_year + 1):
            lo = max(start, int(dt.datetime(year, 1, 1, tzinfo=UTC).timestamp()))
            hi = min(end_epoch, int(dt.datetime(year + 1, 1, 1, tzinfo=UTC).timestamp()))
            if lo < hi:
                out.append((str(year), lo, hi))
        return out

    if annual:
        return yearly()

    if window_days is not None:
        out, cur, idx = [], start, 1
        while cur < end_epoch:
            nxt = min(cur + window_days * day, end_epoch)
            out.append((f"Window {idx}", cur, nxt))
            cur, idx = nxt, idx + 1
        return out

    marks = [("Week 1", 7), ("Week 2", 14), ("Rest of month 1", 30)]
    out, cur = [], start
    for label, days in marks:
        nxt = min(start + days * day, end_epoch)
        if cur < nxt:
            out.append((label, cur, nxt))
        cur = nxt
    month = 2
    while cur < end_epoch:
        nxt = min(cur + 30 * day, end_epoch)
        out.append((f"Month {month}", cur, nxt))
        cur, month = nxt, month + 1
    if len(out) > MAX_AUTO_WINDOWS:
        log(f"  {len(out)} monthly windows is a lot of requests; using calendar years. "
            "Pass --window to override.")
        return yearly()
    return out


def scan_growth(client: XClient, query: str, first_epoch: int, end_epoch: int,
                window_days: int | None = None, annual: bool = False,
                log=None) -> list:
    log = log or (lambda msg: None)
    results = []
    for label, lo, hi in build_windows(first_epoch, end_epoch, window_days,
                                       annual, log):
        try:
            count = client.count_window(query, lo, hi)
        except BudgetExceeded as err:
            log(f"  {err} Growth scan is partial.")
            break
        log(f"  {label}... {count} posts")
        results.append({"label": label, "since": iso(lo), "until": iso(hi),
                        "count": count, "date_range": _range_label(lo, hi)})
    return results


# ── Output formatting ──────────────────────────────────────────────────

def _fit(text: str, width: int = CARD_WIDTH) -> str:
    return text[:width].ljust(width)


def _card(sections: list) -> str:
    """Render sections (each a list of lines) as a box-drawing card."""
    bar = "═" * (CARD_WIDTH + 2)
    out = [f"╔{bar}╗"]
    for i, lines in enumerate(sections):
        if i:
            out.append(f"╠{bar}╣")
        out.extend(f"║ {_fit(line)} ║" for line in lines)
    out.append(f"╚{bar}╝")
    return "\n".join(out)


def _wrap(text: str, indent: str = "", width: int = CARD_WIDTH) -> list:
    flat = " ".join(text.split())
    return textwrap.wrap(flat, width=width - len(indent),
                         initial_indent=indent, subsequent_indent=indent) or [indent]


def format_og_post(post: dict, phrase: str) -> str:
    m = post["metrics"]
    handle = f"@{post['author']['username']}" if post["author"]["username"] else "(author unavailable)"
    return _card([
        [f'SEED POST FOUND   first mention of "{phrase}"'],
        [handle, fmt_stamp(post["created_epoch"]), post["url"]],
        _wrap(post["text"]),
        [f"likes {m['likes']:,}   reposts {m['reposts']:,}   "
         f"replies {m['replies']:,}   views {m['views']:,}"],
    ])


def format_growth(windows: list) -> str:
    if not windows:
        return ""
    peak = max(w["count"] for w in windows)
    bar_width = 20
    rows = [["GROWTH TIMELINE   mentions over time"],
            [f"{'Window':<14}{'Range':<26}{'Posts':>8}  Bar"]]
    body = []
    for w in windows:
        bar = "█" * (round(w["count"] / peak * bar_width) if peak else 0)
        if w["count"] and not bar:
            bar = "▏"
        body.append(f"{w['label'][:13]:<14}{w['date_range'][:25]:<26}"
                    f"{w['count']:>8,}  {bar}")
    rows.append(body)
    rows.append([f"Total {sum(w['count'] for w in windows):,} posts across "
                 f"{len(windows)} windows"])
    return _card(rows)


def format_early_shares(shares: list) -> str:
    if not shares:
        return ""
    sections = [["EARLY MENTIONS   who picked it up next"]]
    for i, p in enumerate(shares, 1):
        handle = f"@{p['author']['username']}" if p["author"]["username"] else "(unknown)"
        sections.append([f"{i}. {handle}   {fmt_stamp(p['created_epoch'])}"]
                        + _wrap(p["text"], indent="   ")[:3])
    return _card(sections)


# ── Main pipeline ──────────────────────────────────────────────────────

def find_seed_post(client: XClient, phrase: str, *, growth: bool = False,
                   after_date: str | None = None, before_date: str | None = None,
                   window_days: int | None = None, annual: bool = False,
                   shares_count: int = 0, include_retweets: bool = False,
                   log=None) -> dict:
    log = log or (lambda msg: None)
    query = build_query(phrase, include_retweets)
    lo = date_epoch(after_date) if after_date else X_LAUNCH
    hi = min(date_epoch(before_date), now_epoch()) if before_date else now_epoch()
    if lo >= hi:
        raise ApiError("--after must be earlier than --before (and in the past).")

    log(f'Searching for the first mention of "{phrase}" on X')
    log(f"  Range: {iso(lo)} .. {iso(hi)}")
    log(f"  Query: {query}")
    first = find_first_post(client, query, lo, hi, log)
    if first is None:
        log("  No matching posts in that range.")
        return {"found": False, "phrase": phrase, "query": query}
    log(f"  Found @{first['author']['username'] or '?'} at {fmt_stamp(first['created_epoch'])}")

    growth_data = None
    if growth:
        log("Growth scan")
        growth_data = scan_growth(client, query, first["created_epoch"], now_epoch(),
                                  window_days, annual, log)

    shares_data = None
    if shares_count > 0:
        log(f"Early mentions (first {shares_count})")
        try:
            shares_data = earliest_after(
                client, query, first["created_epoch"],
                min(first["created_epoch"] + 7 * 86400, now_epoch()),
                shares_count, first["id"])
        except BudgetExceeded as err:
            log(f"  {err} Early mentions skipped.")
            shares_data = []

    return {"found": True, "phrase": phrase, "query": query, "og_post": first,
            "growth": growth_data, "early_shares": shares_data}


OPTIONS_TEXT = """\
seed-post: find the first mention of any phrase on X.

Usage:
  python3 seed-post.py <phrase> [options]

Examples:
  python3 seed-post.py "bitcoin"
  python3 seed-post.py "bitcoin" --graph --annual
  python3 seed-post.py "bitcoin" --shares 5
  python3 seed-post.py "bitcoin" --after 2009-01-01 --before 2010-01-01

Options:
  --graph, -g          Growth timeline (mentions over time)
  --annual             Calendar-year growth windows
  --window DUR         Growth window size: '7d', '30d', '3m', '1y'
  --shares N           First N mentions after the seed post (7-day window)
  --after DATE         Only search from this date (YYYY-MM-DD, inclusive)
  --before DATE        Only search before this date (YYYY-MM-DD, exclusive)
  --include-retweets   Count reposts as mentions (default: originals only)
  --max-requests N     Stop after N API requests (default 250)
  --delay SECONDS      Pause between requests (default 1.1)
  --json, -j           Machine-readable output
  --help, -h           Show this help

Auth: set X_BEARER_TOKEN in the environment or in a .env file.
"""


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Find the first mention of a phrase on X", add_help=True)
    parser.add_argument("phrase", nargs="?", help="Phrase or X search query")
    parser.add_argument("--graph", "-g", action="store_true")
    parser.add_argument("--json", "-j", action="store_true")
    parser.add_argument("--annual", action="store_true")
    parser.add_argument("--window", metavar="DURATION")
    parser.add_argument("--shares", type=int, default=0, metavar="N")
    parser.add_argument("--after", metavar="YYYY-MM-DD")
    parser.add_argument("--before", metavar="YYYY-MM-DD")
    parser.add_argument("--include-retweets", action="store_true")
    parser.add_argument("--max-requests", type=int, default=DEFAULT_MAX_REQUESTS,
                        metavar="N")
    parser.add_argument("--delay", type=float, default=DEFAULT_DELAY, metavar="SECONDS")
    return parser


def main(argv: list | None = None) -> int:
    args = build_parser().parse_args(argv)

    if not args.phrase:
        print(OPTIONS_TEXT)
        return 0

    phrase = args.phrase.strip()
    if len(phrase) < 2:
        print("error: phrase must be at least 2 characters", file=sys.stderr)
        return 1
    if re.search(r"\b(since|until):", phrase):
        print("error: use --after/--before instead of since:/until:", file=sys.stderr)
        return 1

    for flag in ("after", "before"):
        val = getattr(args, flag)
        if val:
            if not re.match(r"^\d{4}-\d{2}-\d{2}$", val):
                print(f"error: --{flag} must be YYYY-MM-DD, got '{val}'", file=sys.stderr)
                return 1
            try:
                date_epoch(val)
            except ValueError:
                print(f"error: --{flag} is not a real date: '{val}'", file=sys.stderr)
                return 1

    window_days = None
    if args.window:
        window_days = parse_window_duration(args.window)
        if window_days is None:
            print(f"error: --window must be like '30d', '3m', or '1y', got '{args.window}'",
                  file=sys.stderr)
            return 1

    def log(msg: str) -> None:
        print(msg, file=sys.stderr)

    try:
        client = XClient(load_token(), delay=args.delay,
                         max_requests=args.max_requests, log=log)
        result = find_seed_post(
            client, phrase, growth=args.graph, after_date=args.after,
            before_date=args.before, window_days=window_days, annual=args.annual,
            shares_count=args.shares, include_retweets=args.include_retweets, log=log)
    except ApiError as err:
        print(f"error: {err}", file=sys.stderr)
        return 2

    result["usage"] = {"requests": client.requests, "posts_read": client.posts_read}
    log(f"API usage: {client.requests} requests, {client.posts_read} posts read")

    if args.json:
        print(json.dumps(result, indent=2, default=str))
    elif result.get("found"):
        print(format_og_post(result["og_post"], phrase))
        if result.get("early_shares"):
            print(format_early_shares(result["early_shares"]))
        if result.get("growth"):
            print(format_growth(result["growth"]))
    else:
        print(f'\n  No seed post found for "{phrase}".\n')
    return 0


if __name__ == "__main__":
    sys.exit(main())

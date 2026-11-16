"""Tests for seed-post.py against an in-process fake X API server."""

import importlib.util
import json
import threading
import unittest
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

SCRIPT = Path(__file__).resolve().parent.parent / "scripts" / "seed-post.py"
spec = importlib.util.spec_from_file_location("seed_post", SCRIPT)
sp = importlib.util.module_from_spec(spec)
spec.loader.exec_module(sp)


def epoch(y, m, d, h=0, mi=0, s=0):
    return int(datetime(y, m, d, h, mi, s, tzinfo=timezone.utc).timestamp())


def stamp(e):
    return datetime.fromtimestamp(e, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.000Z")


class FakeX:
    """Serves /2/tweets/search/all and /2/tweets/counts/all from a post list."""

    def __init__(self, posts, page_cap=500):
        self.posts = sorted(posts, key=lambda p: p["t"])
        self.calls = []
        self.fail_with = None
        outer = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def do_GET(self):
                url = urlparse(self.path)
                q = {k: v[0] for k, v in parse_qs(url.query).items()}
                outer.calls.append((url.path, q))
                if self.headers.get("Authorization") != "Bearer good":
                    return self._send(401, {"title": "Unauthorized"})
                if outer.fail_with:
                    return self._send(outer.fail_with, {"title": "nope", "detail": "x"})
                lo = sp.parse_iso(q["start_time"])
                hi = sp.parse_iso(q["end_time"])
                hits = [p for p in outer.posts if lo <= p["t"] < hi]
                if url.path.endswith("/search/all"):
                    # Real search returns newest first.
                    hits = sorted(hits, key=lambda p: p["t"], reverse=True)
                    n = min(int(q.get("max_results", 10)), page_cap)
                    off = int(q.get("next_token", 0))
                    page = hits[off:off + n]
                    meta = {"result_count": len(page)}
                    if off + n < len(hits):
                        meta["next_token"] = str(off + n)
                    data = [{"id": p["id"], "text": p.get("text", "x"),
                             "created_at": stamp(p["t"]), "author_id": "u1",
                             "public_metrics": {"like_count": 3, "retweet_count": 1,
                                                "reply_count": 0, "quote_count": 0,
                                                "impression_count": 9}}
                            for p in page]
                    body = {"meta": meta}
                    if data:
                        body["data"] = data
                        body["includes"] = {"users": [{"id": "u1", "username": "alice",
                                                       "name": "Alice"}]}
                    return self._send(200, body)
                days = {}
                for p in hits:
                    days[p["t"] // 86400] = days.get(p["t"] // 86400, 0) + 1
                data = [{"start": stamp(d * 86400), "end": stamp(d * 86400 + 86400),
                         "tweet_count": c} for d, c in sorted(days.items())]
                return self._send(200, {"data": data, "meta": {"total_tweet_count": len(hits)}})

            def _send(self, code, body):
                raw = json.dumps(body).encode()
                self.send_response(code)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

        self.server = HTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.server.server_port}/2"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def close(self):
        self.server.shutdown()
        self.server.server_close()

    def client(self, token="good", **kw):
        kw.setdefault("delay", 0)
        kw.setdefault("log", lambda m: None)
        return sp.XClient(token, base_url=self.url, **kw)


def make_posts(times):
    return [{"id": str(1000 + i), "t": t} for i, t in enumerate(times)]


class FindFirstPost(unittest.TestCase):
    def test_finds_earliest_in_sparse_range(self):
        first = epoch(2009, 1, 11, 3, 33, 52)
        fx = FakeX(make_posts([first, epoch(2011, 5, 1), epoch(2020, 1, 1)]))
        self.addCleanup(fx.close)
        c = fx.client()
        got = sp.find_first_post(c, '"bitcoin" -is:retweet', sp.X_LAUNCH, epoch(2026, 11, 1))
        self.assertEqual(got["created_epoch"], first)
        self.assertEqual(got["author"]["username"], "alice")
        self.assertLess(c.requests, 40)

    def test_finds_earliest_in_dense_range_with_small_pages(self):
        base = epoch(2012, 6, 1)
        times = [base + i * 37 for i in range(400)]
        fx = FakeX(make_posts(times), page_cap=10)
        self.addCleanup(fx.close)
        c = fx.client()
        got = sp.find_first_post(c, "x", sp.X_LAUNCH, epoch(2026, 11, 1))
        self.assertEqual(got["created_epoch"], base)

    def test_same_second_tie_breaks_on_lowest_id(self):
        t = epoch(2014, 2, 2, 2, 2, 2)
        posts = [{"id": "5000", "t": t}, {"id": "4000", "t": t}, {"id": "9000", "t": t + 50}]
        fx = FakeX(posts)
        self.addCleanup(fx.close)
        got = sp.find_first_post(fx.client(), "x", sp.X_LAUNCH, epoch(2026, 11, 1))
        self.assertEqual(got["id"], "4000")

    def test_no_posts_returns_none(self):
        fx = FakeX([])
        self.addCleanup(fx.close)
        self.assertIsNone(sp.find_first_post(fx.client(), "x", sp.X_LAUNCH, epoch(2026, 11, 1)))

    def test_post_in_last_second_of_range(self):
        hi = epoch(2026, 11, 1)
        fx = FakeX(make_posts([hi - 1]))
        self.addCleanup(fx.close)
        got = sp.find_first_post(fx.client(), "x", sp.X_LAUNCH, hi)
        self.assertEqual(got["created_epoch"], hi - 1)


class ClientBehavior(unittest.TestCase):
    def test_bad_token_gives_clear_error(self):
        fx = FakeX([])
        self.addCleanup(fx.close)
        with self.assertRaises(sp.ApiError) as ctx:
            fx.client(token="bad").search("x", sp.X_LAUNCH, epoch(2026, 1, 1))
        self.assertIn("X_BEARER_TOKEN", str(ctx.exception))

    def test_403_mentions_full_archive(self):
        fx = FakeX([])
        self.addCleanup(fx.close)
        fx.fail_with = 403
        with self.assertRaises(sp.ApiError) as ctx:
            fx.client().search("x", sp.X_LAUNCH, epoch(2026, 1, 1))
        self.assertIn("Full-archive", str(ctx.exception))

    def test_request_budget_enforced(self):
        fx = FakeX(make_posts([epoch(2010, 1, 1), epoch(2011, 1, 1)]), page_cap=10)
        self.addCleanup(fx.close)
        c = fx.client(max_requests=1)
        c.search("x", sp.X_LAUNCH, epoch(2026, 1, 1))
        with self.assertRaises(sp.BudgetExceeded):
            c.search("x", sp.X_LAUNCH, epoch(2026, 1, 1))

    def test_missing_token_raises(self):
        import os
        old = os.environ.pop("X_BEARER_TOKEN", None)
        orig = sp.ENV_FILE_CANDIDATES
        sp.ENV_FILE_CANDIDATES = []
        try:
            with self.assertRaises(sp.ApiError):
                sp.load_token()
        finally:
            sp.ENV_FILE_CANDIDATES = orig
            if old is not None:
                os.environ["X_BEARER_TOKEN"] = old


class GrowthAndShares(unittest.TestCase):
    def test_count_window_sums_days(self):
        t = epoch(2015, 3, 1)
        fx = FakeX(make_posts([t, t + 10, t + 86400 * 3]))
        self.addCleanup(fx.close)
        n = fx.client().count_window("x", t, t + 86400 * 10)
        self.assertEqual(n, 3)

    def test_scan_growth_annual(self):
        posts = make_posts([epoch(2015, 3, 1), epoch(2015, 4, 1), epoch(2016, 1, 5)])
        fx = FakeX(posts)
        self.addCleanup(fx.close)
        rows = sp.scan_growth(fx.client(), "x", epoch(2015, 3, 1), epoch(2016, 6, 1),
                              annual=True)
        self.assertEqual([(r["label"], r["count"]) for r in rows],
                         [("2015", 2), ("2016", 1)])

    def test_early_shares_excludes_seed_and_orders(self):
        t = epoch(2015, 3, 1)
        fx = FakeX(make_posts([t, t + 100, t + 50, t + 9000]))
        self.addCleanup(fx.close)
        seed_id = "1000"
        got = sp.earliest_after(fx.client(), "x", t, t + 86400, 2, seed_id)
        self.assertEqual([p["created_epoch"] for p in got], [t + 50, t + 100])
        self.assertNotIn(seed_id, [p["id"] for p in got])


class QueryAndWindows(unittest.TestCase):
    def test_plain_phrase_is_quoted(self):
        self.assertEqual(sp.build_query("hello world"), '"hello world" -is:retweet')

    def test_operator_query_is_grouped(self):
        self.assertEqual(sp.build_query("from:jack lang:en"), "(from:jack lang:en) -is:retweet")

    def test_include_retweets(self):
        self.assertEqual(sp.build_query("hello", include_retweets=True), '"hello"')

    def test_window_duration(self):
        self.assertEqual(sp.parse_window_duration("3m"), 90)
        self.assertIsNone(sp.parse_window_duration("0d"))
        self.assertIsNone(sp.parse_window_duration("abc"))

    def test_long_history_falls_back_to_years(self):
        w = sp.build_windows(epoch(2009, 1, 1), epoch(2026, 11, 1))
        self.assertEqual(w[0][0], "2009")
        self.assertLessEqual(len(w), sp.MAX_AUTO_WINDOWS)


class CliOutput(unittest.TestCase):
    def test_format_cards_render(self):
        fx = FakeX(make_posts([epoch(2015, 3, 1)]))
        self.addCleanup(fx.close)
        res = sp.find_seed_post(fx.client(), "hello", growth=True, annual=True,
                                after_date="2015-01-01")
        self.assertTrue(res["found"])
        card = sp.format_og_post(res["og_post"], "hello")
        self.assertIn("SEED POST FOUND", card)
        self.assertIn("@alice", card)
        widths = {len(line) for line in card.splitlines()}
        self.assertEqual(len(widths), 1)
        self.assertIn("GROWTH TIMELINE", sp.format_growth(res["growth"]))


if __name__ == "__main__":
    unittest.main()

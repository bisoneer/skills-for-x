---
name: seed-post
description: "Find the first mention of any phrase on X using the official API."
author: https://github.com/bisoneer
license: MIT
platforms: [linux, macos]
prerequisites:
  commands: [python3]
  env_file: .env (X_BEARER_TOKEN)
---

# seed-post: find the first mention of any phrase on X

Given a phrase, find the earliest matching post on X, with an optional growth timeline and early mentions. Uses the X API v2 full-archive endpoints.

## Requirements

- `python3` >= 3.10
- `X_BEARER_TOKEN` in the environment or `.env`, on a plan with full-archive search

## Run

```bash
python3 scripts/seed-post.py "<phrase>" [--graph] [--annual] [--window 3m] [--shares N] [--after YYYY-MM-DD] [--before YYYY-MM-DD] [--json]
```

## Rules for agents

1. Start narrow. Pass `--after` and `--before` when you have any idea of the era. It saves requests.
2. Set `--max-requests` when running unattended. The default is 250.
3. Use `--json` and read `og_post`, `growth`, `early_shares`, `usage`.
4. A plain phrase is searched as an exact phrase. Operator queries pass through unchanged.
5. Retweets are excluded unless `--include-retweets` is set.
6. Report the `usage` block (requests, posts read) with the result.
7. On 401 or 403, stop and tell the user. Don't retry.

## Output (--json)

```
found, phrase, query,
og_post { id, text, created_at, author{username,name}, metrics{likes,reposts,replies,quotes,views}, url },
growth [ { label, since, until, count, date_range } ],
early_shares [ post, ... ],
usage { requests, posts_read }
```

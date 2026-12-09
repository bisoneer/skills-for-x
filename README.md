# skills-for-x

Standalone tools for mining X's full archive. Each skill is self-contained, open source, and built on the official X API.

## Skills

| Skill | What it does |
|-------|-------------|
| [seed-post](seed-post/) | Find the first mention of any phrase on X. Time-range binary search, growth timeline, early mentions |

More skills coming.

## Requirements

- Python 3.10 or newer. Standard library only.
- An X API bearer token (`X_BEARER_TOKEN`) on a plan that includes the endpoints each skill uses. Each skill's README lists them.

## Quick start

```bash
git clone https://github.com/bisoneer/skills-for-x.git
cd skills-for-x/seed-post
cp .env.example .env
python3 scripts/seed-post.py "bitcoin"
```

Add your token to `.env` before the last step.

## Using a skill with an agent

Each skill folder has a `SKILL.md` with usage rules and output schema. Point your agent at it.

## License

MIT. See [LICENSE](LICENSE).

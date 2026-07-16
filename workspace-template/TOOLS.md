# TOOLS.md - Local Notes

This file is for setup-specific details that are unique to your environment.
Think of it as a cheat sheet for the agent — paths, device names, credentials hints,
SSH aliases, anything that would otherwise require asking you every time.

## System Info

- **OS:** [e.g. Ubuntu 24.04 / macOS 14 / Windows 11]
- **Package manager:** [e.g. apt, brew, winget]
- **Shell:** [e.g. bash, zsh, fish]

## Key Paths

- **Projects:** [e.g. ~/projects/]
- **Downloads:** [e.g. ~/Downloads/]
- **Config files:** [e.g. ~/.config/]

## Tools & Services

List tools the agent should know about:

```
- docker — installed, runs rootless
- git — configured with your GitHub account
- node v20 — managed via nvm
```

## Job monitor

The agent fetches job postings and stores them in a local SQLite database: `~/.helix/jobs.db`.
Tables include: `jobs`, `scores`, `companies`, `runs`.
Digests are sent to the owner, referencing candidates by `#id`.

Example read-only queries:
```bash
sqlite3 ~/.helix/jobs.db "SELECT * FROM jobs WHERE id=123"
sqlite3 ~/.helix/jobs.db "SELECT id, title FROM jobs WHERE user_state='new' LIMIT 5"
```

**Important**: State changes (like dismissing a job) should go through the `/jobs dismiss <id>` Discord command (or `PATCH /api/jobs/<id>/state`), not ad-hoc `UPDATE`s to the database.

## Notes

Add anything else the agent should know about your specific setup:

- [Example: "I can't sudo — ask me to run sudo commands manually"]
- [Example: "The dev server runs on port 3000"]
- [Example: "WiFi adapter sometimes shows disconnected cosmetically — connection is fine"]

---

_Keep this accurate. Stale info here causes confusion._

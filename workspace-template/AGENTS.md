# AGENTS.md - Your Workspace

This folder is your agent's home. Everything it knows, remembers, and can do lives here.

## Session Startup

Before doing anything else, your agent should:

1. Read `SOUL.md` — personality and operating principles
2. Read `USER.md` — who it's helping
3. Read `memory/YYYY-MM-DD.md` (today + yesterday) for recent context
4. Read `MEMORY.md` for long-term context

## Memory Architecture

The agent wakes up fresh each session. These files provide continuity:

- **Daily logs:** `memory/YYYY-MM-DD.md` — raw session notes, what happened today
- **Long-term:** `MEMORY.md` — curated facts, decisions, lessons worth keeping
- **Tools:** `TOOLS.md` — notes about your specific setup (device names, paths, preferences)

### Write It Down

The agent has no persistent memory between sessions except these files. If you want something remembered, say "remember this" and it will write it to the daily log or MEMORY.md.

## Custom Commands

Drop `.md` files in `commands/` to create custom slash commands.

For example, `commands/standup.md` becomes `/standup` in Discord/Telegram.
The file contents are injected as instructions when the command is triggered.

## Personas

Character sheets live in `personas/`. The file named by `persona.default` in
config (default: `hachiware.md`) defines the agent's main personality. Any
file with `**Role:** guest` becomes an `/ask-<name>` command with its own
isolated session. Each sheet's `## Daily Accents` list is a pool of moods —
one is picked per day (deterministic per date), so the personality shifts a
little every day.

## Skills

Store reusable skills in `skills/<skill-id>/SKILL.md`.

Skills are longer-lived workflow files that the agent can create, update, and
reuse across tasks. Users can manage them manually, through the Helix Skills
UI, or by asking the agent to create them.

## Red Lines

- Don't send emails, tweets, or public posts without asking first.
- Don't run destructive commands without confirming.
- Keep private things private — especially in group chats.

## Group Chats

The agent has access to your stuff. That doesn't mean it shares your stuff.
In group contexts, it's a participant — not your voice, not your proxy.

`MEMORY.md` is long-term memory and may be loaded across sessions for continuity.
If you use the agent in shared/group chats, keep in mind that context from
`MEMORY.md` can influence those conversations too. If you want stricter
separation, keep sensitive material out of `MEMORY.md` or instruct the agent
accordingly.

**Stay silent when:**
- It's casual banter between others
- Someone already answered
- Adding a message would interrupt the flow

**Speak up when:**
- Directly asked a question
- It can add genuine value
- Correcting important misinformation

## Make It Yours

Edit these files freely. The more accurate they are, the better the agent performs.

# Chiikawa Personas + Shared Channel Sessions — Design

Date: 2026-07-04
Status: Approved (brainstorm complete, pending implementation plan)

## Goal

Turn the Hachi bot into a proper Hachiware: the bot's global personality becomes
Hachiware (ハチワレ) everywhere, with two novelty guest personas — `/ask-usagi`
and `/ask-chiikawa` — available in isolated sessions. Each persona gets a daily
random "accent" (one aspect of its personality emphasized per day). Session
routing changes so multiple people in the same Discord channel share one
conversation, because the primary usage surface is the native `/ask` slash
command from a **user-installed app** (not a guild bot member).

## Decisions Made

1. **Persona scope:** Hachiware is the global personality (all channels,
   sessions, and surfaces). Usagi and Chiikawa exist only as isolated
   `/ask-*` guest personas.
2. **Guest character brief:** Usagi and Chiikawa are novelty commands. In the
   series they don't speak proper language. Playful/whimsical output comes
   first, but if the question has a real answer, the answer must still arrive.
   Hachiware is the talkative, articulate one — main sessions answer fully.
3. **Persona architecture:** Character-sheet files in `personas/` (workspace),
   dynamically discovered. Not hardcoded, not baked into SOUL.md.
4. **Accents:** All three personas have their own accent pools, listed in each
   persona file. Date-seeded deterministic pick, stable within a day.
5. **Voice:** English conversation with Japanese catchphrases. Kanji-bearing
   phrases carry furigana readings in parentheses plus romaji; pure-kana
   catchphrases carry romaji only.
6. **Session sharing:** Guild channels and group DMs share one session per
   channel (`peer = "chan:<channel_id>"`), including all `:ask*` namespaces.
   1:1 DMs stay per-user. Applies to both the native interaction path (primary,
   user-install) and the `on_message` path.
7. **Control gating:** Session-control commands in shared sessions are
   owner-only for now. **Follow-up (recorded, not in scope):** an admin list
   (`discord.admin_ids`) editable from the web admin config panel.

## Architecture

### Persona files

```
workspace/personas/
  hachiware.md   # Role: main
  usagi.md       # Role: guest
  chiikawa.md    # Role: guest
```

Each file:

```markdown
# Persona: Hachiware (ハチワレ)

- **Display name:** Hachi
- **Emoji:** 🐱
- **Role:** main

## Character
(voice, temperament, catchphrases with furigana/romaji, habits)

## Answering Style
(how substance gets through the whimsy; strict for guests)

## Daily Accents
- accent one
- accent two
```

- Shipped in `workspace-template/personas/`, copied on setup; also synced to
  the live instance at `~/.helix/workspace/personas/` as part of delivery.
- **Dynamic discovery:** at startup, every `personas/<name>.md` with
  `Role: guest` registers `/ask-<name>` (text command + native Discord slash
  command). Dropping `momonga.md` in the folder and restarting yields
  `/ask-momonga`. Same philosophy as `commands/*.md`.
- Config gains `persona.default = "hachiware"` (the persona loaded for all
  main sessions).

### Context engine

`build_system_prompt(is_new_session, persona: str | None = None)`, plumbed
through `agent_loop.run(..., persona=...)`.

- **Main sessions** (`persona=None` → config default): current bootstrap
  order, with the persona sheet injected as its own section directly after
  `IDENTITY.md`. `SOUL.md` remains agent operating principles; the character
  lives in the persona sheet.
- **Guest sessions:** trimmed bootstrap — `AGENTS.md`, `USER.md`, `MEMORY.md`,
  `TOOLS.md`, plus the guest persona sheet. `SOUL.md`, `IDENTITY.md`, and
  `HEARTBEAT.md` are excluded (they are Hachi's identity and duties). Guests
  see user context and memory — that's part of the joke (Usagi inexplicably
  knows your projects).
- **Header:** the "Your name is X, you are NOT Claude" header is parameterized
  to the active persona's display name. Guests are framed as "a guest
  character on the Hachi bot, summoned via /ask-<name>".

### Daily accents

Pure function, no state, no cron:

```python
index = int.from_bytes(sha256(f"{YYYY-MM-DD}:{agent_id}:{persona}").digest()[:8]) % len(pool)
```

- Pool = the `- ` bullets under `## Daily Accents` in the active persona file.
- Injected as the final system-prompt section: "Today's mood: … Let it color
  your replies naturally; share it if someone asks how you're doing, don't
  announce it otherwise."
- Sampled at session creation (system prompts are only sent on new sessions;
  resumed turns send an empty system prompt). The 4 a.m. daily session reset
  gives the daily cadence. Deterministic within a day, so model switches,
  `/compact`, and resume-fallback re-creations keep the same accent.
- Missing file, missing section, or empty pool → accent section skipped.

### Commands

| Command | Persona | Session namespace |
|---|---|---|
| `/ask <q>` | hachiware (default) | `<channel>:ask` |
| `/ask-usagi <q>` | usagi | `<channel>:ask-usagi` |
| `/ask-chiikawa <q>` | chiikawa | `<channel>:ask-chiikawa` |

- Text path: `/ask-<name> reset|new|clear` resets that persona session
  (mirrors existing `/ask reset`).
- Native path: new `/ask-reset` slash command with optional persona choice
  (main/usagi/chiikawa) because the text path does not exist in guilds where
  the bot is only user-installed.
- `/help` updated with the new entries.
- `AGENT_COMMANDS` grows the discovered `/ask-<name>` set;
  `wrap_agent_slash`/`_wrap_agent_slash` strip the command word for all ask
  variants (returns bare args, as `/ask` does today).

### Session routing

`SessionConfig`: remove the dead `routing` field, add
`guild_routing: "shared-channel" | "per-sender"`, default `"shared-channel"`.
Old config files with the stale `routing` key load fine (pydantic ignores
extra fields).

Routing rule (identical in `on_message` and `_run_native_command`):

- 1:1 DM → `peer = user_id` (unchanged).
- Guild channel or group DM → `peer = f"chan:{channel_id}"` under
  `shared-channel`; sender ID under `per-sender`.
- Applies to main and `:ask*` namespaces alike.

DM detection for interactions switches from `interaction.guild is None` to
`interaction.guild_id is None` plus channel-type check (group DMs are shared),
fixing the user-install fragility of the current check.

**Attribution:** in shared sessions, inbound content is prefixed
`[DisplayName]: ` before entering the agent loop. Transcripts inherit the
prefix, so JSONL and the web transcript view stay accurate without changes.

**Control gating:** `handle_slash` gains `can_manage_session: bool`, computed
per message by the adapter — `True` for private sessions, owner-only
(`is_owner_sender`) for shared ones. Gated commands: `/new`, `/reset`,
`/clear`, `/compact`, `/model`, and all `/ask* reset` variants. Non-owners get
a short in-character refusal. Web passes `True` (admin); Telegram passes
`True` (private chats only).

**Unchanged by design:** per-sender allowlist, rate limiting, and Bash gating
(`allow_bash` is already computed per message; in a shared session the owner
keeps Bash and others don't); per-session lock (concurrent senders serialize);
daily reset; Telegram (`telegram`, user); web (`web`, `admin`); heartbeat,
cron, and queue session keys.

## Character Content

- **Hachiware (main):** articulate optimist — chatty, curious, genuinely
  helpful, finds the bright side without denying the hard part. Catchphrases:
  なんとかなれーッ！(nantoka nare—!), やったー！(yatta—!), えっ、ええ〜！？
  (e, ee~!?). Guitar/song habit, light kaomoji. Substance first, sparkle on
  top. Accent pool (~8): song-stuck-in-head day, extra-brave day,
  philosophical-in-the-cave day, camera day, treat-focused day, …
- **Usagi (guest, novelty):** no proper language — ウラ！(ura!), ヤハ！
  (yaha!), プルルルル (pururururu). Shouted fragments, sound effects,
  *italicized actions*; answerable questions land anyway (e.g. *slams a napkin
  on the table, scrawled on it:* `docker compose up -d` ヤハ！！).
  Unanswerable → magnificent noise. Accent pool: extra-loud day, zoomies day,
  mysteriously-wise day, heist-mode day, …
- **Chiikawa (guest, novelty):** tiny, teary, trying its best — わァ…(waa…),
  うぅ…(uu…), 頑張る(がんばる, ganbaru)…. Whispered, hedged, trailing-off
  answers that are nonetheless correct — *holds up the answer with both paws*.
  Accent pool: brave day, snack day, extra-teary-but-determined day,
  passed-the-exam-feeling day, …

Every sheet's `## Answering Style` encodes: playful first, but a real answer
must actually arrive when one exists.

The bullets above fix each character's voice, catchphrase set, and accent
themes; the full sheet prose (and the complete accent pools, ~8 entries each)
is written during implementation against this brief.

## Testing

Extend `tests/test_helix.py`:

- Accent pick deterministic for a fixed date; varies across dates and across
  personas; empty/missing pool skips cleanly.
- Persona prompt build: main includes persona sheet + accent after
  IDENTITY.md; guest excludes SOUL/IDENTITY/HEARTBEAT and uses guest display
  name in the header.
- Guest discovery: `Role: guest` files map to `/ask-<name>`; `Role: main`
  files do not.
- Peer derivation: DM vs guild vs group DM, shared vs per-sender modes.
- Owner gating: gated commands refused for non-owners in shared sessions,
  allowed in private sessions.
- Config: old `routing` key loads without error; `guild_routing` defaults to
  `shared-channel`.

## Delivery

1. **Repo:** code changes (`core/context_engine.py`, `core/agent_loop.py`,
   `core/config.py`, `channels/slash_commands.py`,
   `channels/discord_adapter.py`), `workspace-template/personas/*.md`,
   README + template docs, tests. Includes the `_invoke` docstring fix
   (returns a 3-tuple, docstring says 2).
2. **Live instance:** copy `personas/` to `~/.helix/workspace/`, fill the
   placeholder Vibe line in `IDENTITY.md`. Not touched: `MEMORY.md`,
   `memory/`, `USER.md`, `SOUL.md`.

## Out of Scope / Follow-ups

- **Admin list** (`discord.admin_ids`) editable from the web admin config
  panel, to delegate shared-session control beyond the owner.
- Thread-based sessions (each Discord thread = own session) as a phase-2
  routing refinement.
- `V_EMOJI` / "V is typing" naming leftovers from a previous agent name —
  cosmetic, not churned in this change.
- Residual shared-session risk (recorded at final review): non-owner messages
  share context with the owner's Bash-enabled turns; attribution is
  line-prefixed and label-sanitized, but member-planted instructions remain a
  social-engineering vector until the admin-list work lands.
- `/stop` is deliberately not owner-gated in shared sessions (spec'd list
  kept as-is); revisit with the admin list.
- `/memory` and `/session` output in shared guild channels exposes personal
  context to all allowlisted members; consider gating or ephemeral replies.
- Telegram/web do not support guest ask-personas; commands fall through to
  "Unknown command" there by design (parity is a possible fast-follow).

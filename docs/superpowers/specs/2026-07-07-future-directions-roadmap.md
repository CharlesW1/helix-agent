# Helix / Hachi — Future Directions Roadmap

Date: 2026-07-07
Status: Groundwork — directions captured for future sessions to turn into specs.

## Context

The bot ("Hachi", global persona Hachiware, with `/ask-usagi` and `/ask-chiikawa`
guest personas) is currently a **for-fun** project. This roadmap captures where
it could go, written so any future session — on any model — can pick up an item
and take it through the normal design → plan → implementation cycle.

## Guiding constraints (read these before picking an item)

These shape which directions are cheap vs. expensive, and which are even possible
on today's setup:

1. **Primary surface is the user-installed `/ask`.** The bot is usually *not* a
   guild member — it's a user-install app invoked via native `/ask`. Some classic
   bot tricks (emoji reactions, rotating presence/status, webhook identities) only
   work where Hachi is installed as a real bot member in a server. Every item
   below is tagged **[user-install]** (works on the primary surface today) or
   **[guild-member]** (needs Hachi added to the server as a bot).
2. **Whimsy is mostly reactive.** Preference is for charm that lives in responses,
   commands, and easter eggs. Ambient/scheduled LLM activity burns Claude
   subscription usage on a timer, so it stays rare/manual unless explicitly chosen.
3. **Audience is small and that's fine.** Primarily the owner, used in channels
   where friends can see replies. The goal is more whimsy and depth, not more
   users. Multi-user scaling is a study (see appendix), not a build target.
4. **Personas are just files.** `workspace/personas/*.md` are auto-discovered by
   [core/persona.py](../../../core/persona.py). New characters and accents are the
   single cheapest form of new content.
5. **Guest personas run in isolated sessions.** In a shared channel, `/ask`,
   `/ask-usagi`, and `/ask-chiikawa` each resolve to a *separate* session (keyed by
   a per-command channel suffix like `discord_guild:ask-usagi`), all sharing the
   same channel `peer`. "Shared" means *across people*, not *across personas* —
   Usagi cannot see what Hachiware just said. Deliberately breaking that isolation
   is what "inter-persona awareness" below would do.

---

## Cluster 1 — Grow the cast & the theater between them

- **More guest personas** [user-install] — Momonga, Kuri-Manjuu, Shisa, Rakko,
  etc. Each is a new character sheet in `personas/`, auto-discovered. Cheapest
  possible content.
- **`/ask-everyone`** [user-install] — all personas answer the same question in
  character within one response. Very demoable; a single LLM call.
- **Inter-persona awareness** [user-install] — give a guest session a read-only
  peek at the main session's recent transcript so Usagi *can* reference what
  Hachiware said. This intentionally breaks the isolation described in constraint
  5; scope it carefully (read-only, recent-N messages).

## Cluster 2 — Chiikawa ritual commands (reactive, date-seeded)

Reuse the date-seeded deterministic pick already built for daily accents
([core/persona.py](../../../core/persona.py) `pick_accent`).

- **`/omikuji`** [user-install] — daily fortune, per-user, deterministic per day.
  Can be non-LLM (precomputed pool) or one cheap call.
- **`/labor`** [user-install] — weed-pulling / sirloin-lore flavored "what should
  I work on today" draw.
- **Accent reveal** [user-install] — Hachi announces its daily accent on the first
  message of the day ("today is camera day! 📷"), making the existing accent
  system *visible* instead of silent.

## Cluster 3 — Lore that accumulates (the "alive" feeling, still reactive)

- **Hachi's diary** [user-install] — after notable conversations, Hachi appends a
  tiny in-character entry to `memory/diary.md`; a `/diary` command reads recent
  entries. Friends' interactions become lore over time.
- **Running jokes / friend memory** [user-install] — persona-scoped memory so
  Hachi remembers who said what, in character. Interacts with the group-scale
  study (appendix) if friends ever start using it.

## Cluster 4 — Guild-member-only polish (needs bot presence)

- **Webhook persona identities** [guild-member] — Usagi and Chiikawa post with
  their own name/avatar so they look like separate bots. Biggest visual payoff of
  the whole list.
- **Emoji reactions & status rotation** [guild-member] — free, non-LLM ambient
  presence ("⛏️ mining" status, 🍡 reactions) that doesn't touch the LLM budget.

## Cluster 5 — Random encounters (favorite cheap-whimsy item)

The Chiikawa world runs on random events, and this fits "mostly reactive" because
it piggybacks on messages already being sent.

- **Rare persona barge-in** [user-install] — small dice roll on a regular reply;
  e.g. ~2% chance Usagi interrupts ("ウラ！") before Hachi finishes. Prompt-level
  instruction, no extra LLM call.
- **Encounter flavors** [user-install] — rare kimera sighting, Hachi finds a
  treat, sudden rainstorm. Surprise without any cron/ambient spend.

## Cluster 6 — "Ask Hachi about this" message context menu

- **Right-click → Apps → command** [user-install] — Discord user-install apps
  support message context-menu commands. Friends could right-click any message and
  pick "Ask Hachi" / "Hachi reacts." Works on the primary surface today, no guild
  membership, and it's the most natural way for friends-who-dabble to touch the bot
  without learning commands.

## Cluster 7 — Collaborative story mode

- **`/adventure`** [user-install] — a short choose-your-own-adventure episode in
  the Chiikawa world. Anyone in the channel replies with choices; Hachi narrates.
  Reactive (only advances on a reply). Builds directly on the shared-channel
  sessions already shipped — the hard part is done. This is the feature that turns
  observers into participants.

## Cluster 8 — Nihongo-sensei angle

- **`/kotoba`** [user-install] — date-seeded word-of-the-day (reuses accent
  machinery), or Hachi explains the grammar behind a catchphrase on request. The
  furigana/romaji convention already specced is half a tutor already; very
  on-character for the articulate Hachiware.

## Cluster 9 — Persona workshop

- **Persona interview** [user-install] — Hachi interviews the owner (or a friend)
  and writes a new persona sheet into `personas/`. Character creation itself
  becomes a fun conversation; the loader already auto-discovers the resulting file,
  so the plumbing exists.

## Cluster 10 — Assets & cross-surface dressing

- **Reaction images / sticker pack** [user-install] — a local folder of images;
  Hachi (or a cheap heuristic) attaches one when the mood fits. The file handler
  can already send attachments; pre-made assets = zero marginal LLM cost.
- **Chiikawa web-UI theme** [web] — a fifth theme in Hachiware blue/white with
  persona avatars in the chat view (four themes already ship).
- **Telegram persona parity** [telegram] — the adapter exists but persona work was
  Discord-first; bring the persona/accent experience to Telegram.

---

## Capability directions

### Multi-backend / fallback support (Codex)

The owner also has a Codex subscription and wants the bot to survive Claude usage
limits/outages and optionally offer GPT models as first-class choices. This is
larger than a whimsy item and has its own full design:

→ **[2026-07-07-multi-backend-fallback-design.md](2026-07-07-multi-backend-fallback-design.md)**

Summary: introduce a `Backend` protocol, add a `CodexBackend` shelling out to
`codex exec`, generalize per-session state so a session records *which* backend
owns it, and build a transcript-replay bridge so a manual `/model` switch or an
automatic failover primes the new backend and then resumes its own native session.
Four independently-shippable phases. Fun hook: guest personas could be *pinned* to
a backend ("Chiikawa thinks in GPT").

---

## Foundations (the ground the feature clusters stand on)

The clusters above are features; these are the foundations underneath them and the
operational reality of an always-on presence. Grounded against the current repo —
each is a real gap, not a hypothetical. Ranked by leverage. Recommended order:
Foundation 1 and 2 first (they sit directly under work already on this roadmap and
prevent rework); Foundation 3 is the top *operational* item but independent, so it
can wait without blocking anything.

### Foundation 1 — Memory architecture [foundational; unblocks Cluster 3]

Memory today is daily logs plus long-term files, with no per-user or per-persona
structure. Three Cluster 3 items (Hachi's diary, friend memory, per-persona memory)
all lean on it — building them piecemeal reworks the storage model twice. One
brainstorm on how memory gets **scoped** (global / per-persona / per-friend) and
**retrieved** pays for all of Cluster 3. Highest-leverage foundation. Ties into the
group-scale appendix's per-user-memory note.

### Foundation 2 — Persona voice regression / eval harness [protects the crown jewel]

There are ~79 tests but they cover *plumbing*: the persona **loader** is tested
(`TestPersonaLoader` parses fields), the persona **voice** is not. Normally fine —
except the multi-backend design deliberately routes personas through a *different
model* (Codex), and its own open question #3 asks whether Codex preserves
Hachiware's voice. That's the change most likely to silently degrade the thing the
project exists for, with nothing to catch it. Brainstorm a lightweight persona-output
eval: a fixed set of prompts, assert on voice markers (signature catchphrases, the
furigana/romaji convention, "the real answer still arrives"), snapshot and diff.
De-risks the whole Codex effort — do it alongside, ideally before, that work.

### Foundation 3 — Uptime / durability [top operational item]

The README states it plainly: no auto-start on reboot, and systemd/auto-restart
*breaks oauth* ("DO NOT DO THIS!!"). So a machine restart leaves Hachi silently dead
until the owner notices and re-runs `./start.sh`. For a bot whose entire value is
*reactive presence*, down = nothing, and there's no health-check or
restart-without-breaking-oauth story today. The brainstorm is interesting precisely
*because* the obvious fix (systemd) is off the table — what does a safe watchdog /
liveness check / owner-alert-on-death look like given the oauth constraint?

### Foundation 4 — Usage / cost observability & guardrails [pairs with multi-backend]

Reactive whimsy was chosen deliberately to control subscription usage, and the
multi-backend work adds a *second* metered backend (Codex). The backend already
extracts `modelUsage` per turn ([core/cli_backend.py](../../../core/cli_backend.py))
but nothing surfaces it — no "what did today cost," no budget guardrail. Much more
valuable *with* multi-backend, since you'll want per-backend attribution. Consider
sequencing this right after multi-backend phase 2.

### Foundation 5 — Backup / migration of `~/.helix` [protects accumulating value]

Memory, sessions, and lore are the "alive" history the whimsy items keep adding to,
and there's no backup/restore mechanism. Design complication worth planning around:
secrets are Fernet-encrypted with *machine-bound* keys, so a naive copy won't restore
on a new machine. Brainstorm what's backed up, what's portable, and what's
deliberately machine-locked. Protects everything Cluster 3 accumulates.

---

## Appendix — Group-scale study (not a build target)

If the friend group ever actually starts using Hachi, here's what would need
thought (recorded so a future session can pick it up, not something to build now):

- **Per-user memory** — today memory is largely owner-centric. Multi-user use wants
  per-sender memory files and a notion of "who is talking" that persists. Ties into
  Cluster 3 (friend memory).
- **Owner gating stays** — session-control commands in shared sessions are
  owner-only. The recorded follow-up is an admin list (`discord.admin_ids`) editable
  from the web admin config panel (noted in the Chiikawa personas design doc).
- **Tools/queues at group scale** — the existing task queue, richer tool access,
  and notifications were built with a single owner in mind. Multi-user would need
  per-user rate limits (some scaffolding exists in `SecurityConfig.rate_limit`) and
  a decision on whose queue is whose.
- **Per-community isolation** — currently out of scope (single server, small
  audience). If Hachi were ever installed across multiple servers/friend groups,
  sessions and memory would need a community dimension in their keys.

## How to use this roadmap

Pick any single item, run it through `superpowers:brainstorming` to produce a
focused design in `docs/superpowers/specs/`, then `superpowers:writing-plans` for
an implementation plan. Among the feature clusters, items tagged **[user-install]**
are the safest bets — they work on the primary surface today without adding Hachi as
a guild bot member. Before starting a Cluster 3 (lore) item or the multi-backend
work, do the matching **Foundation** brainstorm first (Foundation 1 for Cluster 3,
Foundation 2 for multi-backend) — they prevent rework rather than adding scope.

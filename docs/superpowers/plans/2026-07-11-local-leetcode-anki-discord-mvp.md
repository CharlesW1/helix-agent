# Local LeetCode Review via Anki + Discord — MVP Plan

**Status:** Draft for review — no implementation or Anki changes have been made.

**Related research:** [AI-composed review-session architecture](../specs/2026-07-11-anki-ai-session-research.md) evaluates the later-phase design in which a native Anki add-on builds AI-selected filtered-deck sessions while Anki keeps per-card scheduling authoritative.

**Decision:** Build this inside Helix as a small local study integration. Anki remains the sole scheduler and sync source of truth. Helix/Discord is a controlled local companion, not a second spaced-repetition engine.

## Outcome

Seed a dedicated Anki deck from the NeetCode 150 problem list, then let the existing private Helix Discord bot help the user inspect due-work and open the matching local Anki review flow. The first release deliberately uses text commands and Anki's native reviewer; Discord buttons and remote grading come only after the local AnkiConnect behavior is validated.

## Why this boundary

- Helix already has authenticated Discord handling, owner checks, native slash-command registration, and a plain-text command fallback. Native handlers are intentionally thin wrappers over `channels/slash_commands.py::handle_slash()`; the study commands should follow that same pattern.
- AnkiConnect exposes a local HTTP API for notes/decks/card lookup, while its documented answer operation (`guiAnswerCard`) answers the **currently displayed Anki reviewer card**. It is not a general remote scheduling API.
- Reimplementing Anki's scheduler from Discord would cause state drift. Keeping the review session in Anki preserves due dates, intervals, sync behavior, and recovery tools.
- This Mac is local-only for now. The bridge remains bound to `127.0.0.1`; no tunnel, public port, AnkiWeb password, or remote database is introduced.

## MVP user experience

1. Run a one-time, dry-run import preview for the NeetCode 150 catalog.
2. Approve the import. Helix creates/updates `Interview Prep::NeetCode 150` in the active `Charles` Anki profile.
3. Review in normal Anki. Cards prompt recall of a problem's pattern, key invariant, complexity, and common failure mode—not a copied LeetCode problem statement.
4. In Discord, use text commands initially:
   - `/leetcode status` — due/new counts and bridge health.
   - `/leetcode next` — title, category, link, and a compact recall prompt for one due card; **read-only**.
   - `/leetcode open` — opens the NeetCode deck in Anki's local reviewer.
   - `/leetcode find <query>` — look up a catalog item or Anki note.
   - `/leetcode import-preview` — show proposed create/update/skip counts before any mutation.
   - `/leetcode import-apply` — owner-only, explicit confirmation argument, idempotently writes the approved catalog.
5. Grade cards in Anki for the MVP. Discord remains useful as the discovery/reminder surface without duplicating scheduling controls.

`/leetcode review` with Discord buttons is a follow-on experiment, not MVP scope: it may mirror the currently open Anki reviewer card and invoke `guiAnswerCard`, but only after single-session ownership, reconnect, cancellation, and wrong-window behavior are proven.

## Architecture

```text
Discord DM / native slash command
             |
             v
Helix command handler (owner/allowlist enforced)
             |
             v
core/study/leetcode_service.py
             |
             v  loopback HTTP only (127.0.0.1:8765)
AnkiConnect add-on -> Anki desktop -> AnkiWeb normal sync
```

### Proposed modules

```text
core/study/anki_connect.py       # async, typed localhost client; timeouts + result/error handling
core/study/leetcode_catalog.py   # validated catalog schema + versioned, checked-in seed data
core/study/leetcode_service.py   # preview/import/status/find/open orchestration
core/study/models.py             # immutable catalog record and import summary dataclasses
channels/slash_commands.py       # text-command routing and help text
channels/discord_adapter.py      # native /leetcode command group, thin delegation only
tests/test_anki_connect.py       # mocked HTTP contract/error tests
tests/test_leetcode_service.py   # idempotent import and command behavior tests
tests/fixtures/neetcode150.json  # small, reviewable catalog fixture
docs/superpowers/runbooks/       # local setup and recovery instructions
```

No new always-on server, public webhook, cloud datastore, or Anki collection-file access. Helix uses `httpx.AsyncClient`; it never reads or writes `collection.anki2` directly.

## Anki setup and note design

### Preconditions

- Only the `Charles` profile is linked to AnkiWeb; `Snow` must remain unsynced. Anki documents that syncing multiple profiles with one AnkiWeb account can overwrite data.
- Anki desktop is running on the Mac with the AnkiConnect add-on installed and API version verified.
- AnkiConnect binds only to loopback. If it supports an API key in the installed version, configure a random local secret in Helix's encrypted secret store—never in source, the plan, Discord, or Anki note fields.

### Deck and note type

Deck: `Interview Prep::NeetCode 150`

Create a dedicated `LeetCode Recall` note type rather than modifying existing Japanese notes.

| Field | Purpose |
|---|---|
| `CatalogId` | Stable source identifier; primary idempotency key. |
| `Title` | Problem title. |
| `SourceUrl` | Link to the original problem; no copied statement. |
| `Category` | NeetCode category. |
| `Difficulty` | Source difficulty label when supplied by the approved catalog. |
| `Pattern` | Concise recall cue such as `two pointers` or `monotonic stack`. |
| `KeyInvariant` | User-authored or explicitly approved concise reasoning cue. |
| `Complexity` | Expected time/space complexity. |
| `Pitfall` | One common mistake or counterexample cue. |
| `PersonalNotes` | Empty on import; never overwritten by re-import. |
| `CatalogVersion` | Seed-data version for audit/migrations. |

Card templates:

- **Pattern recall:** title/category -> pattern, invariant, complexity, pitfall.
- **Recognition:** pattern + short cue -> title and source link.

Start with one card per note. Add a second card only after a short pilot establishes that it improves recall rather than inflating daily workload.

Tags: `source::neetcode150`, `category::<normalized>`, `difficulty::<normalized>`, `catalog::v1`. Tags are normalized and owned by the importer; user tags and `PersonalNotes` are preserved.

## Content and source policy

- The seed contains only a reviewed list of stable identifiers, titles, categories, source links, and short factual metadata. It does **not** bulk-copy LeetCode statements, examples, editorial explanations, test cases, submissions, or solutions.
- Treat NeetCode 150 as a curated catalog reference. Freeze the exact initial catalog in a checked-in JSON/CSV file with its source URL and retrieval date; do not live-scrape on every startup.
- The importer is not a LeetCode crawler. LeetCode's terms prohibit crawling/scraping/spidering its service, so no unattended scraping or unofficial API use belongs in this MVP.
- `Pattern`, `KeyInvariant`, and `Pitfall` must either be user-authored/approved, generated from a non-proprietary prompt and reviewed, or left blank for later enrichment. Never present an unverified generated explanation as canonical.

## Import contract

1. Validate catalog JSON against a typed schema: unique `CatalogId`, valid HTTPS source URL, normalized category/difficulty/tags, required title.
2. Verify AnkiConnect before any write: call `version`, confirm expected API level, list decks, and confirm the active local deck target.
3. `import-preview` queries existing notes by `CatalogId` and reports create/update/unchanged/conflict counts. It makes no mutation.
4. `import-apply --confirm <catalog-version>` is owner-only. It creates the note type/deck only after the preview succeeds; then uses batched AnkiConnect calls to add/update notes.
5. Re-import is idempotent: `CatalogId` selects the existing note. Importer-owned metadata may update only when the catalog version changes; `PersonalNotes`, scheduling, existing card IDs, and user-added tags are preserved.
6. If a note with the same `CatalogId` cannot be unambiguously identified, stop that record and report a conflict—never create a duplicate silently.
7. Print and persist an import summary containing catalog version, timestamp, created/updated/skipped/conflicts, and no secret material. Ask the user to trigger their usual Anki sync after checking the deck.

## Command and security contract

- Commands are permitted only through Helix's existing Discord allowlist. Any mutating command is additionally owner-gated.
- Native `/leetcode` uses a Discord command group only for discoverability; all behavior delegates to the existing command service so text and native paths cannot drift.
- Read-only commands must degrade clearly when Anki is closed or AnkiConnect is absent: `Anki is not available locally; open Anki and retry.` They never attempt to launch, log in to, or sync Anki.
- Mutation commands require a preview ID/version and a confirmation token. No command accepts raw URLs, arbitrary Anki queries, or arbitrary AnkiConnect action names from Discord.
- Request timeout: 3 seconds for health/read, 15 seconds for bounded import batches. One in-process async lock prevents overlapping imports; no retry that could duplicate writes.
- Audit command name, initiator, catalog version, and aggregate result; do not log note bodies, AnkiConnect secret, or Discord content unnecessarily.

## Delivery plan

### Phase 0 — decisions and local proof

- [ ] Confirm deck name and whether the first card focuses on **pattern recall** (recommended) or full solve walkthrough recall.
- [ ] Install AnkiConnect manually in `Charles`; verify `version`, loopback binding, and any API-key behavior with a harmless read-only probe.
- [ ] Manually create one disposable `LeetCode Recall` note and verify Anki's templates/formatting before automated creation.
- [ ] Build and review the catalog as a static data file; no network crawler.

**Exit criteria:** local AnkiConnect read probe works; the user approves a sample card; catalog provenance and fields are reviewable.

### Phase 1 — importer and local safety

- [ ] Add typed catalog model, static v1 seed file, and validation tests.
- [ ] Implement a narrow asynchronous AnkiConnect client: `version`, deck/note-type lookup, `findNotes`, `notesInfo`, `addNotes`, `updateNoteFields`, and batched error handling.
- [ ] Implement preview/apply with idempotency, field ownership rules, conflict reports, and an async import lock.
- [ ] Add unit tests using mocked AnkiConnect replies: clean import, rerun, partial failure, duplicate `CatalogId`, user-notes preservation, and unavailable bridge.
- [ ] Run a user-approved import of a 5-problem pilot before all 150.

**Exit criteria:** repeatable 5-note pilot has no duplicate notes or changed user fields; the user accepts the card template and workload.

### Phase 2 — Discord read surface

- [ ] Add text `/leetcode status|next|open|find` through the existing slash dispatcher.
- [ ] Add native `/leetcode` group as thin wrappers, preserving exact text-command semantics and the plain-text fallback.
- [ ] Render only bounded, escaped field excerpts; source links are allowed, HTML from Anki fields is not rendered as rich Discord content.
- [ ] Add tests for allowlist/owner checks, no-Anki behavior, command parsing, and 2,000-character Discord message splitting.

**Exit criteria:** from an authorized DM, the user can discover due-work and open the local deck; no command grades or reschedules a card.

### Phase 3 — full catalog and operating runbook

- [ ] Apply the 150-item import only after Phase 1/2 acceptance.
- [ ] Add a short runbook: install/update AnkiConnect, check bridge health, rerun import safely, inspect conflicts, backup/sync sequence, and disable the feature.
- [ ] Verify Anki's normal sync after the user inspects the deck. Do not manipulate raw collection files or force a cloud direction.

**Exit criteria:** 150 catalog records map one-to-one to notes; sync remains normal; rollback is documented.

### Phase 4 — optional Discord-review experiment

- [ ] Design a single active review-session state machine tied to Anki's visible reviewer: `idle -> opened -> question -> answer shown -> graded -> idle`.
- [ ] Test `guiCurrentCard`, `guiShowAnswer`, and `guiAnswerCard` only with a disposable deck and explicit user confirmation.
- [ ] Add Discord buttons only if each action confirms Anki's current card ID before acting, the user is the owner, Anki is in the correct deck, and cancellation/restart is safe.
- [ ] Reject concurrent review sessions, cards opened manually in unrelated decks, and stale Discord button actions.

**Exit criteria:** no state drift across disconnect/restart tests. If this cannot be proven, retain the Phase 2 companion model permanently.

## Acceptance criteria for the MVP

- A catalog import is previewable, confirmed, auditable, and idempotent.
- The imported deck is isolated from Japanese decks and preserves Anki's normal scheduling/sync behavior.
- No raw Anki database access, public local port, cloud service, AnkiWeb credentials, or LeetCode scraper is added.
- The existing Discord authorization model protects every command; mutation is owner-only.
- When Anki is unavailable, Helix returns a clear no-op error and changes nothing.
- Plain-text Discord commands work before native Discord controls; existing Helix command behavior remains unchanged.

## Deferred decisions

- Exact NeetCode 150 catalog source and field values must be reviewed before seeding.
- Whether each problem receives a personal solution summary after completion, and where that text originates.
- Daily new-card limit, review cap, FSRS/deck presets, and card count per problem—decide after the 5-card pilot.
- Any remote/hosted bot, notifications, language-learning extension, LeetCode account integration, submission tracking, or automated content acquisition.

## Evidence consulted

- Existing Helix Discord adapter and slash-command architecture: `channels/discord_adapter.py`, `channels/slash_commands.py`.
- AnkiConnect documents a localhost REST API and query/note operations; its documented `guiAnswerCard` operates on the current graphical reviewer card.
- Anki warns against linking multiple desktop profiles to the same AnkiWeb account.
- LeetCode terms prohibit crawling/scraping/spidering its service.

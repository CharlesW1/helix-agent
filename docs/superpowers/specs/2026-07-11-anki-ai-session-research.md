# Research: AI-composed review sessions on top of Anki

**Status:** Design research, not an implementation decision.

## Question

Can an AI layer mix several existing Anki cards into a novel review session while updating progress safely on the original cards?

## Short answer

Yes—but the safe unit of scheduling is still **one original Anki card at a time**. The AI may choose a coherent set, order it, add a synthesis prompt, and give coaching, but it must not turn one free-form group answer into a fabricated rating for several cards. Each source card should flow through Anki's normal reviewer and receive its own `Again/Hard/Good/Easy` grade.

The recommended architecture is a **native Anki add-on as the session executor**, plus Helix as the local AI planner and Discord companion. AnkiConnect alone is sufficient for a read-only/MVP companion, but it is too narrow to be the authoritative implementation of dynamic filtered decks and safe multi-card scheduling.

## What Anki already provides

### Filtered decks are the native session primitive

Anki's filtered decks can select cards by arbitrary browser-search criteria, cap and order them, and temporarily move them into a session deck. For due cards, normal review behavior applies: cards return to their home deck and their next delay is computed using their home-deck settings. With FSRS, Anki uses each card's retrievability and the deck preset when ordering by relative overdueness. This is the correct base for an AI-created session—not a new deck that copies cards or a custom scheduler.

Filtered-deck caveats:

- They cannot include suspended, buried, or already-filtered cards.
- Non-due "review ahead" cards change scheduling and should not be the recurring default.
- With rescheduling disabled, the session is preview-only and must not be treated as progress.
- Each card can still have multiple learning/relearning steps before it returns home; a session controller must tolerate that.

### Add-ons have the right local extension points

Anki add-ons are Python modules loaded by Anki. They can register reviewer hooks, add menu actions, and inject a controlled UI into Anki webviews. This supports a session sidebar/panel, lifecycle state, and explicit handoff to the normal reviewer without directly mutating scheduling state.

### AnkiConnect is a useful boundary, but not a scheduler replacement

AnkiConnect can query notes/cards, retrieve intervals and due state, and invoke the graphical reviewer. Its documented `guiAnswerCard` grades the **currently displayed** reviewer card only after its answer is shown. It does not document an API for creating/rebuilding filtered decks, and using generic calls such as `changeDeck` would permanently move cards—not create a safe temporary session.

## Relevant existing work

| Project / mechanism | Relevant capability | Why it is not the whole solution |
|---|---|---|
| Anki filtered decks / Custom Study | Native selection, temporary grouping, source-card scheduling and return-home behavior. | Does not supply AI grouping, synthesis prompts, or Discord coordination. |
| Smarter Study Ahead | Demonstrates an add-on choosing a filtered-deck session while relying on Anki's scheduling rather than replacing it. | Optimizes early reviews, not AI-derived cross-card learning sessions. |
| AnkiConnect | Local API for Helix to inspect cards, report due work, open a deck, and later coordinate a visible reviewer. | No documented filtered-deck management; remote grading is tied to the visible current card. |
| ML-Tutor | Demonstrates an AI add-on altering/rephrasing card presentation at review time. | It changes presentation of individual cards, not safe multi-card session scheduling. |
| AI scorer / AttendingAI | Demonstrate AI-assisted evaluation of a response in the reviewer. | AI assessment should be advisory; it must not silently choose grades for unrelated cards. |

None of the researched open-source/native options is a drop-in implementation of "AI combines N source cards into one generated review and propagates its result correctly back to all N cards." That propagation rule is the hard problem: it would create false review history and corrupt FSRS/Anki learning signals. The correct design is composition **around** normal per-card review, not replacement of it.

## Recommended architecture

```text
Helix / Discord                     Anki add-on (authoritative local executor)
----------------                    -----------------------------------------
AI planner -> SessionPlan -------> validates plan + selects source card IDs
summary / coaching <------------- creates/rebuilds filtered session deck
read-only status <--------------- reviewer hooks observe one card at a time
                                   normal Anki grading updates each card
```

### SessionPlan contract

The AI may emit only a bounded, typed plan—not raw scheduler instructions:

```json
{
  "plan_id": "uuid",
  "purpose": "two-pointer error-pattern review",
  "source_card_ids": [123, 456, 789],
  "order": "relative_overdueness",
  "synthesis_prompt": "Compare the invariants...",
  "max_cards": 12,
  "include_only_due": true
}
```

The add-on validates every ID against the active profile, deck allowlist, due/suspended/buried state, and a maximum size. It then creates/rebuilds a session deck such as `_AI Sessions::<plan_id>` using its own collection APIs. The plan is not allowed to supply an arbitrary Anki search string, a deck config, a review grade, interval, ease, FSRS parameter, or raw Python/JavaScript.

### Session flow

1. **Plan (read-only):** Helix obtains a bounded card summary from the add-on/AnkiConnect and asks an AI to group conceptually connected due cards.
2. **Validate/build:** the add-on resolves and rechecks IDs immediately before building the filtered deck. A single active-session lock prevents overlapping sessions.
3. **Orient:** add-on shows the AI's compact session goal and a synthesis question. This is not an Anki review and does not schedule cards.
4. **Review:** the native Anki reviewer presents every original card. The user selects the normal Anki answer button for that specific card; no group score is propagated.
5. **Coach:** hooks may show an AI-generated hint/connection after answer reveal, clearly marked advisory and never stored as a grade.
6. **Close:** the add-on records only an audit summary (plan ID, card IDs, timestamps, user-visible grades if exposed by Anki). Cards return home under normal filtered-deck behavior. The session deck is emptied/deleted safely.

## Phased proposal

### A. Read-only discovery (Helix + AnkiConnect)

Implement the existing plan's `/leetcode status`, `/leetcode next`, and `/leetcode find`. Confirm the installed AnkiConnect version and a strict localhost/API-key setup. No writes or grading.

### B. Native session proof (Anki add-on, disposable deck)

Create a private add-on that builds a filtered deck from a hard-coded list of **due** disposable-card IDs, injects a session header, and logs reviewer hooks. Verify cards return home and each button press creates exactly one expected review event.

### C. Validated AI grouping

Add the typed SessionPlan contract and local AI/Helix planner. Start with deterministic tags/pattern categories as a fallback; require the user to preview and approve the selected cards before build. Keep the AI capable of **selection and prose only**.

### D. Discord companion

Discord starts/observes a session and sends the plan's high-level goal, but does not become the grader. It can link/focus the local Anki session. Any later Discord buttons must delegate to the add-on and verify the exact active card ID before every action.

### E. Experimental conversational grading

Only if needed, implement one-card-at-a-time spoken/text explanation assessment. The AI returns feedback plus a suggested grade; the user must confirm the grade in Anki. Never apply a suggestion automatically to multiple cards.

## Hard guardrails

- **One grade → one original card.** A synthesis prompt may have no grade, or can be represented by its own separate card if it deserves spaced repetition.
- **Do not copy source cards** into AI-generated cards merely to simulate a session. Preserve IDs and review history.
- **No raw collection writes from Helix.** The add-on uses Anki's own APIs; external processes use only AnkiConnect's documented surface.
- **Due-first by default.** Do not repeatedly pull future cards into sessions.
- **One active session per profile.** Recheck active card/deck after any focus change, restart, Anki sync, or Discord reconnect.
- **AI is untrusted for operations.** Strict JSON schema, bounded IDs, no arbitrary search/code, no hidden automatic ratings.
- **Do not store problem statements or private answer text in Discord/audit logs.** Keep metadata/progress summaries minimal.
- **Sync only after the session is complete.** Never have two Anki desktop profiles connected to the same AnkiWeb account.

## Verification checklist before implementation

- [ ] Test on a disposable profile/deck and create a backup first.
- [ ] Confirm the installed Anki version and add-on hook signatures.
- [ ] Confirm filtered-deck behavior with the active scheduling preset/FSRS configuration.
- [ ] Verify one grade produces one review entry and expected next interval for each tested source card.
- [ ] Verify cancel, empty, rebuild, Anki quit/restart, and sync-after-session recovery paths.
- [ ] Verify AI-plan validation rejects stale IDs, out-of-scope decks, non-due cards, duplicate IDs, and oversized plans.
- [ ] Verify Discord disconnect/replay cannot grade the wrong active card.

## Sources

- [Writing Anki Add-ons](https://addon-docs.ankiweb.net/) — add-ons are Python modules loaded at startup.
- [Anki hooks and filters](https://addon-docs.ankiweb.net/hooks-and-filters.html) — reviewer hooks and webview extension points.
- [Filtered Decks & Cramming](https://docs.ankiweb.net/filtered-decks.html) — filtering, ordering, home-deck return, rescheduling, and FSRS behavior.
- [AnkiConnect API](https://github.com/amikey/anki-connect) — local HTTP API, card queries, and `guiAnswerCard` limitations.
- [Smarter Study Ahead](https://ankiweb.net/shared/info/1536096830) — example of filtered-deck selection that delegates scheduling back to Anki.
- [ML-Tutor](https://ankiweb.net/shared/info/1505658371) and [AI scorer](https://ankiweb.net/shared/info/357495808) — related AI-at-review-time add-ons, not multi-card schedulers.

## AGY research note

AGY was invoked with the research brief using its installed Claude Opus 4.6 (Thinking) default. Its first noninteractive response only announced a delegation, and the forced one-shot retry returned no usable memo; the conclusions above therefore rely on the cited primary Anki documentation and project pages, not an unverified AGY summary.

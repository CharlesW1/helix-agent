# Multi-Backend / Fallback Support (Codex) — Design

Date: 2026-07-07
Status: Approved (brainstorm complete, pending implementation plan)

Parent roadmap: [2026-07-07-future-directions-roadmap.md](2026-07-07-future-directions-roadmap.md)

## Goal

Let Helix route AI calls through more than one CLI backend. Concretely:

1. **Failover** — when the Claude backend errors (usage limit reached, outage),
   automatically retry the same turn through Codex so the bot keeps replying.
2. **User-selectable models** — expose Codex/GPT models as first-class roster
   entries chosen via `/model`, each session running on one backend.

Both were requested. Continuity across a backend switch must be
**replay + persistent session**: prime the new backend with a condensed replay of
recent conversation, then let it resume its *own* native session for the rest of
the conversation.

## The load-bearing constraint

Conversation continuity currently lives **inside Claude Code's server-side
session**, not in Helix's store. [core/cli_backend.py](../../../core/cli_backend.py)
resumes with `--resume <claude_session_id>`, and
[core/session_manager.py](../../../core/session_manager.py) only persists that
opaque ID plus a local transcript it *writes but never replays*. Codex has its own
session/rollout model; its session IDs are not interchangeable with Claude's.

Therefore a mid-conversation switch means the new backend starts blind unless the
local transcript is replayed into its prompt. **That replay path does not exist
today and is the real work of this feature** — more than shelling out to `codex`.

## Codex CLI mapping

Verified against `codex-cli 0.142.5` (`codex exec --help`, `codex exec resume --help`).

| Claude backend (today) | Codex backend (new) |
|---|---|
| `claude -p --output-format json` | `codex exec --json -o <last_msg_file>` |
| `--model <id>` | `-m <id>` |
| `--session-id <uuid>` (new session) | fresh `codex exec`; **capture** session id from `--json` event stream |
| `--resume <id>` | `codex exec resume <session_id> <prompt>` |
| `--system-prompt <s>` | **no flag** — inject as a preamble block prepended to the prompt |
| `--allowedTools … Bash Edit(...) …` scoped to project | `-s workspace-write -C <HELIX_DIR>` |
| non-owner: `--disallowedTools Bash` | non-owner: `-s read-only` |
| `--setting-sources project,local` (exclude global) | `--ignore-user-config --ignore-rules` |
| n/a | `--skip-git-repo-check` (HELIX_DIR is a git repo — harmless, keeps behavior stable) |

Two differences drive the design:

- **No system-prompt flag.** The persona sheet + context block are prepended to
  the user message as a fenced instruction block instead of passed via a flag.
- **We don't choose the session id.** Codex mints it; Helix reads it back from the
  JSONL event stream and stores it. So the pattern is *capture-and-store*, not
  *generate-and-pass* as with Claude's `--session-id`.

## Architecture

### 1. `Backend` protocol

```python
@dataclass
class BackendResult:
    text: str
    session_token: str   # opaque, backend-specific ("" if none)
    usage: dict          # same shape as today; may be stubbed for Codex v1

class Backend(Protocol):
    name: str  # "claude" | "codex"
    async def call(
        self,
        model: str,
        system: str,
        user_message: str,
        session_token: str | None,
        is_new_session: bool,
        allow_bash: bool,
        timeout: int,
    ) -> BackendResult: ...
```

`ClaudeBackend` wraps the current [call_claude](../../../core/cli_backend.py)
logic unchanged (session_token == claude_session_id). `CodexBackend` shells out to
`codex exec` / `codex exec resume` per the mapping table.
[core/agent_loop.py](../../../core/agent_loop.py) selects a backend from the model
roster entry instead of importing `call_claude` directly.

### 2. Config changes ([core/config.py](../../../core/config.py))

- `ModelEntry` gains `backend: Literal["claude","codex"] = "claude"`.
- Roster grows Codex entries (e.g. alias `gpt-5`, `backend="codex"`).
- New sub-model:

```python
class FallbackConfig(BaseModel):
    enabled: bool = False
    target: str = ""                    # model alias to fail over to, e.g. "gpt-5"
    triggers: list[str] = Field(default_factory=lambda: ["usage_limit", "cli_error"])
    announce: bool = True               # in-character "switching brains" note
```

Add `fallback: FallbackConfig` to `HelixConfig`.

### 3. Session-state generalization ([core/session_manager.py](../../../core/session_manager.py))

The `sessions` table stores `claude_session_id`. Generalize to:

- `backend TEXT` — which backend owns the current thread ("claude" | "codex").
- `backend_session_token TEXT` — opaque per-backend session id (replaces
  `claude_session_id`; migrate existing rows to `backend="claude"`).

When the backend chosen for a turn differs from the stored `backend` (manual
`/model` switch or automatic failover), the stored token is invalid → start a
fresh session on the new backend and trigger the replay bridge (below).

Provide a small SQLite migration that renames/backfills the column and defaults
existing rows to `backend="claude"`.

### 4. Transcript-replay bridge

The hook already exists: [agent_loop.py:62-65](../../../core/agent_loop.py) injects
`pending_context` into the first message of a new session, and `session_manager`
already writes a full local transcript. The bridge:

1. On a detected backend switch, build a **condensed replay block** from the last
   N transcript messages, capped by a token budget (reuse the compaction path /
   `compaction_token_budget`).
2. Feed it through the existing `pending_context` mechanism so the first turn on
   the new backend is primed.
3. The new backend mints its own session token; store it via the generalized
   column. **Subsequent turns resume that native session** (Codex
   `exec resume`), so continuity holds for the rest of the conversation, not just
   one turn.

### 5. Failover control flow ([core/agent_loop.py](../../../core/agent_loop.py))

Wrap the primary `backend.call` in try/except:

- On a **classified retryable failure** — matched from stderr / error text, e.g.
  usage-limit or CLI error — and if `fallback.enabled`, re-run the turn on the
  fallback backend, going through the replay bridge, optionally prepending the
  in-character `announce` line.
- **Non-retryable** errors (bad input, injection block, empty output) do **not**
  fail over — they surface exactly as today.
- Every failover is written to the audit log.

Error classification lives in one small helper (`classify_backend_error(stderr)
-> "usage_limit" | "cli_error" | "fatal"`), unit-testable against captured error
strings, so the failover decision is isolated and testable.

### 6. Security parity (must-preserve invariants)

The repo has heavy Bash-gating hardening; the Codex path must honor the same owner
model:

- **Owner sender** → `-s workspace-write` scoped to `HELIX_DIR` via `-C` (mirrors
  today's scoped Edit/Write/Bash allow).
- **Non-owner sender** → `-s read-only` (no shell writes) — the equivalent of
  today's `--disallowedTools Bash`.
- **Never** use `--dangerously-bypass-approvals-and-sandbox` or
  `--dangerously-bypass-hook-trust`.
- `--ignore-user-config` prevents a stray `~/.codex/config.toml` from widening
  access, mirroring the `--setting-sources` exclusion of global Claude settings.

## Testing strategy

- **Phase 1** is a pure refactor: existing agent-loop / cli-backend tests must pass
  unchanged with `ClaudeBackend` behind the protocol.
- `CodexBackend` command construction is unit-tested (assert the exact `codex exec`
  argv for owner vs non-owner, new vs resume) without invoking the real CLI.
- `classify_backend_error` is unit-tested against captured stderr samples.
- Replay-bridge condensation is unit-tested for token-budget capping and message
  ordering.
- One integration test (opt-in / marked) that actually shells to `codex exec` when
  available, to catch CLI-contract drift.

## Phasing

Each phase is independently shippable and leaves the bot working:

1. **Backend protocol + Claude refactor.** No behavior change. Fully testable.
2. **`CodexBackend` + roster/config wiring.** Codex becomes manually selectable via
   `/model`; each session single-backend, no switching yet.
3. **Session-state generalization + replay bridge.** Enables clean manual switches.
4. **Automatic failover** with error classification + `announce`.

## Open questions (resolve during implementation, not now)

1. **Codex usage stats.** Does the `--json` event stream expose token usage in a
   shape worth mapping to the existing context-window tracking, or do we stub
   `usage` (zeros) for Codex in v1? Inspect a real `codex exec --json` run.
2. **Persona/backend pinning (fun hook).** Should guest personas be pinnable to a
   backend as a differentiator ("Chiikawa thinks in GPT")? If yes, `ModelEntry`
   isn't the right home — add an optional `backend` override on the persona sheet
   or a persona→model map in config. Out of scope for the core feature; noted
   because it's cheap to add once phase 2 lands.
3. **System-prompt-as-preamble fidelity.** Confirm that prepending the persona
   sheet as a fenced block (vs. Claude's dedicated `--system-prompt`) preserves
   persona voice well enough; adjust the preamble framing if Codex under-weights
   it.

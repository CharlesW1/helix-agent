"""aiosqlite store for the job monitor. WAL, busy_timeout, short transactions.
Never hold a transaction across a network fetch or LLM call (callers' duty)."""
import json
from datetime import datetime, timezone
from pathlib import Path

import aiosqlite

from core.jobs.location import is_us_location

_COMPANY_UPDATABLE_COLUMNS: frozenset[str] = frozenset(
    {"name", "adapter", "adapter_config", "enabled"}
)

MIGRATIONS = [
    # v1
    """
    CREATE TABLE companies (
      id INTEGER PRIMARY KEY,
      name TEXT NOT NULL UNIQUE,
      adapter TEXT NOT NULL,
      adapter_config TEXT NOT NULL DEFAULT '{}',
      enabled INTEGER NOT NULL DEFAULT 1,
      last_fetch_at TEXT, last_fetch_ok INTEGER, last_fetch_error TEXT,
      consecutive_failures INTEGER NOT NULL DEFAULT 0
    );
    CREATE TABLE jobs (
      id INTEGER PRIMARY KEY,
      company_id INTEGER NOT NULL REFERENCES companies(id) ON DELETE CASCADE,
      external_id TEXT NOT NULL,
      title TEXT NOT NULL, url TEXT NOT NULL,
      description TEXT NOT NULL DEFAULT '',
      location TEXT, department TEXT, posted_at TEXT,
      first_seen_at TEXT NOT NULL, last_seen_at TEXT NOT NULL,
      misses INTEGER NOT NULL DEFAULT 0, closed_at TEXT,
      user_state TEXT NOT NULL DEFAULT 'new',
      notified_at TEXT, raw_json TEXT NOT NULL DEFAULT '{}',
      UNIQUE(company_id, external_id)
    );
    CREATE TABLE scores (
      job_id INTEGER PRIMARY KEY REFERENCES jobs(id) ON DELETE CASCADE,
      score INTEGER, rationale TEXT, missing_skills TEXT,
      model TEXT, prompt_version TEXT, resume_hash TEXT,
      attempts INTEGER NOT NULL DEFAULT 0, last_error TEXT, scored_at TEXT
    );
    """,
    # v2
    """
    CREATE TABLE runs (
      id INTEGER PRIMARY KEY,
      source TEXT NOT NULL,
      status TEXT NOT NULL,
      started_at TEXT NOT NULL,
      finished_at TEXT,
      summary_json TEXT NOT NULL DEFAULT '{}'
    );
    """,
    # v3
    """
    ALTER TABLE jobs ADD COLUMN near_miss_notified_at TEXT;
    """,
    # v4 — first-stage Gemma screen; scores holds the final scorer's results
    """
    CREATE TABLE local_scores (
      job_id INTEGER PRIMARY KEY REFERENCES jobs(id) ON DELETE CASCADE,
      score INTEGER, rationale TEXT, missing_skills TEXT,
      model TEXT, prompt_version TEXT, resume_hash TEXT,
      attempts INTEGER NOT NULL DEFAULT 0, last_error TEXT, scored_at TEXT
    );
    """,
]


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


class JobStore:
    def __init__(self, db_path: Path):
        self.db_path = Path(db_path)
        self._db: aiosqlite.Connection | None = None

    async def open(self):
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._db = await aiosqlite.connect(self.db_path)
        self._db.row_factory = aiosqlite.Row
        await self._db.execute("PRAGMA journal_mode=WAL")
        await self._db.execute("PRAGMA busy_timeout=5000")
        await self._db.execute("PRAGMA foreign_keys=ON")
        cur = await self._db.execute("PRAGMA user_version")
        version = (await cur.fetchone())[0]
        try:
            for i, migration in enumerate(MIGRATIONS[version:], start=version + 1):
                # One transaction per step: an interrupted migration leaves neither
                # its tables nor its version number behind.
                await self._db.executescript(
                    f"BEGIN IMMEDIATE;\n{migration}\nPRAGMA user_version={i};\nCOMMIT;")
        except Exception:
            await self._db.close()  # closing rolls back the open transaction
            self._db = None
            raise

    async def close(self):
        if self._db:
            await self._db.close()
            self._db = None

    # ── Company CRUD ─────────────────────────────────────────────────

    async def upsert_company(
        self, name: str, adapter: str, adapter_config: dict, enabled: bool = True
    ) -> int:
        config_json = json.dumps(adapter_config)
        await self._db.execute(
            "INSERT INTO companies (name, adapter, adapter_config, enabled) "
            "VALUES (?, ?, ?, ?) "
            "ON CONFLICT(name) DO UPDATE SET adapter=excluded.adapter, "
            "adapter_config=excluded.adapter_config, enabled=excluded.enabled",
            (name, adapter, config_json, int(enabled)),
        )
        await self._db.commit()
        cur = await self._db.execute(
            "SELECT id FROM companies WHERE name=?", (name,)
        )
        row = await cur.fetchone()
        return row[0]

    async def list_companies(self) -> list[dict]:
        cur = await self._db.execute("SELECT * FROM companies ORDER BY id")
        rows = await cur.fetchall()
        return [dict(r) for r in rows]

    async def update_company(self, company_id: int, **fields) -> None:
        if not fields:
            return
        bad = set(fields) - _COMPANY_UPDATABLE_COLUMNS
        if bad:
            raise ValueError(f"Non-updatable column(s): {bad}")
        # Serialize adapter_config if provided as a dict
        if "adapter_config" in fields and isinstance(fields["adapter_config"], dict):
            fields["adapter_config"] = json.dumps(fields["adapter_config"])
        if "enabled" in fields and isinstance(fields["enabled"], bool):
            fields["enabled"] = int(fields["enabled"])
        set_clause = ", ".join(f"{k}=?" for k in fields)
        values = list(fields.values()) + [company_id]
        await self._db.execute(
            f"UPDATE companies SET {set_clause} WHERE id=?", values
        )
        await self._db.commit()

    async def delete_company(self, company_id: int) -> None:
        await self._db.execute("DELETE FROM companies WHERE id=?", (company_id,))
        await self._db.commit()

    # ── Fetch tracking ───────────────────────────────────────────────

    async def record_fetch(
        self, company_id: int, ok: bool, error: str | None = None
    ) -> None:
        now = _now()
        if ok:
            await self._db.execute(
                "UPDATE companies SET last_fetch_at=?, last_fetch_ok=1, "
                "last_fetch_error=NULL, consecutive_failures=0 WHERE id=?",
                (now, company_id),
            )
        else:
            await self._db.execute(
                "UPDATE companies SET last_fetch_at=?, last_fetch_ok=0, "
                "last_fetch_error=?, consecutive_failures=consecutive_failures+1 "
                "WHERE id=?",
                (now, error, company_id),
            )
        await self._db.commit()

    # ── Job sync ─────────────────────────────────────────────────────

    async def sync_jobs(self, company_id: int, result) -> int:
        now, new_count = _now(), 0
        seen_ids = [j.external_id for j in result.jobs]
        for j in result.jobs:
            cur = await self._db.execute(
                "SELECT id, closed_at FROM jobs WHERE company_id=? AND external_id=?",
                (company_id, j.external_id))
            row = await cur.fetchone()
            if row:
                if row["closed_at"] is not None:
                    await self._db.execute("DELETE FROM scores WHERE job_id=?", (row["id"],))
                    await self._db.execute("DELETE FROM local_scores WHERE job_id=?", (row["id"],))
                await self._drop_stale_local_score(
                    row["id"], {"title": j.title, "location": j.location, "description": j.description})
                await self._db.execute(
                    "UPDATE jobs SET last_seen_at=?, misses=0, closed_at=NULL,"
                    " title=?, url=?, location=?, department=?, description=?, posted_at=?, raw_json=? WHERE id=?",
                    (now, j.title, j.url, j.location, j.department, j.description, j.posted_at, j.raw_json, row["id"]))
            else:
                await self._db.execute(
                    "INSERT INTO jobs (company_id, external_id, title, url, description,"
                    " location, department, posted_at, first_seen_at, last_seen_at, raw_json)"
                    " VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                    (company_id, j.external_id, j.title, j.url, j.description,
                     j.location, j.department, j.posted_at, now, now, j.raw_json))
                new_count += 1
        if result.complete:
            marks = ",".join("?" * len(seen_ids)) or "''"
            await self._db.execute(
                f"UPDATE jobs SET misses=misses+1 WHERE company_id=? AND closed_at IS NULL"
                f" AND external_id NOT IN ({marks})", (company_id, *seen_ids))
            await self._db.execute(
                "UPDATE jobs SET closed_at=? WHERE company_id=? AND closed_at IS NULL AND misses>=2",
                (now, company_id))
        await self._db.commit()
        return new_count

    # ── Scoring ──────────────────────────────────────────────────────

    async def unscored_jobs(self, limit: int, us_only: bool = False) -> list[dict]:
        # When us_only, the US heuristic can't run in SQL, so fetch the full
        # candidate set ordered, filter in Python (non-US jobs stay ingested
        # but are never selected for scoring), then slice to `limit`. The pool
        # is bounded by total open jobs, so fetching all is cheap.
        sql = (
            "SELECT j.* FROM jobs j LEFT JOIN scores s ON j.id = s.job_id "
            "WHERE j.closed_at IS NULL "
            "AND (s.job_id IS NULL OR (s.score IS NULL AND s.attempts < 3)) "
            "ORDER BY j.first_seen_at DESC"
        )
        if not us_only:
            cur = await self._db.execute(sql + " LIMIT ?", (limit,))
            return [dict(r) for r in await cur.fetchall()]
        cur = await self._db.execute(sql)
        rows = [dict(r) for r in await cur.fetchall()]
        eligible = [r for r in rows if is_us_location(r.get("location"))]
        return eligible[:limit]

    async def hybrid_pending_jobs(
        self,
        limit: int,
        local_model: str,
        local_prompt_version: str,
        resume_hash: str,
        escalation_threshold: int,
        us_only: bool = False,
    ) -> list[dict]:
        """Jobs needing a local screen or Claude escalation.

        A current below-threshold local result is terminal for the hybrid
        pipeline but deliberately does not enter the authoritative scores table.
        """
        sql = (
            "SELECT j.*, l.score AS local_score, l.score AS gemma_score, "
            "l.rationale AS local_rationale, "
            "l.missing_skills AS local_missing_skills, l.model AS local_model, "
            "l.prompt_version AS local_prompt_version, l.resume_hash AS local_resume_hash, "
            "l.attempts AS local_attempts, l.last_error AS local_last_error "
            "FROM jobs j LEFT JOIN scores s ON j.id=s.job_id "
            "LEFT JOIN local_scores l ON j.id=l.job_id "
            "WHERE j.closed_at IS NULL "
            "AND (s.job_id IS NULL OR (s.score IS NULL AND s.attempts < 3)) "
            "AND (l.job_id IS NULL OR l.score IS NULL OR l.model != ? "
            "OR l.prompt_version != ? OR l.resume_hash != ? OR l.score >= ?) "
            "ORDER BY j.first_seen_at DESC"
        )
        params = (local_model, local_prompt_version, resume_hash, escalation_threshold)
        cur = await self._db.execute(sql, params)
        rows = [dict(r) for r in await cur.fetchall()]
        if us_only:
            rows = [row for row in rows if is_us_location(row.get("location"))]
        return rows[:limit]

    async def save_local_score(
        self,
        job_id: int,
        score: int,
        rationale: str,
        missing_skills: str,
        model: str,
        prompt_version: str,
        resume_hash: str,
    ) -> None:
        now = _now()
        await self._db.execute(
            "INSERT INTO local_scores (job_id, score, rationale, missing_skills, model, "
            "prompt_version, resume_hash, attempts, scored_at) VALUES (?,?,?,?,?,?,?,1,?) "
            "ON CONFLICT(job_id) DO UPDATE SET score=excluded.score, "
            "rationale=excluded.rationale, missing_skills=excluded.missing_skills, "
            "model=excluded.model, prompt_version=excluded.prompt_version, "
            "resume_hash=excluded.resume_hash, attempts=local_scores.attempts+1, "
            "scored_at=excluded.scored_at, last_error=NULL",
            (job_id, score, rationale, missing_skills, model, prompt_version, resume_hash, now),
        )
        await self._db.commit()

    async def record_local_score_failure(
        self, job_id: int, error: str, model: str, prompt_version: str, resume_hash: str
    ) -> None:
        await self._db.execute(
            "INSERT INTO local_scores (job_id, model, prompt_version, resume_hash, attempts, last_error) "
            "VALUES (?,?,?,?,1,?) ON CONFLICT(job_id) DO UPDATE SET "
            "model=excluded.model, prompt_version=excluded.prompt_version, "
            "resume_hash=excluded.resume_hash, attempts=local_scores.attempts+1, "
            "score=NULL, last_error=excluded.last_error",
            (job_id, model, prompt_version, resume_hash, error),
        )
        await self._db.commit()

    async def save_score(
        self,
        job_id: int,
        score: int,
        rationale: str,
        missing_skills: str,
        model: str,
        prompt_version: str,
        resume_hash: str,
    ) -> None:
        now = _now()
        await self._db.execute(
            "INSERT INTO scores (job_id, score, rationale, missing_skills, "
            "model, prompt_version, resume_hash, attempts, scored_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, 1, ?) "
            "ON CONFLICT(job_id) DO UPDATE SET "
            "score=excluded.score, rationale=excluded.rationale, "
            "missing_skills=excluded.missing_skills, model=excluded.model, "
            "prompt_version=excluded.prompt_version, resume_hash=excluded.resume_hash, "
            "attempts=attempts+1, scored_at=excluded.scored_at, last_error=NULL",
            (job_id, score, rationale, missing_skills, model, prompt_version,
             resume_hash, now),
        )
        await self._db.commit()

    async def record_score_failure(self, job_id: int, error: str) -> None:
        await self._db.execute(
            "INSERT INTO scores (job_id, attempts, last_error) "
            "VALUES (?, 1, ?) "
            "ON CONFLICT(job_id) DO UPDATE SET "
            "attempts=attempts+1, last_error=excluded.last_error",
            (job_id, error),
        )
        await self._db.commit()

    # ── Digest / notification ────────────────────────────────────────

    async def digest_candidates(
        self, threshold: int, limit: int, us_only: bool = False
    ) -> tuple[list[dict], int]:
        if not us_only:
            # Count total qualifying candidates
            cur = await self._db.execute(
                "SELECT COUNT(*) FROM jobs j JOIN scores s ON j.id = s.job_id "
                "WHERE j.notified_at IS NULL AND s.score >= ? AND j.user_state = 'new' "
                "AND j.closed_at IS NULL",
                (threshold,),
            )
            total = (await cur.fetchone())[0]
            overflow = max(0, total - limit)

            cur = await self._db.execute(
                "SELECT j.*, s.score, s.rationale, s.missing_skills FROM jobs j "
                "JOIN scores s ON j.id = s.job_id "
                "WHERE j.notified_at IS NULL AND s.score >= ? AND j.user_state = 'new' "
                "AND j.closed_at IS NULL "
                "ORDER BY j.first_seen_at DESC LIMIT ?",
                (threshold, limit),
            )
            rows = await cur.fetchall()
            return [dict(r) for r in rows], overflow

        # When us_only, the US heuristic can't run in SQL, so fetch the full
        # candidate set ordered, filter in Python (non-US jobs stay ingested
        # but are never selected for notifications), then slice to `limit`. The pool
        # is bounded by total open jobs, so fetching all is cheap.
        cur = await self._db.execute(
            "SELECT j.*, s.score, s.rationale, s.missing_skills FROM jobs j "
            "JOIN scores s ON j.id = s.job_id "
            "WHERE j.notified_at IS NULL AND s.score >= ? AND j.user_state = 'new' "
            "AND j.closed_at IS NULL "
            "ORDER BY j.first_seen_at DESC",
            (threshold,),
        )
        rows = [dict(r) for r in await cur.fetchall()]
        eligible = [r for r in rows if is_us_location(r.get("location"))]
        overflow = max(0, len(eligible) - limit)
        return eligible[:limit], overflow

    async def mark_notified(self, job_ids: list[int]) -> None:
        if not job_ids:
            return
        now = _now()
        marks = ",".join("?" * len(job_ids))
        await self._db.execute(
            f"UPDATE jobs SET notified_at=? WHERE id IN ({marks})",
            (now, *job_ids),
        )
        await self._db.commit()

    async def near_miss_candidates(
        self, lower: int, upper: int, limit: int, us_only: bool = False
    ) -> tuple[list[dict], int]:
        if not us_only:
            cur = await self._db.execute(
                "SELECT COUNT(*) FROM jobs j JOIN scores s ON j.id = s.job_id "
                "WHERE j.notified_at IS NULL AND j.near_miss_notified_at IS NULL "
                "AND s.score >= ? AND s.score <= ? AND j.user_state = 'new' "
                "AND j.closed_at IS NULL",
                (lower, upper),
            )
            total = (await cur.fetchone())[0]
            overflow = max(0, total - limit)

            cur = await self._db.execute(
                "SELECT j.*, s.score, s.rationale, s.missing_skills FROM jobs j "
                "JOIN scores s ON j.id = s.job_id "
                "WHERE j.notified_at IS NULL AND j.near_miss_notified_at IS NULL "
                "AND s.score >= ? AND s.score <= ? AND j.user_state = 'new' "
                "AND j.closed_at IS NULL "
                "ORDER BY s.score DESC, j.first_seen_at DESC LIMIT ?",
                (lower, upper, limit),
            )
            rows = await cur.fetchall()
            return [dict(r) for r in rows], overflow

        # When us_only, the US heuristic can't run in SQL, so fetch the full
        # candidate set ordered, filter in Python (non-US jobs stay ingested
        # but are never selected for notifications), then slice to `limit`. The pool
        # is bounded by total open jobs, so fetching all is cheap.
        cur = await self._db.execute(
            "SELECT j.*, s.score, s.rationale, s.missing_skills FROM jobs j "
            "JOIN scores s ON j.id = s.job_id "
            "WHERE j.notified_at IS NULL AND j.near_miss_notified_at IS NULL "
            "AND s.score >= ? AND s.score <= ? AND j.user_state = 'new' "
            "AND j.closed_at IS NULL "
            "ORDER BY s.score DESC, j.first_seen_at DESC",
            (lower, upper),
        )
        rows = [dict(r) for r in await cur.fetchall()]
        eligible = [r for r in rows if is_us_location(r.get("location"))]
        overflow = max(0, len(eligible) - limit)
        return eligible[:limit], overflow

    async def mark_near_miss_notified(self, job_ids: list[int]) -> None:
        if not job_ids:
            return
        now = _now()
        marks = ",".join("?" * len(job_ids))
        await self._db.execute(
            f"UPDATE jobs SET near_miss_notified_at=? WHERE id IN ({marks})",
            (now, *job_ids),
        )
        await self._db.commit()

    async def top_recent_matches(self, threshold: int, limit: int = 5,
                                 exclude_ids: tuple[int, ...] = (), us_only: bool = False) -> list[dict]:
        clauses = [
            "j.closed_at IS NULL",
            "j.user_state IN ('new', 'interested')",
            "s.score >= ?"
        ]
        params = [threshold]

        if exclude_ids:
            marks = ",".join("?" * len(exclude_ids))
            clauses.append(f"j.id NOT IN ({marks})")
            params.extend(exclude_ids)

        where = " WHERE " + " AND ".join(clauses)

        if not us_only:
            params.append(limit)
            cur = await self._db.execute(
                f"SELECT j.*, s.score, s.rationale, s.missing_skills FROM jobs j "
                f"JOIN scores s ON j.id = s.job_id "
                f"{where} "
                f"ORDER BY j.first_seen_at DESC LIMIT ?",
                params,
            )
            rows = await cur.fetchall()
            return [dict(r) for r in rows]

        # When us_only, the US heuristic can't run in SQL, so fetch the full
        # candidate set ordered, filter in Python (non-US jobs stay ingested
        # but are never selected for notifications), then slice to `limit`. The pool
        # is bounded by total open jobs, so fetching all is cheap.
        cur = await self._db.execute(
            f"SELECT j.*, s.score, s.rationale, s.missing_skills FROM jobs j "
            f"JOIN scores s ON j.id = s.job_id "
            f"{where} "
            f"ORDER BY j.first_seen_at DESC",
            params,
        )
        rows = [dict(r) for r in await cur.fetchall()]
        eligible = [r for r in rows if is_us_location(r.get("location"))]
        return eligible[:limit]

    # ── Query / user state ───────────────────────────────────────────

    async def list_jobs(
        self,
        company_id: int | None = None,
        user_state: str | None = None,
        include_closed: bool = False,
        limit: int = 100,
        offset: int = 0,
        min_score: int | None = None,
    ) -> list[dict]:
        clauses, params = [], []
        if not include_closed:
            clauses.append("j.closed_at IS NULL")
        if company_id is not None:
            clauses.append("j.company_id = ?")
            params.append(company_id)
        if user_state is not None:
            clauses.append("j.user_state = ?")
            params.append(user_state)
        if min_score:  # 0/None = no filter; NULL scores must not be dropped by default
            clauses.append("s.score >= ?")
            params.append(min_score)
        where = (" WHERE " + " AND ".join(clauses)) if clauses else ""

        params.extend([limit, offset])
        cur = await self._db.execute(
            f"SELECT j.*, s.score, s.rationale, s.missing_skills, s.model, "
            f"s.attempts, s.last_error, "
            f"l.score AS local_score, l.score AS gemma_score, "
            f"l.rationale AS local_rationale, "
            f"l.missing_skills AS local_missing_skills, l.model AS local_model, "
            f"l.prompt_version AS local_prompt_version, l.last_error AS local_last_error, "
            f"c.name AS company_name "
            f"FROM jobs j LEFT JOIN scores s ON j.id = s.job_id "
            f"LEFT JOIN local_scores l ON j.id = l.job_id "
            f"LEFT JOIN companies c ON c.id = j.company_id{where} "
            f"ORDER BY j.first_seen_at DESC, j.id DESC "
            f"LIMIT ? OFFSET ?",
            params,
        )
        rows = await cur.fetchall()
        return [dict(r) for r in rows]

    async def get_job(self, job_id: int) -> dict | None:
        cur = await self._db.execute(
            "SELECT j.*, s.score, s.rationale, s.missing_skills, s.model, "
            "s.attempts, s.last_error, "
            "l.score AS local_score, l.score AS gemma_score, "
            "l.rationale AS local_rationale, "
            "l.missing_skills AS local_missing_skills, l.model AS local_model, "
            "l.prompt_version AS local_prompt_version, l.last_error AS local_last_error, "
            "c.name AS company_name "
            "FROM jobs j LEFT JOIN scores s ON j.id = s.job_id "
            "LEFT JOIN local_scores l ON j.id = l.job_id "
            "LEFT JOIN companies c ON c.id = j.company_id "
            "WHERE j.id = ?",
            (job_id,),
        )
        row = await cur.fetchone()
        return dict(row) if row else None

    async def set_user_state(self, job_id: int, state: str) -> None:
        await self._db.execute(
            "UPDATE jobs SET user_state=? WHERE id=?", (state, job_id)
        )
        await self._db.commit()

    # ── Runs history ─────────────────────────────────────────────────

    async def create_run(self, source: str) -> int:
        now = _now()
        cur = await self._db.execute(
            "INSERT INTO runs (source, status, started_at, summary_json) VALUES (?, 'running', ?, '{}')",
            (source, now)
        )
        await self._db.commit()
        return cur.lastrowid

    async def update_run(self, run_id: int, status: str, summary: dict) -> None:
        now = _now()
        summary_json = json.dumps(summary)
        await self._db.execute(
            "UPDATE runs SET status=?, finished_at=?, summary_json=? WHERE id=?",
            (status, now, summary_json, run_id)
        )
        await self._db.execute(
            "DELETE FROM runs WHERE id NOT IN (SELECT id FROM runs ORDER BY id DESC LIMIT 200)"
        )
        await self._db.commit()

    async def record_skipped_run(self, source: str) -> None:
        now = _now()
        await self._db.execute(
            "INSERT INTO runs (source, status, started_at, finished_at, summary_json) VALUES (?, 'skipped', ?, ?, '{}')",
            (source, now, now)
        )
        await self._db.execute(
            "DELETE FROM runs WHERE id NOT IN (SELECT id FROM runs ORDER BY id DESC LIMIT 200)"
        )
        await self._db.commit()

    async def get_recent_runs(self, limit: int = 10) -> list[dict]:
        cur = await self._db.execute("SELECT * FROM runs ORDER BY id DESC LIMIT ?", (limit,))
        rows = await cur.fetchall()
        runs = []
        now_ts = datetime.now(timezone.utc).timestamp()
        for r in rows:
            d = dict(r)
            if d["status"] == "running":
                started = datetime.fromisoformat(d["started_at"]).timestamp()
                if now_ts - started > 86400:
                    d["status"] = "failed"
            runs.append(d)
        return runs

    async def get_last_run(self) -> dict | None:
        runs = await self.get_recent_runs(1)
        return runs[0] if runs else None

    # ── Stale scores / enrichment ────────────────────────────────────

    async def jobs_needing_enrichment(self, max_description_chars: int, limit: int) -> list[dict]:
        """Open jobs whose stored description looks like a placeholder.
        Oldest last_seen first so long-gone jobs aren't starved by
        persistently short live postings (Codex review, 2026-07-16)."""
        cur = await self._db.execute(
            "SELECT * FROM jobs WHERE closed_at IS NULL "
            "AND LENGTH(COALESCE(description, '')) < ? "
            "ORDER BY last_seen_at ASC, id ASC LIMIT ?",
            (max_description_chars, limit),
        )
        rows = await cur.fetchall()
        return [dict(r) for r in rows]

    async def _drop_stale_local_score(self, job_id: int, new_values: dict) -> None:
        """Forget the Gemma screen when the text it scored has changed."""
        if not new_values:
            return
        cols = ", ".join(new_values)
        cur = await self._db.execute(f"SELECT {cols} FROM jobs WHERE id=?", (job_id,))
        row = await cur.fetchone()
        if row and any(row[k] != v for k, v in new_values.items()):
            await self._db.execute("DELETE FROM local_scores WHERE job_id=?", (job_id,))

    async def update_job_details(self, job_id: int, details: dict) -> None:
        fields = {k: v for k, v in details.items()
                  if k in ("title", "location", "description") and v}
        await self._drop_stale_local_score(job_id, fields)
        fields["misses"] = 0
        set_clause = ", ".join(f"{k}=?" for k in fields)
        await self._db.execute(
            f"UPDATE jobs SET {set_clause} WHERE id=?",
            (*fields.values(), job_id),
        )
        await self._db.commit()

    async def jobs_needing_liveness_check(self, company_ids: list[int], seen_before: str,
                                          limit: int) -> list[dict]:
        """Open jobs from the given companies that the latest listing did not
        include, least recently seen first (a live check refreshes
        last_seen_at, so every job gets its turn)."""
        if not company_ids:
            return []
        marks = ",".join("?" * len(company_ids))
        cur = await self._db.execute(
            f"SELECT * FROM jobs WHERE closed_at IS NULL AND company_id IN ({marks}) "
            "AND last_seen_at < ? ORDER BY last_seen_at ASC, id ASC LIMIT ?",
            (*company_ids, seen_before, limit),
        )
        return [dict(r) for r in await cur.fetchall()]

    async def mark_job_alive(self, job_id: int) -> None:
        """A detail fetch showed the posting is still live."""
        await self._db.execute(
            "UPDATE jobs SET last_seen_at=?, misses=0 WHERE id=? AND closed_at IS NULL",
            (_now(), job_id),
        )
        await self._db.commit()

    async def record_detail_miss(self, job_id: int) -> bool:
        """Increment misses; close if >= 2. Returns True if closed."""
        now = _now()
        await self._db.execute(
            "UPDATE jobs SET misses=misses+1 WHERE id=? AND closed_at IS NULL",
            (job_id,),
        )
        cur = await self._db.execute(
            "UPDATE jobs SET closed_at=? WHERE id=? AND closed_at IS NULL AND misses>=2",
            (now, job_id),
        )
        closed = cur.rowcount > 0
        await self._db.commit()
        return closed

    async def close_job(self, job_id: int) -> None:
        await self._db.execute(
            "UPDATE jobs SET closed_at=? WHERE id=? AND closed_at IS NULL",
            (_now(), job_id),
        )
        await self._db.commit()

    async def count_stale_scores(self, resume_hash: str, prompt_version: str,
                                 min_score: int = 0) -> int:
        cur = await self._db.execute(
            "SELECT COUNT(*) FROM scores s JOIN jobs j ON j.id = s.job_id "
            "WHERE j.closed_at IS NULL AND s.score IS NOT NULL AND s.score >= ? "
            "AND (COALESCE(s.resume_hash, '') != ? OR COALESCE(s.prompt_version, '') != ?)",
            (min_score, resume_hash, prompt_version),
        )
        return (await cur.fetchone())[0]

    async def reset_stale_scores(self, resume_hash: str, prompt_version: str,
                                 min_score: int = 0) -> int:
        """Clear stale scores so the rows re-enter the unscored pipeline
        (score IS NULL AND attempts < 3) on the next run. Scores below
        `min_score` are left as-is (never re-queued) to avoid spending budget
        re-scoring clearly-dead jobs."""
        cur = await self._db.execute(
            "UPDATE scores SET score=NULL, attempts=0, last_error=NULL "
            "WHERE score IS NOT NULL AND score >= ? "
            "AND (COALESCE(resume_hash, '') != ? OR COALESCE(prompt_version, '') != ?) "
            "AND job_id IN (SELECT id FROM jobs WHERE closed_at IS NULL)",
            (min_score, resume_hash, prompt_version),
        )
        await self._db.commit()
        return cur.rowcount

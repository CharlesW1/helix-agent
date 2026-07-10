"""Job monitor tests. All async tests use pytest.mark.asyncio (see pytest.ini)."""

# ---------------------------------------------------------------------------
# Guard: test_helix.py installs a lightweight aiosqlite *stub* into
# sys.modules (guarded by ``if 'aiosqlite' not in sys.modules``).  Because
# pytest discovers test files alphabetically, test_helix is imported before
# test_jobs.  If the stub is still active when core.jobs.store first imports
# aiosqlite it binds the stub's dict-based Row (``aiosqlite_mod.Row = dict``)
# and JobStore.open() later fails with ``KeyError: 0`` on real sqlite3.Row
# objects.
#
# The fix below detects the stub (it has no ``__file__``), evicts it, and
# re-imports the real package so that core.jobs.store gets the genuine
# aiosqlite.  session_manager keeps its own reference to the stub so this
# swap does not affect test_helix's tests.
# ---------------------------------------------------------------------------
import sys
import aiosqlite as _aiosqlite_check
if getattr(_aiosqlite_check, '__file__', None) is None:  # test_helix's stub, not the real package
    sys.modules.pop('aiosqlite', None)
    import aiosqlite  # noqa: F401 — re-import the real package for core.jobs.store
del _aiosqlite_check

import json
import pytest
import pytest_asyncio
from pathlib import Path
from core.jobs.models import Job, FetchResult
from core.jobs.store import JobStore


def make_job(company_id=1, ext="req-1", title="SWE", **kw):
    return Job(company_id=company_id, external_id=ext, title=title,
               url=kw.get("url", "https://x/1"), description=kw.get("description", "desc"),
               location=kw.get("location"), department=kw.get("department"),
               posted_at=kw.get("posted_at"), raw_json="{}")


@pytest_asyncio.fixture
async def store(tmp_path):
    s = JobStore(tmp_path / "jobs.db")
    await s.open()
    yield s
    await s.close()


@pytest.mark.asyncio
async def test_company_crud(store):
    cid = await store.upsert_company("Discord", "greenhouse", {"slug": "discord"})
    rows = await store.list_companies()
    assert rows[0]["name"] == "Discord" and rows[0]["adapter"] == "greenhouse"
    assert json.loads(rows[0]["adapter_config"])["slug"] == "discord"


@pytest.mark.asyncio
async def test_sync_dedups_by_external_id(store):
    cid = await store.upsert_company("A", "greenhouse", {"slug": "a"})
    r = FetchResult(jobs=[make_job(cid, "r1"), make_job(cid, "r1")], complete=True, warnings=[])
    assert await store.sync_jobs(cid, r) == 1
    assert await store.sync_jobs(cid, r) == 0  # re-fetch: no new rows


@pytest.mark.asyncio
async def test_close_requires_two_consecutive_complete_misses(store):
    cid = await store.upsert_company("A", "greenhouse", {"slug": "a"})
    both = FetchResult([make_job(cid, "r1"), make_job(cid, "r2")], True, [])
    only1 = FetchResult([make_job(cid, "r1")], True, [])
    incomplete = FetchResult([make_job(cid, "r1")], False, [])
    await store.sync_jobs(cid, both)
    await store.sync_jobs(cid, only1)          # miss 1
    await store.sync_jobs(cid, incomplete)     # incomplete: must NOT count
    jobs = await store.list_jobs(include_closed=True)
    r2 = next(j for j in jobs if j["external_id"] == "r2")
    assert r2["closed_at"] is None and r2["misses"] == 1
    await store.sync_jobs(cid, only1)          # miss 2 -> closed
    jobs = await store.list_jobs(include_closed=True)
    r2 = next(j for j in jobs if j["external_id"] == "r2")
    assert r2["closed_at"] is not None


@pytest.mark.asyncio
async def test_digest_candidates_threshold_and_states(store):
    cid = await store.upsert_company("A", "greenhouse", {"slug": "a"})
    await store.sync_jobs(cid, FetchResult([make_job(cid, f"r{i}") for i in range(3)], True, []))
    jobs = await store.list_jobs()
    await store.save_score(jobs[0]["id"], 90, "fit", "", "agy:opus", "v1", "h")
    await store.save_score(jobs[1]["id"], 50, "meh", "", "agy:opus", "v1", "h")
    await store.save_score(jobs[2]["id"], 95, "fit", "", "agy:opus", "v1", "h")
    cands, overflow = await store.digest_candidates(threshold=70, limit=1)
    assert len(cands) == 1 and overflow == 1          # 2 qualify, capped at 1
    await store.mark_notified([cands[0]["id"]])
    cands2, _ = await store.digest_candidates(70, 10)
    assert cands[0]["id"] not in [c["id"] for c in cands2]  # notified excluded
    # below-threshold job is NOT stamped: lowering threshold surfaces it
    cands3, _ = await store.digest_candidates(40, 10)
    assert any(c["score"] == 50 for c in cands3)


@pytest.mark.asyncio
async def test_score_failure_attempts_cap(store):
    cid = await store.upsert_company("A", "greenhouse", {"slug": "a"})
    await store.sync_jobs(cid, FetchResult([make_job(cid, "r1")], True, []))
    job = (await store.list_jobs())[0]
    for _ in range(3):
        assert any(j["id"] == job["id"] for j in await store.unscored_jobs(10))
        await store.record_score_failure(job["id"], "parse error")
    assert not any(j["id"] == job["id"] for j in await store.unscored_jobs(10))


@pytest.mark.asyncio
async def test_upsert_company_is_idempotent(store):
    """Finding 1 regression: duplicate upserts must not create duplicate rows."""
    id1 = await store.upsert_company("Acme", "greenhouse", {"slug": "acme"})
    id2 = await store.upsert_company("Acme", "greenhouse", {"slug": "acme-v2"})
    assert id1 == id2
    companies = await store.list_companies()
    assert len(companies) == 1
    assert json.loads(companies[0]["adapter_config"])["slug"] == "acme-v2"


@pytest.mark.asyncio
async def test_digest_excludes_closed_jobs(store):
    """Finding 2 coverage: closed jobs must not appear in digest_candidates."""
    cid = await store.upsert_company("A", "greenhouse", {"slug": "a"})
    await store.sync_jobs(cid, FetchResult([make_job(cid, "r1")], True, []))
    job = (await store.list_jobs())[0]
    await store.save_score(job["id"], 90, "fit", "", "agy:opus", "v1", "h")
    # Two complete fetches that do NOT include r1 → closes the job
    empty = FetchResult(jobs=[], complete=True, warnings=[])
    await store.sync_jobs(cid, empty)  # miss 1
    await store.sync_jobs(cid, empty)  # miss 2 → closed
    cands, overflow = await store.digest_candidates(70, 10)
    assert not any(c["id"] == job["id"] for c in cands)


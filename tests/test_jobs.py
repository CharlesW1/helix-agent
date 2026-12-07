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
async def test_list_jobs_includes_company_name(store):
    cid = await store.upsert_company("Acme", "greenhouse", {"slug": "acme"})
    await store.sync_jobs(cid, FetchResult([make_job(cid, "r1")], True, []))
    jobs = await store.list_jobs()
    assert jobs[0]["company_name"] == "Acme"
    detail = await store.get_job(jobs[0]["id"])
    assert detail["company_name"] == "Acme"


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


@pytest.mark.asyncio
async def test_top_recent_matches(store):
    cid = await store.upsert_company("A", "greenhouse", {"slug": "a"})
    jobs_data = [
        ("j1_new_unnotified", "new", False, 90, False),
        ("j2_new_notified", "new", True, 95, False),
        ("j3_interested", "interested", True, 95, False),
        ("j4_dismissed", "dismissed", False, 95, False),
        ("j5_applied", "applied", False, 95, False),
        ("j6_closed", "new", False, 95, True),
        ("j7_low_score", "new", False, 60, False),
    ]
    jobs = [make_job(cid, ext_id) for ext_id, _, _, _, _ in jobs_data]
    await store.sync_jobs(cid, FetchResult(jobs, True, []))
    
    db_jobs = await store.list_jobs(include_closed=True)
    job_map = {j["external_id"]: j for j in db_jobs}
    for ext_id, state, notif, score, closed in jobs_data:
        dj = job_map[ext_id]
        await store.save_score(dj["id"], score, "fit", "", "agy", "v1", "h")
        await store.set_user_state(dj["id"], state)
        if notif:
            await store.mark_notified([dj["id"]])
        if closed:
            await store.close_job(dj["id"])
            
    matches = await store.top_recent_matches(70)
    matched_ext_ids = {m["external_id"] for m in matches}
    assert "j1_new_unnotified" in matched_ext_ids
    assert "j2_new_notified" in matched_ext_ids
    assert "j3_interested" in matched_ext_ids
    assert "j4_dismissed" not in matched_ext_ids
    assert "j5_applied" not in matched_ext_ids
    assert "j6_closed" not in matched_ext_ids
    assert "j7_low_score" not in matched_ext_ids
    
    j2 = next(m for m in matches if m["external_id"] == "j2_new_notified")
    matches_ex = await store.top_recent_matches(70, exclude_ids=(j2["id"],))
    matched_ex_ext_ids = {m["external_id"] for m in matches_ex}
    assert "j1_new_unnotified" in matched_ex_ext_ids
    assert "j2_new_notified" not in matched_ex_ext_ids
    assert "j3_interested" in matched_ex_ext_ids

# ---------------------------------------------------------------------------
# Task 2 — Adapter tests
# ---------------------------------------------------------------------------
from core.jobs.adapters import get_adapter, ADAPTERS

FIXTURES = Path(__file__).parent / "fixtures" / "jobs"


class FakeResponse:
    def __init__(self, payload):
        self._payload = payload
        self.status_code = 200
        self.text = json.dumps(payload) if not isinstance(payload, str) else payload
    def json(self):
        return self._payload
    def raise_for_status(self):
        return None


class FakeClient:
    def __init__(self, payload):
        self._payload = payload
        self.requested = []
    async def get(self, url, **kw):
        self.requested.append(url)
        return FakeResponse(self._payload)


@pytest.mark.asyncio
async def test_greenhouse_adapter_normalizes():
    payload = json.loads((FIXTURES / "greenhouse.json").read_text())
    ad = get_adapter("greenhouse")
    res = await ad.fetch({"slug": "discord"}, FakeClient(payload))
    assert res.complete is True
    j = res.jobs[0]
    assert j.external_id == str(payload["jobs"][0]["id"])
    assert "<" not in j.description            # HTML stripped
    assert j.url.startswith("https://")
    assert j.location is not None
    assert j.department is not None
    assert j.posted_at is not None
    assert len(j.raw_json) <= 20000


@pytest.mark.asyncio
async def test_lever_adapter_normalizes():
    payload = json.loads((FIXTURES / "lever.json").read_text())
    ad = get_adapter("lever")
    res = await ad.fetch({"slug": "mistral"}, FakeClient(payload))
    assert res.complete is True
    assert len(res.jobs) == 3
    j = res.jobs[0]
    # external_id from UUID id field
    assert j.external_id == payload[0]["id"]
    assert "<" not in j.description
    assert j.url.startswith("https://")
    # createdAt ms-epoch converted to ISO date
    assert j.posted_at is not None
    assert "T" in j.posted_at  # ISO format contains T separator
    assert j.location is not None
    assert len(j.raw_json) <= 20000


@pytest.mark.asyncio
async def test_ashby_adapter_normalizes():
    payload = json.loads((FIXTURES / "ashby.json").read_text())
    # Inject secondaryLocations into the first listed job to exercise aggregation
    import copy
    payload_with_sec = copy.deepcopy(payload)
    payload_with_sec["jobs"][0]["secondaryLocations"] = [
        {"location": "Berlin"}, {"location": "Tokyo"}
    ]
    ad = get_adapter("ashby")
    res = await ad.fetch({"slug": "linear"}, FakeClient(payload_with_sec))
    assert res.complete is True
    # Fixture has 4 entries but one is isListed:false — should be skipped
    assert len(res.jobs) == 3
    j = res.jobs[0]
    assert j.external_id == payload["jobs"][0]["id"]
    assert "<" not in j.description
    assert j.url.startswith("https://")
    assert j.location is not None
    # secondaryLocations should be aggregated with primary
    assert "Berlin" in j.location
    assert "Tokyo" in j.location
    parts = [p.strip() for p in j.location.split(",")]
    assert len(parts) == 3  # primary + 2 secondary
    assert j.posted_at is not None
    assert len(j.raw_json) <= 20000
    # Verify the hidden-test-entry (isListed:false) was skipped
    ext_ids = {job.external_id for job in res.jobs}
    assert "hidden-test-entry" not in ext_ids


@pytest.mark.asyncio
async def test_adapter_registry_and_config_validation():
    assert set(ADAPTERS) >= {"greenhouse", "lever", "ashby", "google"}
    with pytest.raises(ValueError):
        get_adapter("greenhouse").config_schema({})   # slug required
    with pytest.raises(ValueError):
        get_adapter("lever").config_schema({})
    with pytest.raises(ValueError):
        get_adapter("ashby").config_schema({})
    with pytest.raises(ValueError):
        get_adapter("google").config_schema({})
    with pytest.raises(ValueError):
        get_adapter("google").config_schema({"queries": []})
    with pytest.raises(ValueError):
        get_adapter("google").config_schema({"queries": ["1", "2", "3", "4", "5", "6"]})
    # Non-string slug must raise ValueError, not AttributeError
    with pytest.raises(ValueError):
        get_adapter("greenhouse").config_schema({"slug": 123})
    with pytest.raises(ValueError):
        get_adapter("lever").config_schema({"slug": 123})
    with pytest.raises(ValueError):
        get_adapter("ashby").config_schema({"slug": 123})
    with pytest.raises(KeyError):
        get_adapter("nope")


@pytest.mark.asyncio
async def test_checked_get_rejects_unlisted_host():
    from core.jobs.adapters.base import checked_get
    with pytest.raises(ValueError):
        await checked_get(FakeClient({}), "https://evil.example/x", ["boards-api.greenhouse.io"])


@pytest.mark.asyncio
async def test_greenhouse_adapter_skips_malformed_entries():
    """A job entry missing 'id' should be skipped, not abort the entire fetch."""
    import copy
    payload = json.loads((FIXTURES / "greenhouse.json").read_text())
    payload_bad = copy.deepcopy(payload)
    valid_count = len(payload_bad["jobs"])
    # Inject a malformed entry (missing 'id' key)
    payload_bad["jobs"].insert(1, {"title": "Ghost", "content": "no id"})
    ad = get_adapter("greenhouse")
    res = await ad.fetch({"slug": "discord"}, FakeClient(payload_bad))
    assert res.complete is False
    assert len(res.jobs) == valid_count  # all original valid jobs still returned
    assert len(res.warnings) >= 1
    assert "skipped malformed entry" in res.warnings[0]


@pytest.mark.asyncio
async def test_lever_adapter_skips_malformed_entries():
    """A job entry missing 'id' should be skipped, not abort the entire fetch."""
    import copy
    payload = json.loads((FIXTURES / "lever.json").read_text())
    payload_bad = copy.deepcopy(payload)
    valid_count = len(payload_bad)
    payload_bad.insert(0, {"text": "Ghost", "description": "no id"})
    ad = get_adapter("lever")
    res = await ad.fetch({"slug": "mistral"}, FakeClient(payload_bad))
    assert res.complete is False
    assert len(res.jobs) == valid_count
    assert len(res.warnings) >= 1
    assert "skipped malformed entry" in res.warnings[0]


@pytest.mark.asyncio
async def test_ashby_adapter_skips_malformed_entries():
    """A job entry missing 'id' should be skipped, not abort the entire fetch."""
    import copy
    payload = json.loads((FIXTURES / "ashby.json").read_text())
    payload_bad = copy.deepcopy(payload)
    # Count expected listed jobs from the original payload
    listed = [j for j in payload["jobs"] if j.get("isListed", True)]
    # Inject a malformed entry (missing 'id' key)
    payload_bad["jobs"].insert(0, {"title": "Ghost", "isListed": True})
    ad = get_adapter("ashby")
    res = await ad.fetch({"slug": "linear"}, FakeClient(payload_bad))
    assert res.complete is False
    assert len(res.jobs) == len(listed)  # all original valid listed jobs still returned
    assert len(res.warnings) >= 1
    assert "skipped malformed entry" in res.warnings[0]


@pytest.mark.asyncio
async def test_google_adapter_parses_first_page():
    html_text = (FIXTURES / "google.html").read_text()
    ad = get_adapter("google")
    res = await ad.fetch({"queries": ["software engineer"]}, FakeClient(html_text))
    assert res.complete is False               # first-page-only source
    assert len(res.jobs) >= 3
    assert all(j.external_id.isdigit() for j in res.jobs)
    assert len({j.external_id for j in res.jobs}) == len(res.jobs)  # deduped
    assert all(j.url.startswith("https://www.google.com/about/careers/") for j in res.jobs)


def test_strip_html_preserves_escaped_literals():
    from core.jobs.adapters.base import strip_html
    # Escaped markup is stripped; escaped literal text like "<5 ms>" survives
    assert strip_html("&lt;b&gt;bold&lt;/b&gt; and &lt;5 ms&gt; latency") == "bold and <5 ms> latency"
    assert strip_html("<p>x</p><!-- hidden -->y") == "x y"


@pytest.mark.asyncio
async def test_google_adapter_reads_embedded_blob():
    """Results pages embed full job records (ds:1 blob): real locations and
    descriptions must come from there, not placeholders."""
    html_text = (FIXTURES / "google_results.html").read_text()
    ad = get_adapter("google")
    res = await ad.fetch({"queries": ["software engineer"]}, FakeClient(html_text))
    assert len(res.jobs) == 2
    by_id = {j.external_id: j for j in res.jobs}
    sunnyvale = by_id["87598862385980102"]
    assert sunnyvale.location == "Sunnyvale, CA, USA"
    assert sunnyvale.title == "Staff Software Engineer, Accelerator Platform Software"
    assert "Minimum qualifications" in sunnyvale.description
    assert "<" not in sunnyvale.description
    assert by_id["72271215732892358"].location == "Sydney NSW, Australia"
    # Blob present → no layout-change warning
    assert not any("ds:1" in w for w in res.warnings)


@pytest.mark.asyncio
async def test_google_adapter_blobless_page_falls_back():
    """A page without the ds:1 blob (layout change) still yields link-derived
    jobs with placeholder descriptions, plus a warning."""
    html_text = (FIXTURES / "google.html").read_text()
    ad = get_adapter("google")
    res = await ad.fetch({"queries": ["q"], "location": "NYC"}, FakeClient(html_text))
    assert len(res.jobs) >= 3
    assert all(j.description.startswith("(Google Careers listing:") for j in res.jobs)
    assert all(j.location == "NYC" for j in res.jobs)  # config fallback
    assert any("ds:1" in w for w in res.warnings)


@pytest.mark.asyncio
async def test_google_adapter_never_paginates():
    ad = get_adapter("google")
    client = FakeClient((FIXTURES / "google.html").read_text())
    await ad.fetch({"queries": ["a", "b"]}, client)
    assert len(client.requested) == 2
    assert not any("page=" in u for u in client.requested)

# ---------------------------------------------------------------------------
# Task 5 — Matcher tests
# ---------------------------------------------------------------------------
from unittest.mock import AsyncMock, patch
from core.jobs import matcher
import types

def make_jobs_cfg(**overrides):
    cfg = types.SimpleNamespace(
        scorer_backend="claude",
        scorer_model="Claude Opus 4.6 (Thinking)",
        max_scored_per_run=30,
        preferences_path="~/.helix/workspace/jobs/preferences.md",
        near_miss_threshold=55,
        scorer_concurrency=3,
        us_only=False,
        hybrid_enabled=False,
        hybrid_local_model="gemma4-local-100k:latest",
        hybrid_escalation_threshold=40,
        hybrid_local_concurrency=1,
    )
    for k, v in overrides.items():
        setattr(cfg, k, v)
    return cfg


@pytest.mark.asyncio
async def test_score_pending_parses_and_saves(store):
    # test scoring pending with wave semantics
    cid = await store.upsert_company("A", "greenhouse", {"slug": "a"})
    await store.sync_jobs(cid, FetchResult([make_job(cid, "r1"), make_job(cid, "r2"), make_job(cid, "r3")], True, []))
    ids = [j["id"] for j in await store.list_jobs()]
    
    backend = AsyncMock()
    backend.name = "claude"
    backend.preflight.return_value = None
    
    # Each call to score_batch gets a single job
    def mock_score_batch(model, resume, jobs, prefs=""):
        return [{"job_id": jobs[0]["id"], "score": 88, "rationale": "strong", "missing_skills": ""}]
    backend.score_batch.side_effect = mock_score_batch

    cfg = make_jobs_cfg(scorer_backend="claude", max_scored_per_run=30, scorer_concurrency=3)
    with patch.object(matcher, "get_backend", return_value=backend):
        out = await matcher.score_pending(store, cfg, "resume text", "", "hash1")
    assert out["scored"] == 3
    assert backend.score_batch.call_count == 3
    job = await store.get_job(ids[0])
    assert job["score"] == 88 and job["model"].startswith("claude:")


@pytest.mark.asyncio
async def test_score_pending_respects_cap(store):
    cid = await store.upsert_company("A", "greenhouse", {"slug": "a"})
    await store.sync_jobs(cid, FetchResult([make_job(cid, f"r{i}") for i in range(5)], True, []))
    backend = AsyncMock()
    backend.score_batch.side_effect = lambda model, resume, jobs, prefs="": [
        {"job_id": jobs[0]["id"], "score": 50, "rationale": "x", "missing_skills": ""}]
    backend.preflight.return_value = None
    cfg = make_jobs_cfg(max_scored_per_run=3, scorer_concurrency=3)
    with patch.object(matcher, "get_backend", return_value=backend):
        out = await matcher.score_pending(store, cfg, "resume", "", "hash1")
    assert out["scored"] == 3           # cap enforced; rest carry over
    assert backend.score_batch.call_count == 3


@pytest.mark.asyncio
async def test_hybrid_gemma_rejection_is_terminal_local_evidence(store):
    cid = await store.upsert_company("A", "greenhouse", {"slug": "a"})
    await store.sync_jobs(cid, FetchResult([make_job(cid, "r1")], True, []))
    job = (await store.list_jobs())[0]

    gemma = AsyncMock()
    gemma.preflight.return_value = None
    gemma.score_batch.return_value = [{
        "job_id": job["id"], "score": 25, "rationale": "weak fit",
        "missing_skills": "domain experience",
    }]
    claude = AsyncMock()
    claude.preflight.return_value = None
    cfg = make_jobs_cfg(hybrid_enabled=True)

    with patch.object(matcher, "OllamaBackend", return_value=gemma), \
         patch.object(matcher, "ClaudeBackend", return_value=claude):
        out = await matcher.score_pending_hybrid(
            store, cfg, "resume", "preferences", "hash1", "claude-sonnet-4-6")

    assert out["local_rejected"] == 1
    assert out["scored"] == 0
    claude.score_batch.assert_not_called()
    saved = await store.get_job(job["id"])
    assert saved["score"] is None
    assert saved["local_score"] == 25
    assert saved["local_model"] == "ollama:gemma4-local-100k:latest"
    assert saved["gemma_score"] == 25
    _, prompt_version = matcher.load_gemma_hybrid_prompt()
    assert await store.hybrid_pending_jobs(
        10, saved["local_model"], prompt_version, "hash1", 40) == []


@pytest.mark.asyncio
async def test_hybrid_gemma_escalates_to_authoritative_claude_score(store):
    cid = await store.upsert_company("A", "greenhouse", {"slug": "a"})
    await store.sync_jobs(cid, FetchResult([make_job(cid, "r1")], True, []))
    job = (await store.list_jobs())[0]

    gemma = AsyncMock()
    gemma.preflight.return_value = None
    gemma.score_batch.return_value = [{
        "job_id": job["id"], "score": 62, "rationale": "possible fit",
        "missing_skills": "none",
    }]
    claude = AsyncMock()
    claude.preflight.return_value = None
    claude.score_batch.return_value = [{
        "job_id": job["id"], "score": 78, "rationale": "strong fit",
        "missing_skills": "none",
    }]

    with patch.object(matcher, "OllamaBackend", return_value=gemma), \
         patch.object(matcher, "ClaudeBackend", return_value=claude):
        out = await matcher.score_pending_hybrid(
            store, make_jobs_cfg(hybrid_enabled=True), "resume", "", "hash1",
            "claude-sonnet-4-6")

    assert out["escalated"] == 1 and out["scored"] == 1
    saved = await store.get_job(job["id"])
    assert saved["local_score"] == 62
    assert saved["score"] == 78
    assert saved["model"] == "claude:claude-sonnet-4-6"


@pytest.mark.asyncio
async def test_hybrid_gemma_failure_fails_open_and_cached_result_is_reused(store):
    cid = await store.upsert_company("A", "greenhouse", {"slug": "a"})
    await store.sync_jobs(cid, FetchResult([
        make_job(cid, "local-failure"), make_job(cid, "cached-local")], True, []))
    jobs = {job["external_id"]: job for job in await store.list_jobs()}

    gemma = AsyncMock()
    gemma.preflight.return_value = None

    async def local_score(_model, _resume, batch, _prefs=""):
        if batch[0]["external_id"] == "local-failure":
            raise RuntimeError("ollama unavailable")
        return [{"job_id": batch[0]["id"], "score": 55,
                 "rationale": "review", "missing_skills": ""}]

    gemma.score_batch.side_effect = local_score
    claude = AsyncMock()
    claude.preflight.return_value = None
    claude.score_batch.side_effect = RuntimeError("temporary Claude failure")
    cfg = make_jobs_cfg(hybrid_enabled=True)

    with patch.object(matcher, "OllamaBackend", return_value=gemma), \
         patch.object(matcher, "ClaudeBackend", return_value=claude):
        first = await matcher.score_pending_hybrid(
            store, cfg, "resume", "", "hash1", "claude-sonnet-4-6")
        claude.score_batch.side_effect = lambda _model, _resume, batch, _prefs="": [{
            "job_id": batch[0]["id"], "score": 70, "rationale": "confirmed",
            "missing_skills": "",
        }]
        second = await matcher.score_pending_hybrid(
            store, cfg, "resume", "", "hash1", "claude-sonnet-4-6")

    assert first["local_failed"] == 1 and first["failed"] == 2
    assert second["local_cached"] == 1
    # The failed local screen retries, while the successful local screen is cached.
    assert gemma.score_batch.call_count == 3
    assert second["scored"] == 2
    failed_local = await store.get_job(jobs["local-failure"]["id"])
    cached_local = await store.get_job(jobs["cached-local"]["id"])
    assert failed_local["score"] == 70
    assert failed_local["local_last_error"] == "ollama unavailable"
    assert cached_local["local_score"] == 55 and cached_local["score"] == 70


def test_parse_scores_rejects_garbage():
    assert matcher.parse_scores("not json at all") is None
    assert matcher.parse_scores('```json\n[{"job_id":1,"score":90,"rationale":"r","missing_skills":""}]\n```')[0]["score"] == 90


@pytest.mark.asyncio
async def test_claude_backend_command_has_no_tools():
    from core.jobs.matcher import ClaudeBackend
    with patch("core.cli_backend.asyncio.create_subprocess_exec") as spawn:
        proc = AsyncMock()
        proc.returncode = 0
        proc.communicate.return_value = (json.dumps({"result": "[]"}).encode(), b"")
        spawn.return_value = proc
        await ClaudeBackend().score_batch("claude-haiku-4-5", "resume", [])
        cmd = list(spawn.call_args.args)
        assert "--disallowedTools" in cmd
        dis = cmd[cmd.index("--disallowedTools") + 1]
        assert "Bash" in dis and "WebFetch" in dis


@pytest.mark.asyncio
async def test_ollama_backend_uses_local_structured_no_tools_request():
    from core.jobs.matcher import OllamaBackend

    requests = []

    class FakeResponse:
        def __init__(self, payload):
            self._payload = payload

        def raise_for_status(self):
            return None

        def json(self):
            return self._payload

    class FakeClient:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return None

        async def get(self, url):
            requests.append(("GET", url, None))
            return FakeResponse({"models": [{"name": "qwen-test:latest"}]})

        async def post(self, url, json):
            requests.append(("POST", url, json))
            if url.endswith("/api/show"):
                return FakeResponse({
                    "parameters": "num_ctx 200000\ntemperature 1",
                    "model_info": {"qwen.context_length": 262144},
                })
            result = [{"job_id": 7, "score": 81, "rationale": "fit", "missing_skills": ""}]
            return FakeResponse({"message": {"content": __import__("json").dumps(result)}})

    with patch("core.jobs.matcher.httpx.AsyncClient", return_value=FakeClient()):
        backend = OllamaBackend(system_prompt="model-specific calibration")
        context = await backend.preflight("qwen-test:latest")
        scores = await backend.score_batch(
            "qwen-test:latest", "resume", [{"id": 7, "title": "SWE"}]
        )

    assert scores[0]["score"] == 81
    assert context == {
        "configured_tokens": 200000,
        "native_tokens": 262144,
        "effective_tokens": 200000,
        "reserve_tokens": 4096,
    }
    method, url, payload = requests[-1]
    assert method == "POST" and url == "http://127.0.0.1:11434/api/chat"
    assert payload["stream"] is False and payload["think"] is False
    assert payload["options"]["temperature"] == 0
    assert payload["options"]["num_ctx"] == 200000
    assert payload["format"]["type"] == "array"
    assert payload["messages"][0]["content"] == "model-specific calibration"
    assert "tools" not in payload


@pytest.mark.asyncio
async def test_ollama_backend_enforces_context_baseline_and_request_fit():
    from core.jobs.matcher import OllamaBackend, OllamaContextError

    class FakeResponse:
        def __init__(self, payload):
            self._payload = payload
        def raise_for_status(self):
            return None
        def json(self):
            return self._payload

    class FakeClient:
        async def __aenter__(self):
            return self
        async def __aexit__(self, *args):
            return None
        async def get(self, url):
            return FakeResponse({"models": [{"name": "small:latest"}]})
        async def post(self, url, json):
            return FakeResponse({
                "parameters": "num_ctx 100000",
                "model_info": {"test.context_length": 262144},
            })

    with patch("core.jobs.matcher.httpx.AsyncClient", return_value=FakeClient()):
        backend = OllamaBackend(min_context_tokens=100001)
        with pytest.raises(OllamaContextError, match="below the required"):
            await backend.preflight("small:latest")

        backend = OllamaBackend(context_reserve_tokens=95000)
        await backend.preflight("small:latest")
        with pytest.raises(OllamaContextError, match="output reserve"):
            backend.ensure_context_fits(
                "small:latest", "r" * 6000, [{"id": 1, "title": "SWE"}]
            )


def test_ollama_backend_is_allowed():
    assert matcher.get_backend("ollama").name == "ollama"

# ---------------------------------------------------------------------------
# Task 6 — Digest and notifications
# ---------------------------------------------------------------------------
from core.jobs.digest import build_messages, send_digest
from unittest.mock import AsyncMock

def test_build_messages_chunking():
    cand = {
        "title": "Software Engineer",
        "company_name": "Acme Corp",
        "location": "Remote",
        "score": 95,
        "rationale": "Great fit because of X, Y, Z. "*5,
        "url": "https://example.com/job"
    }
    candidates = [cand.copy() for _ in range(15)]
    for i, c in enumerate(candidates):
        c["id"] = i
        c["url"] = f"https://example.com/job/{i}"

    msgs = build_messages(candidates, overflow=5)

    assert len(msgs) >= 2
    for m in msgs:
        assert len(m) <= 1900

    assert "# 🎯 15 new job matches" in msgs[0]
    assert "# 🎯 15 new job matches" not in msgs[1]

    assert "5 more in the dashboard" in msgs[-1]
    assert "5 more in the dashboard" not in msgs[0]

    all_text = "".join(msgs)
    for i in range(15):
        assert f"https://example.com/job/{i}" in all_text

@pytest.mark.asyncio
async def test_send_digest_confirmed_behavior():
    class MockStore:
        async def digest_candidates(self, threshold, limit=10, **kwargs):
            cands = [
                {"id": 1, "company_id": 10, "title": "A", "score": 90, "url": "url1"},
                {"id": 2, "company_id": 10, "title": "B", "score": 85, "url": "url2"},
                {"id": 3, "company_id": 10, "title": "C", "score": 80, "url": "url3"},
            ]
            return cands, 2
        async def list_companies(self):
            return [{"id": 10, "name": "Company X"}]
        async def top_recent_matches(self, threshold, limit=5, exclude_ids=(), **kwargs):
            return [{"id": 99, "company_id": 10, "title": "Top Pick", "score": 95, "location": "NYC"}]

        def __init__(self):
            self.notified = []
        async def mark_notified(self, ids):
            self.notified.extend(ids)

    class MockNotifier:
        async def notify(self, msg):
            return True

    store = MockStore()
    notifier = MockNotifier()

    res = await send_digest(store, notifier, threshold=70)
    assert res["sent"] == 2
    assert res["overflow"] == 2
    assert store.notified == [1, 2, 3]

@pytest.mark.asyncio
async def test_send_digest_partial_failure():
    cands = []
    for i in range(1, 4):
        cands.append({
            "id": i,
            "company_id": 10,
            "title": "A" * 1500,
            "url": f"http://example.com/url{i}"
        })

    class MockStore:
        async def digest_candidates(self, threshold, limit=10, **kwargs):
            return cands, 0
        async def list_companies(self):
            return [{"id": 10, "name": "Company X"}]
        async def top_recent_matches(self, threshold, limit=5, exclude_ids=(), **kwargs):
            return [{"id": 99, "company_id": 10, "title": "Top Pick", "score": 95, "location": "NYC"}]

        def __init__(self):
            self.notified = []
        async def mark_notified(self, ids):
            self.notified.extend(ids)

    class MockNotifier:
        async def notify(self, msg):
            if "url2" in msg:
                return False
            return True

    store = MockStore()
    notifier = MockNotifier()

    res = await send_digest(store, notifier, threshold=70)
    assert res["sent"] == 3
    assert set(store.notified) == {1, 3}

@pytest.mark.asyncio
async def test_send_digest_recap_and_near_miss():
    class MockStore:
        async def digest_candidates(self, threshold, limit=10, **kwargs):
            return [], 0
        async def near_miss_candidates(self, lower, upper, limit=10, **kwargs):
            return [{"id": 1, "company_id": 10, "title": "Near Miss", "score": 60}], 0
        async def list_companies(self):
            return [{"id": 10, "name": "Company X"}]
        async def top_recent_matches(self, threshold, limit=5, exclude_ids=(), **kwargs):
            return [
                {"id": 99, "company_id": 10, "title": "Top Pick", "score": 95, "location": "NYC"},
                {"id": 100, "company_id": 10, "title": "A" * 2000, "score": 95, "location": "NYC"}
            ]
        async def mark_near_miss_notified(self, ids):
            self.near_notified = ids
        near_notified = []

    class MockNotifier:
        def __init__(self):
            self.notified_msgs = []
        async def notify(self, msg):
            self.notified_msgs.append(msg)
            return True

    store = MockStore()
    notifier = MockNotifier()
    
    from core.jobs.digest import MAX_MESSAGE_LENGTH
    res = await send_digest(store, notifier, threshold=70, near_miss_threshold=55)
    
    assert res["sent"] == 2
    assert res["recap_sent"] == 2
    assert store.near_notified == [1]
    
    recap_msg = notifier.notified_msgs[-1]
    assert "### ⭐ Top recent picks" in recap_msg
    assert "-# Best still-open matches, newest first" in recap_msg
    assert len(recap_msg) <= MAX_MESSAGE_LENGTH


# ---------------------------------------------------------------------------
# Task 7 — Service orchestration
# ---------------------------------------------------------------------------
from core.jobs.service import JobMonitorService


def make_cfg_with_jobs(**overrides):
    jobs = types.SimpleNamespace(
        resume_path="/definitely/missing/resume.md", score_threshold=70,
        scorer_backend="claude", scorer_model="test", max_scored_per_run=30,
        preferences_path="~/.helix/workspace/jobs/preferences.md",
        near_miss_threshold=55, us_only=False,
    )
    for key, value in overrides.items():
        setattr(jobs, key, value)
    models = types.SimpleNamespace(resolve=lambda m: m)
    return types.SimpleNamespace(jobs=jobs, timezone="America/Los_Angeles", models=models)


@pytest.mark.asyncio
async def test_run_isolates_adapter_failures(store, monkeypatch, tmp_path):
    await store.upsert_company("Bad", "greenhouse", {"slug": "bad"})
    await store.upsert_company("Good", "greenhouse", {"slug": "good"})

    async def fake_fetch(self, cfg, client):
        if cfg["slug"] == "bad":
            raise RuntimeError("boom")
        return FetchResult([make_job(0, "g1")], True, [])

    resume = tmp_path / "resume.md"
    resume.write_text("resume")
    monkeypatch.setattr("core.jobs.adapters.greenhouse.GreenhouseAdapter.fetch", fake_fetch)
    service = JobMonitorService(store, lambda: make_cfg_with_jobs(resume_path=str(resume)), AsyncMock())
    with patch("core.jobs.matcher.score_pending", AsyncMock(return_value={"scored": 0, "failed": 0})):
        with patch("core.jobs.digest.send_digest", AsyncMock(return_value={"sent": 0, "jobs_sent": 0, "overflow": 0})):
            summary = await service.run()

    companies = {company["name"]: company for company in await store.list_companies()}
    assert companies["Bad"]["consecutive_failures"] == 1
    assert companies["Good"]["last_fetch_ok"] == 1
    assert summary["new_jobs"] == 1 and summary["errors"]

@pytest.mark.asyncio
async def test_fetch_exception_retains_job_state(store, monkeypatch, tmp_path):
    cid = await store.upsert_company("Bad", "greenhouse", {"slug": "bad"})
    await store.sync_jobs(cid, FetchResult(
        [make_job(cid, "r1"), make_job(cid, "r2"), make_job(cid, "r3")],
        True, [],
    ))
    jobs = {j["external_id"]: j for j in await store.list_jobs()}
    await store.record_detail_miss(jobs["r2"]["id"])
    await store.record_detail_miss(jobs["r3"]["id"])
    await store.record_detail_miss(jobs["r3"]["id"])
    before = {
        j["external_id"]: (j["misses"], j["last_seen_at"], j["closed_at"])
        for j in await store.list_jobs(include_closed=True)
    }

    async def fake_fetch(self, cfg, client):
        raise RuntimeError("boom")

    resume = tmp_path / "resume.md"
    resume.write_text("resume")
    monkeypatch.setattr("core.jobs.adapters.greenhouse.GreenhouseAdapter.fetch", fake_fetch)
    service = JobMonitorService(store, lambda: make_cfg_with_jobs(resume_path=str(resume)), AsyncMock())

    with patch("core.jobs.matcher.score_pending", AsyncMock(return_value={"scored": 0, "failed": 0})):
        with patch("core.jobs.digest.send_digest", AsyncMock(return_value={"sent": 0, "jobs_sent": 0, "overflow": 0})):
            await service.run()

    after = {
        j["external_id"]: (j["misses"], j["last_seen_at"], j["closed_at"])
        for j in await store.list_jobs(include_closed=True)
    }
    assert after == before

    company = (await store.list_companies())[0]
    assert company["last_fetch_ok"] == 0
    assert company["last_fetch_error"] == "Bad: boom"
    assert company["consecutive_failures"] == 1


@pytest.mark.asyncio
async def test_run_rejects_concurrent(store):
    service = JobMonitorService(store, lambda: make_cfg_with_jobs(), AsyncMock())
    async with service._lock:
        # Scheduled overlap records a skipped run instead of raising, so
        # APScheduler doesn't log it as a job error.
        assert await service.run(source="scheduled") is None
        runs = await store.get_recent_runs(1)
        assert runs and runs[0]["status"] == "skipped"
        # Non-scheduled callers still get the loud failure.
        with pytest.raises(RuntimeError, match="run already in progress"):
            await service.run(source="manual")
        # And the manual API path reports busy without spawning.
        assert service.start("manual") is False


def test_jobs_config_defaults():
    from core.config import HelixConfig

    cfg = HelixConfig()
    assert cfg.jobs.enabled is False
    assert cfg.jobs.schedule == "0 1 * * *"
    assert cfg.jobs.score_threshold == 70
    assert cfg.jobs.scorer_backend == "claude"
    assert cfg.jobs.max_scored_per_run == 30
    assert cfg.jobs.near_miss_threshold == 55

@pytest.mark.asyncio
async def test_get_backend_rejects_unsafe_backends():
    from core.jobs.matcher import get_backend
    with pytest.raises(RuntimeError):
        get_backend("agy")
    with pytest.raises(RuntimeError):
        get_backend("codex")
    backend = get_backend("claude")
    assert backend.name == "claude"

@pytest.mark.asyncio
async def test_empty_payload_is_incomplete(store):
    from core.jobs.adapters import get_adapter
    ad = get_adapter("greenhouse")
    client = FakeClient({"jobs": []})
    res = await ad.fetch({"slug": "test"}, client)
    assert res.complete is False
    assert len(res.warnings) == 1 and "empty payload" in res.warnings[0]

    cid = await store.upsert_company("A", "greenhouse", {"slug": "test"})
    await store.sync_jobs(cid, FetchResult([make_job(cid, "r1")], True, []))
    jobs_before = await store.list_jobs(include_closed=True)
    assert jobs_before[0]["misses"] == 0
    # sync empty, should not increment misses because it's incomplete
    await store.sync_jobs(cid, res)
    jobs_after = await store.list_jobs(include_closed=True)
    assert jobs_after[0]["misses"] == 0

@pytest.mark.asyncio
async def test_sync_refreshes_description_on_reappearance(store):
    cid = await store.upsert_company("A", "greenhouse", {"slug": "test"})
    j1 = make_job(cid, "r1", description="old")
    await store.sync_jobs(cid, FetchResult([j1], True, []))
    j1.description = "new description"
    j1.posted_at = "2024"
    j1.raw_json = '{"new": true}'
    await store.sync_jobs(cid, FetchResult([j1], True, []))
    jobs = await store.list_jobs(include_closed=True)
    assert jobs[0]["description"] == "new description"
    assert jobs[0]["posted_at"] == "2024"
    assert jobs[0]["raw_json"] == '{"new": true}'

@pytest.mark.asyncio
async def test_wrong_id_singleton_rejected_and_soft_retried(store):
    cid = await store.upsert_company("A", "greenhouse", {"slug": "test"})
    await store.sync_jobs(cid, FetchResult([make_job(cid, "r1")], True, []))
    jobs = await store.list_jobs()
    job_id = jobs[0]["id"]
    
    backend = AsyncMock()
    backend.name = "claude"
    backend.preflight.return_value = None
    # First returns wrong ID, second retry returns wrong ID again
    backend.score_batch.side_effect = [
        [{"job_id": 9999, "score": 90}],
        [{"job_id": 8888, "score": 90}]
    ]
    cfg = make_jobs_cfg(scorer_backend="claude", scorer_model="test", scorer_concurrency=1)
    with patch("core.jobs.matcher.get_backend", return_value=backend):
        out = await matcher.score_pending(store, cfg, "resume", "", "hash1")
    
    assert out["scored"] == 0
    assert out["failed"] == 1
    assert backend.score_batch.call_count == 2
    j = await store.get_job(job_id)
    assert j["score"] is None
    assert j["attempts"] == 1
    assert j["last_error"] == "unparseable scorer output"

@pytest.mark.asyncio
async def test_list_jobs_pagination(store):
    cid = await store.upsert_company("A", "greenhouse", {"slug": "test"})
    jobs = [make_job(cid, f"r{i}") for i in range(5)]
    await store.sync_jobs(cid, FetchResult(jobs, True, []))
    paginated = await store.list_jobs(limit=2, offset=2)
    assert len(paginated) == 2
    # order is first_seen_at DESC, id DESC
    assert paginated[0]["id"] == 3
    assert paginated[1]["id"] == 2

@pytest.mark.asyncio
async def test_detail_miss_requires_two_strikes(store):
    cid = await store.upsert_company("A", "greenhouse", {"slug": "test"})
    await store.sync_jobs(cid, FetchResult([make_job(cid, "r1")], True, []))
    jobs = await store.list_jobs()
    job_id = jobs[0]["id"]

    # Dead once -> open, misses=1
    closed = await store.record_detail_miss(job_id)
    assert closed is False
    job = await store.get_job(job_id)
    assert job["closed_at"] is None
    assert job["misses"] == 1

    # Dead then live -> reset, open
    await store.update_job_details(job_id, {"title": "Updated"})
    job = await store.get_job(job_id)
    assert job["closed_at"] is None
    assert job["misses"] == 0
    assert job["title"] == "Updated"

    # Dead twice -> closed
    closed = await store.record_detail_miss(job_id)
    assert closed is False
    closed = await store.record_detail_miss(job_id)
    assert closed is True
    job = await store.get_job(job_id)
    assert job["closed_at"] is not None
    assert job["misses"] == 2

@pytest.mark.asyncio
async def test_reopen_deletes_score_but_retains_notified(store):
    cid = await store.upsert_company("A", "greenhouse", {"slug": "test"})
    await store.sync_jobs(cid, FetchResult([make_job(cid, "r1")], True, []))
    jobs = await store.list_jobs()
    job_id = jobs[0]["id"]
    await store.save_score(job_id, 90, "fit", "", "agy", "v1", "h")
    await store.mark_notified([job_id])
    await store.set_user_state(job_id, "interested")

    # Close it
    await store.record_detail_miss(job_id)
    await store.record_detail_miss(job_id)

    # Reopen
    await store.sync_jobs(cid, FetchResult([make_job(cid, "r1", description="new desc")], True, []))

    job = await store.get_job(job_id)
    assert job["closed_at"] is None
    assert job["score"] is None
    assert job["notified_at"] is not None
    assert job["user_state"] == "interested"
    assert job["description"] == "new desc"
    assert job_id in [j["id"] for j in await store.unscored_jobs(10)]
    cur = await store._db.execute("SELECT 1 FROM scores WHERE job_id=?", (job_id,))
    assert await cur.fetchone() is None

@pytest.mark.asyncio
async def test_routine_update_retains_score(store):
    cid = await store.upsert_company("A", "greenhouse", {"slug": "test"})
    await store.sync_jobs(cid, FetchResult([make_job(cid, "r1")], True, []))
    jobs = await store.list_jobs()
    job_id = jobs[0]["id"]
    await store.save_score(job_id, 90, "fit", "", "agy", "v1", "h")

    # Routine update
    await store.sync_jobs(cid, FetchResult([make_job(cid, "r1", description="new desc")], True, []))

    job = await store.get_job(job_id)
    assert job["closed_at"] is None
    assert job["score"] == 90
    assert job["description"] == "new desc"

# --- area 1: Runs table ---
@pytest.mark.asyncio
async def test_store_runs_crud_and_pruning(store, monkeypatch):
    import datetime as dt
    run1 = await store.create_run("manual")
    runs = await store.get_recent_runs(10)
    assert runs[0]["id"] == run1
    assert runs[0]["status"] == "running"

    await store.update_run(run1, "success", {"new_jobs": 5})
    runs = await store.get_recent_runs(10)
    assert runs[0]["status"] == "success"
    assert runs[0]["finished_at"] is not None
    assert json.loads(runs[0]["summary_json"])["new_jobs"] == 5

    for _ in range(205):
        await store.record_skipped_run("scheduled")

    runs = await store.get_recent_runs(300)
    assert len(runs) == 200
    assert runs[0]["status"] == "skipped"
    assert run1 not in [r["id"] for r in runs]

    run_stale = await store.create_run("manual")
    now_ts = dt.datetime.now(dt.timezone.utc).timestamp() + 86401

    class MockDatetime(dt.datetime):
        @classmethod
        def now(cls, tz=None):
            return dt.datetime.fromtimestamp(now_ts, tz=tz)

    monkeypatch.setattr("core.jobs.store.datetime", MockDatetime)

    stale_runs = await store.get_recent_runs(10)
    stale = next(r for r in stale_runs if r["id"] == run_stale)
    assert stale["status"] == "failed"

# --- area 2: Run status derivation ---
@pytest.mark.asyncio
async def test_service_run_status_derivation(store, monkeypatch, tmp_path):
    await store.upsert_company("C1", "greenhouse", {"slug": "c1"})
    await store.upsert_company("C2", "lever", {"slug": "c2"})

    class FailAdapter:
        async def fetch(self, cfg, client): raise RuntimeError("fail")
    class OkAdapter:
        async def fetch(self, cfg, client): return FetchResult([], True, [])

    resume = tmp_path / "resume.md"
    resume.write_text("resume")
    service = JobMonitorService(store, lambda: make_cfg_with_jobs(resume_path=str(resume)), AsyncMock())

    with patch("core.jobs.matcher.score_pending", AsyncMock(return_value={"scored": 0, "failed": 0})):
        with patch("core.jobs.digest.send_digest", AsyncMock(return_value={"sent": 0, "jobs_sent": 0, "overflow": 0})):
            monkeypatch.setattr("core.jobs.service.get_adapter", lambda _: FailAdapter())
            await service.run("manual")
            runs = await store.get_recent_runs(1)
            assert runs[0]["status"] == "failed"

            def mixed_get(name):
                return FailAdapter() if name == "greenhouse" else OkAdapter()
            monkeypatch.setattr("core.jobs.service.get_adapter", mixed_get)
            await service.run("manual")
            runs = await store.get_recent_runs(1)
            assert runs[0]["status"] == "partial"

            monkeypatch.setattr("core.jobs.service.get_adapter", lambda _: OkAdapter())
            await service.run("manual")
            runs = await store.get_recent_runs(1)
            assert runs[0]["status"] == "success"

@pytest.mark.asyncio
async def test_delivery_and_scorer_failures_mark_run_partial(store, tmp_path, monkeypatch):
    """Per-job scorer failures and undelivered digest chunks must make the
    run unhealthy (partial), not record success."""
    await store.upsert_company("A", "greenhouse", {"slug": "a"})

    class OkAdapter:
        async def fetch(self, cfg, client): return FetchResult([], True, [])

    monkeypatch.setattr("core.jobs.service.get_adapter", lambda _: OkAdapter())
    resume = tmp_path / "resume.md"
    resume.write_text("resume")
    service = JobMonitorService(store, lambda: make_cfg_with_jobs(resume_path=str(resume)), AsyncMock())
    with patch("core.jobs.matcher.score_pending", AsyncMock(return_value={"scored": 1, "failed": 2})):
        with patch("core.jobs.digest.send_digest", AsyncMock(return_value={"sent": 0, "jobs_sent": 0, "failed_chunks": 1, "overflow": 0})):
            summary = await service.run("manual")
    runs = await store.get_recent_runs(1)
    assert runs[0]["status"] == "partial"
    assert any("Scoring failed for 2" in e for e in summary["errors"])
    assert any("Digest delivery failed" in e for e in summary["errors"])


@pytest.mark.asyncio
async def test_context_note_partial_delivery_and_note_failure(store, tmp_path, monkeypatch):
    """The digest context note fires for confirmed jobs even when other chunks
    failed, and a failing note callback never degrades the run status."""
    await store.upsert_company("A", "greenhouse", {"slug": "a"})

    class OkAdapter:
        async def fetch(self, cfg, client): return FetchResult([], True, [])

    monkeypatch.setattr("core.jobs.service.get_adapter", lambda _: OkAdapter())
    resume = tmp_path / "resume.md"
    resume.write_text("resume")

    notes = []
    async def note(text): notes.append(text)

    digest_result = {"sent": 1, "jobs_sent": 1, "failed_chunks": 1, "overflow": 0,
                     "confirmed_candidates": [{"id": 7, "title": "SWE", "company_name": "A", "score": 90}]}
    service = JobMonitorService(store, lambda: make_cfg_with_jobs(resume_path=str(resume)),
                                AsyncMock(), context_note=note)
    with patch("core.jobs.matcher.score_pending", AsyncMock(return_value={"scored": 0, "failed": 0})):
        with patch("core.jobs.digest.send_digest", AsyncMock(return_value=digest_result)):
            await service.run("manual")
    assert len(notes) >= 1 and "#7 SWE @ A (90)" in notes[0]

    async def bad_note(text): raise RuntimeError("session gone")
    clean_result = {"sent": 1, "jobs_sent": 1, "failed_chunks": 0, "overflow": 0,
                    "confirmed_candidates": [{"id": 8, "title": "SWE", "company_name": "A", "score": 91}]}
    service2 = JobMonitorService(store, lambda: make_cfg_with_jobs(resume_path=str(resume)),
                                 AsyncMock(), context_note=bad_note)
    with patch("core.jobs.matcher.score_pending", AsyncMock(return_value={"scored": 0, "failed": 0})):
        with patch("core.jobs.digest.send_digest", AsyncMock(return_value=clean_result)):
            summary = await service2.run("manual")
    runs = await store.get_recent_runs(1)
    assert runs[0]["status"] == "success"
    assert not any("session gone" in e for e in summary["errors"])


@pytest.mark.asyncio
@patch("core.jobs.service.time.time", return_value=1234567890)
async def test_health_alerting_transitions(mock_time, store):
    notifier = AsyncMock()
    notifier.notify.return_value = True
    service = JobMonitorService(store, None, notifier)

    run1 = await store.create_run("manual")
    await store.update_run(run1, "failed", {"errors": ["e1", "e2"]})
    await service._send_health_alert(run1, "failed", {"errors": ["e1", "e2"]})
    assert notifier.notify.call_count == 1
    assert "Job monitor — failed run" in notifier.notify.call_args[0][0]
    assert "> e1\n> e2" in notifier.notify.call_args[0][0]
    assert "<t:1234567890:f>" in notifier.notify.call_args[0][0]
    notifier.notify.reset_mock()

    run2 = await store.create_run("manual")
    await store.update_run(run2, "failed", {"errors": ["e2"]})
    await service._send_health_alert(run2, "failed", {"errors": ["e2"]})
    assert notifier.notify.call_count == 0

    run3 = await store.create_run("manual")
    await store.update_run(run3, "success", {})
    await service._send_health_alert(run3, "success", {})
    assert notifier.notify.call_count == 1
    assert "Job monitor recovered" in notifier.notify.call_args[0][0]
    notifier.notify.reset_mock()

    run4 = await store.create_run("manual")
    await store.update_run(run4, "success", {})
    await service._send_health_alert(run4, "success", {})
    notifier.notify.reset_mock()

    await store.record_skipped_run("scheduled")
    run5 = await store.create_run("manual")
    await store.update_run(run5, "failed", {"errors": ["e5"]})
    await service._send_health_alert(run5, "failed", {"errors": ["e5"]})
    assert notifier.notify.call_count == 1
    assert "Job monitor — failed run" in notifier.notify.call_args[0][0]

# --- area 4: Atomic start ---
@pytest.mark.asyncio
async def test_service_concurrent_start_executes(store):
    import asyncio
    service = JobMonitorService(store, lambda: make_cfg_with_jobs(), AsyncMock())

    async def slow_run(source):
        await asyncio.sleep(0) # yield
        return {"fetched": 0, "errors": [], "new_jobs": 0, "scored": 0, "failed": 0, "matched_jobs": 0, "sent": 0}

    with patch.object(service, "_run", side_effect=slow_run):
        assert service.start("manual") is True
        assert service.start("manual") is False

        assert await service.run(source="scheduled") is None
        runs = await store.get_recent_runs(1)
        assert runs[0]["status"] == "skipped"

        await service._task

# --- area 5: Rescore ---
@pytest.mark.asyncio
async def test_stale_scores(store):
    cid = await store.upsert_company("A", "greenhouse", {"slug": "a"})
    await store.sync_jobs(cid, FetchResult([make_job(cid, "j1"), make_job(cid, "j2"), make_job(cid, "j3")], True, []))
    jobs = await store.list_jobs()

    await store.save_score(jobs[0]["id"], 90, "a", "b", "m1", "v1", "hash1")
    await store.save_score(jobs[1]["id"], 80, "a", "b", "m1", "v1", "hash_old")
    await store.save_score(jobs[2]["id"], 70, "a", "b", "m1", "v_old", "hash1")

    await store.mark_notified([jobs[1]["id"]])

    await store._db.execute("UPDATE jobs SET closed_at=? WHERE id=?", ("2023", jobs[2]["id"]))
    await store._db.commit()

    assert await store.count_stale_scores("hash1", "v1") == 1
    assert await store.reset_stale_scores("hash1", "v1") == 1

    unscored = await store.unscored_jobs(10)
    unscored_ids = [j["id"] for j in unscored]
    assert jobs[1]["id"] in unscored_ids
    assert jobs[0]["id"] not in unscored_ids
    assert jobs[2]["id"] not in unscored_ids

    j2_db = await store.get_job(jobs[1]["id"])
    assert j2_db["notified_at"] is not None

# --- area 6: Digest ---
@pytest.mark.asyncio
async def test_digest_jobs_sent_matches_confirmed(store):
    from core.jobs.digest import send_digest
    cid = await store.upsert_company("A", "greenhouse", {"slug": "a"})
    await store.sync_jobs(cid, FetchResult([make_job(cid, "j1", title="A"), make_job(cid, "j2", title="B")], True, []))
    jobs = await store.list_jobs()
    await store.save_score(jobs[0]["id"], 90, "a", "b", "m", "v", "h")
    await store.save_score(jobs[1]["id"], 85, "a", "b", "m", "v", "h")

    class MockNotifier:
        async def notify(self, msg):
            assert f"`#{jobs[0]['id']}`" in msg and f"`#{jobs[1]['id']}`" in msg
            return True

    res = await send_digest(store, MockNotifier(), threshold=70)
    assert res["jobs_sent"] == 2

    await store.sync_jobs(cid, FetchResult([make_job(cid, "j3")], True, []))
    jobs = await store.list_jobs()
    j3 = next(j for j in jobs if j["external_id"] == "j3")
    await store.save_score(j3["id"], 95, "a", "b", "m", "v", "h")

    class RejectNotifier:
        async def notify(self, msg): return False

    res2 = await send_digest(store, RejectNotifier(), threshold=70)
    assert res2["jobs_sent"] == 0

# --- area 7: Enrichment (detail fetch: update or close) ---
@pytest.mark.asyncio
async def test_enrich_details_updates_and_closes(store, monkeypatch):
    await store.upsert_company("C", "greenhouse", {"slug": "c"})

    jobs = [make_job(1, f"short{i}", description="short") for i in range(11)]
    jobs.append(make_job(1, "long", description="x" * 250))
    await store.sync_jobs(1, FetchResult(jobs, True, []))
    # A SCORED placeholder job must still be reachable (zombie detection)
    scored_zombie = next(j for j in await store.list_jobs() if j["external_id"] == "short0")
    await store.save_score(scored_zombie["id"], 45, "t", "", "m", "v1", "h")

    fetch_calls = []
    class DetailAdapter:
        async def fetch_details(self, job, client):
            fetch_calls.append(job.external_id)
            if job.external_id == "short0":
                return {"closed": True}
            if job.external_id == "short8":
                raise RuntimeError("fetch err")
            if job.external_id == "short9":
                return None
            return {"description": f"enriched_{job.external_id}",
                    "location": "Sunnyvale, CA, USA", "title": f"T {job.external_id}"}

    monkeypatch.setattr("core.jobs.service.get_adapter", lambda _: DetailAdapter())
    service = JobMonitorService(store, lambda: make_cfg_with_jobs(), AsyncMock())
    summary = {"warnings": []}
    await service._enrich_descriptions(AsyncMock(), [{"id": 1, "adapter": "greenhouse"}], summary)

    assert "long" not in fetch_calls          # real descriptions skipped
    assert len(fetch_calls) == 10             # cap respected
    assert summary.get("closed", 0) == 0
    assert any("Enrichment failed" in w for w in summary["warnings"])

    all_jobs = await store.list_jobs(include_closed=True)
    by_ext = {j["external_id"]: j for j in all_jobs}
    assert by_ext["short0"]["closed_at"] is None
    assert by_ext["short0"]["misses"] == 1
    assert by_ext["short8"]["description"] == "short"     # raise → untouched
    assert by_ext["short9"]["description"] == "short"     # None → untouched
    enriched = [j for j in all_jobs if j["description"].startswith("enriched_")]
    assert enriched and all(j["location"] == "Sunnyvale, CA, USA" for j in enriched)

    summary = {"warnings": []}
    await service._enrich_descriptions(
        AsyncMock(), [{"id": 1, "adapter": "greenhouse"}], summary
    )
    assert summary["closed"] == 1
    by_ext = {
        j["external_id"]: j
        for j in await store.list_jobs(include_closed=True)
    }
    assert by_ext["short0"]["closed_at"] is not None      # closed despite score
    # Closed job is excluded from scoring and digest selection
    assert by_ext["short0"]["id"] not in [j["id"] for j in await store.unscored_jobs(100)]
    cands, _ = await store.digest_candidates(0, 50)
    assert by_ext["short0"]["id"] not in [c["id"] for c in cands]


@pytest.mark.asyncio
async def test_enrich_details_dead_then_live_resets_misses(store, monkeypatch):
    cid = await store.upsert_company("C", "greenhouse", {"slug": "c"})
    await store.sync_jobs(
        cid, FetchResult([make_job(cid, "short", description="short")], True, [])
    )
    responses = [
        {"closed": True},
        {"description": "live description", "title": "Still live"},
    ]

    class DetailAdapter:
        async def fetch_details(self, job, client):
            return responses.pop(0)

    monkeypatch.setattr("core.jobs.service.get_adapter", lambda _: DetailAdapter())
    service = JobMonitorService(store, lambda: make_cfg_with_jobs(), AsyncMock())
    companies = [{"id": cid, "adapter": "greenhouse"}]

    await service._enrich_descriptions(AsyncMock(), companies, {"warnings": []})
    job = (await store.list_jobs())[0]
    assert job["misses"] == 1
    assert job["closed_at"] is None

    await service._enrich_descriptions(AsyncMock(), companies, {"warnings": []})
    job = (await store.list_jobs())[0]
    assert job["misses"] == 0
    assert job["closed_at"] is None
    assert job["description"] == "live description"


@pytest.mark.asyncio
async def test_jobs_needing_enrichment_oldest_first(store):
    cid = await store.upsert_company("C", "greenhouse", {"slug": "c"})
    await store.sync_jobs(cid, FetchResult([make_job(cid, "old", description="short")], True, []))
    await store._db.execute("UPDATE jobs SET last_seen_at='2020-01-01' WHERE external_id='old'")
    await store.sync_jobs(cid, FetchResult(
        [make_job(cid, "old", description="short"), make_job(cid, "new", description="short")], True, []))
    await store._db.execute("UPDATE jobs SET last_seen_at='2020-01-01' WHERE external_id='old'")
    await store._db.commit()
    rows = await store.jobs_needing_enrichment(200, 10)
    assert [r["external_id"] for r in rows][0] == "old"   # zombies not starved


# --- area 9: google.py fetch_details ---
@pytest.mark.asyncio
async def test_google_fetch_details_live_row():
    from core.jobs.adapters.custom.google import GoogleCareersAdapter
    ad = GoogleCareersAdapter()
    html_text = (FIXTURES / "google_detail_live.html").read_text()
    job = make_job(1, "101332260833108678", url="https://www.google.com/job/x")
    details = await ad.fetch_details(job, FakeClient(html_text))
    assert details["location"] == "Sunnyvale, CA, USA"
    assert details["title"].startswith("Staff Software Engineer")
    assert "closed" not in details and "<" not in details["description"]


@pytest.mark.asyncio
async def test_google_fetch_details_closed_and_mismatch():
    from core.jobs.adapters.custom.google import GoogleCareersAdapter
    ad = GoogleCareersAdapter()
    job = make_job(1, "103498301961052870", url="https://www.google.com/job/x")
    closed_html = (FIXTURES / "google_detail_closed.html").read_text()
    assert await ad.fetch_details(job, FakeClient(closed_html)) == {"closed": True}
    # A live row for a DIFFERENT requisition must never close or update
    live_html = (FIXTURES / "google_detail_live.html").read_text()
    details = await ad.fetch_details(job, FakeClient(live_html))
    assert details is None or "closed" not in details


@pytest.mark.asyncio
async def test_google_fetch_details_blobless_fallback_and_errors():
    from core.jobs.adapters.custom.google import GoogleCareersAdapter
    ad = GoogleCareersAdapter()
    job = make_job(1, "123", url="https://www.google.com/job/123")
    # No ds:0 blob → body-text fallback sliced at the qualifications heading
    html_text = (FIXTURES / "google_detail.html").read_text()
    details = await ad.fetch_details(job, FakeClient(html_text))
    assert details["description"].startswith("Minimum qualifications")
    assert "closed" not in details
    # Malformed blob → fallback, never closure
    broken = html_text.replace("<body>", "<body><script>AF_initDataCallback({key: 'ds:0', data:[[broken}, sideChannel: {}});</script>")
    details2 = await ad.fetch_details(job, FakeClient(broken))
    assert details2 is None or "closed" not in details2

    class RaisingClient:
        async def get(self, url, **kw):
            raise RuntimeError("network")

    # Network failures propagate so the service records a per-job warning.
    with pytest.raises(RuntimeError, match="network"):
        await ad.fetch_details(job, RaisingClient())

def test_load_scorer_inputs_combined_hash(tmp_path):
    resume = tmp_path / "resume.md"
    prefs = tmp_path / "prefs.md"
    resume.write_text("my resume")
    prefs.write_text("my prefs")

    rt, pt, h1, w = matcher.load_scorer_inputs(str(resume), str(prefs))
    assert rt == "my resume"
    assert pt == "my prefs"
    assert w is None

    # Missing prefs shouldn't crash, just yield empty prefs and different hash
    rt2, pt2, h2, w2 = matcher.load_scorer_inputs(str(resume), str(tmp_path / "missing.md"))
    assert rt2 == "my resume"
    assert pt2 == ""
    assert w2 is None
    assert h1 != h2

    # Unreadable prefs yields empty prefs and a warning
    prefs.chmod(0o000)
    import os
    if os.name != 'nt' and os.geteuid() != 0: # Skip on Windows or root where permissions behave differently
        rt3, pt3, h3, w3 = matcher.load_scorer_inputs(str(resume), str(prefs))
        assert pt3 == ""
        assert w3 is not None
        assert "unreadable" in w3.lower() or "permission" in w3.lower()
    prefs.chmod(0o644)

@pytest.mark.asyncio
async def test_digest_near_miss_chunking(store, tmp_path):
    cid = await store.upsert_company("A", "greenhouse", {"slug": "a"})
    # Job 1: strong match (75), Job 2: near miss (65), Job 3: weak (50)
    await store.sync_jobs(cid, FetchResult([make_job(cid, "r1"), make_job(cid, "r2"), make_job(cid, "r3")], True, []))
    jobs = await store.list_jobs(company_id=cid)

    j1_id = next(j["id"] for j in jobs if j["external_id"] == "r1")
    j2_id = next(j["id"] for j in jobs if j["external_id"] == "r2")
    j3_id = next(j["id"] for j in jobs if j["external_id"] == "r3")

    from core.jobs.digest import send_digest
    await store.save_score(j1_id, 75, "r1", "", "claude", "v2", "hash1")
    await store.save_score(j2_id, 65, "r2", "", "claude", "v2", "hash1")
    await store.save_score(j3_id, 50, "r3", "", "claude", "v2", "hash1")

    sent = []
    class DummyNotifier:
        async def notify(self, m):
            sent.append(m)
            return True
        async def notify_channel(self, c, p, m): pass

    res = await send_digest(store, DummyNotifier(), 70, 60)
    assert res["sent"] == 1
    assert len(sent) == 1
    msg = sent[0]

    assert "match **75**" in msg
    assert "### 📋 Near misses · 60–69" in msg
    assert "**65**" in msg
    assert "**50**" not in msg

# ─── Amendment-12 matrix: preferences, hashing, prompt ───────────────────────

def _write(p, text):
    p.write_text(text)
    return str(p)


def test_build_user_message_preferences_section():
    with_prefs = matcher.build_user_message("R", [], "no Singapore")
    without = matcher.build_user_message("R", [], "")
    assert "PREFERENCES:\nno Singapore" in with_prefs
    assert "PREFERENCES" not in without
    assert with_prefs.index("RESUME") < with_prefs.index("PREFERENCES") < with_prefs.index("JOBS")


def test_system_prompt_dealbreaker_wording():
    # Regression guard: the cap must stay tied to explicitly stated
    # preferences; the model must not invent dealbreakers.
    assert "explicitly stated preference" in matcher.SYSTEM_PROMPT
    assert "do not infer unstated dealbreakers" in matcher.SYSTEM_PROMPT
    assert "PREFERENCES" in matcher.SYSTEM_PROMPT


def test_prefs_normalization_all_empty_variants_hash_identically(tmp_path):
    import os
    resume = _write(tmp_path / "resume.md", "my resume")
    baseline = matcher.load_scorer_inputs(resume, str(tmp_path / "missing.md"))
    assert baseline[1] == "" and baseline[3] is None

    empty = matcher.load_scorer_inputs(resume, _write(tmp_path / "e.md", ""))
    ws = matcher.load_scorer_inputs(resume, _write(tmp_path / "w.md", " \n\t \n"))
    assert empty[1] == ws[1] == ""
    assert empty[2] == ws[2] == baseline[2]
    assert empty[3] is None and ws[3] is None   # no warning for missing/empty

    bad_utf8 = tmp_path / "bad.md"
    bad_utf8.write_bytes(b"\xff\xfe garbage \xff")
    b = matcher.load_scorer_inputs(resume, str(bad_utf8))
    assert b[1] == "" and b[2] == baseline[2]
    assert b[3] is not None                     # present-but-unreadable warns

    if os.name != "nt" and os.geteuid() != 0:
        locked = _write(tmp_path / "locked.md", "secret")
        os.chmod(locked, 0o000)
        try:
            l = matcher.load_scorer_inputs(resume, locked)
            assert l[1] == "" and l[2] == baseline[2] and l[3] is not None
        finally:
            os.chmod(locked, 0o644)


def test_prefs_truncated_before_hash_and_hash_sensitivity(tmp_path):
    resume = _write(tmp_path / "resume.md", "my resume")
    prefs = tmp_path / "prefs.md"

    prefs.write_text("x" * 4000 + "TAIL-A")
    h1 = matcher.load_scorer_inputs(resume, str(prefs))
    prefs.write_text("x" * 4000 + "TAIL-B")
    h2 = matcher.load_scorer_inputs(resume, str(prefs))
    assert len(h1[1]) == 4000
    assert h1[2] == h2[2]        # edits past the model-visible window: no re-stale

    prefs.write_text("CHANGED" + "x" * 3993 + "TAIL-A")
    h3 = matcher.load_scorer_inputs(resume, str(prefs))
    assert h3[2] != h1[2]        # edits inside the window change the hash

    resume2 = _write(tmp_path / "resume2.md", "different resume")
    h4 = matcher.load_scorer_inputs(resume2, str(prefs))
    assert h4[2] != h3[2]        # resume edits change the hash


def test_get_inputs_hash_matches_load_and_score_path(tmp_path):
    # get_inputs_hash (status + rescore endpoints) and load_scorer_inputs
    # (service scoring path) must agree, or rescoring loops forever.
    resume = _write(tmp_path / "resume.md", "my resume")
    prefs = _write(tmp_path / "prefs.md", "my prefs")
    assert matcher.get_inputs_hash(resume, prefs) == matcher.load_scorer_inputs(resume, prefs)[2]
    assert matcher.get_inputs_hash(str(tmp_path / "no-resume.md"), prefs) is None


@pytest.mark.asyncio
async def test_stale_scores_legacy_null_metadata(store):
    cid = await store.upsert_company("A", "greenhouse", {"slug": "a"})
    await store.sync_jobs(cid, FetchResult([make_job(cid, "r1")], True, []))
    jid = (await store.list_jobs())[0]["id"]
    await store._db.execute(
        "INSERT INTO scores (job_id, score, prompt_version, resume_hash) VALUES (?, 50, NULL, NULL)",
        (jid,))
    await store._db.commit()
    assert await store.count_stale_scores("h", "v2") == 1
    assert await store.reset_stale_scores("h", "v2") == 1
    assert (await store.get_job(jid))["score"] is None


# ─── Amendment-12 matrix: migrations ─────────────────────────────────────────

@pytest.mark.asyncio
async def test_migration_fresh_db_reaches_v4(store):
    cur = await store._db.execute("PRAGMA user_version")
    assert (await cur.fetchone())[0] == 4
    cur = await store._db.execute("SELECT near_miss_notified_at FROM jobs LIMIT 0")
    assert cur is not None
    cur = await store._db.execute("SELECT local_score FROM (SELECT score AS local_score FROM local_scores) LIMIT 0")
    assert cur is not None


@pytest.mark.asyncio
async def test_migration_v2_upgrades_to_v4_without_data_loss(tmp_path):
    import sqlite3 as sq
    from core.jobs.store import MIGRATIONS
    path = tmp_path / "old.db"
    con = sq.connect(path)
    con.executescript(MIGRATIONS[0])
    con.executescript(MIGRATIONS[1])
    con.execute("INSERT INTO companies (name, adapter) VALUES ('A', 'greenhouse')")
    con.execute("PRAGMA user_version = 2")
    con.commit()
    con.close()

    s = JobStore(path)
    await s.open()
    try:
        cur = await s._db.execute("PRAGMA user_version")
        assert (await cur.fetchone())[0] == 4
        await s._db.execute("SELECT near_miss_notified_at FROM jobs LIMIT 0")
        await s._db.execute("SELECT score FROM local_scores LIMIT 0")
        assert [c["name"] for c in await s.list_companies()] == ["A"]
    finally:
        await s.close()


# ─── Amendment-12 matrix: near-miss store queries ────────────────────────────

async def _seed_scored(store, scores, prompt="v2", h="hash1"):
    cid = await store.upsert_company("A", "greenhouse", {"slug": "a"})
    await store.sync_jobs(cid, FetchResult(
        [make_job(cid, f"r{i}") for i in range(len(scores))], True, []))
    ids = [j["id"] for j in sorted(await store.list_jobs(), key=lambda j: j["id"])]
    for jid, sc in zip(ids, scores):
        await store.save_score(jid, sc, "r", "", "claude", prompt, h)
    return ids


@pytest.mark.asyncio
async def test_near_miss_band_boundaries_and_exclusions(store):
    ids = await _seed_scored(store, [54, 55, 69, 70, 60, 60, 60])
    await store.close_job(ids[4])
    await store.set_user_state(ids[5], "dismissed")
    await store.mark_notified([ids[6]])

    rows, overflow = await store.near_miss_candidates(55, 69, 10)
    got = {r["id"] for r in rows}
    assert got == {ids[1], ids[2]}          # 54 out, 55/69 in, 70 above band
    assert overflow == 0
    strong, _ = await store.digest_candidates(70, 10)
    assert {r["id"] for r in strong} == {ids[3]}


@pytest.mark.asyncio
async def test_near_miss_two_stamp_interplay(store):
    ids = await _seed_scored(store, [65, 72])
    await store.mark_near_miss_notified([ids[0]])
    rows, _ = await store.near_miss_candidates(55, 69, 10)
    assert rows == []                        # near-miss stamped once, never again

    await store.save_score(ids[0], 75, "r", "", "claude", "v2", "hash1")
    strong, _ = await store.digest_candidates(70, 10)
    assert ids[0] in {r["id"] for r in strong}   # can still become a strong DM

    await store.mark_notified([ids[1]])
    await store.save_score(ids[1], 60, "r", "", "claude", "v2", "hash1")
    rows, _ = await store.near_miss_candidates(55, 69, 10)
    assert ids[1] not in {r["id"] for r in rows}  # strong-notified never re-DMs as near-miss


@pytest.mark.asyncio
async def test_near_miss_overflow_unstamped_and_resumes(store):
    await _seed_scored(store, [60] * 12)

    class OkNotifier:
        async def notify(self, m): return True

    from core.jobs import digest as digest_mod
    res = await digest_mod.send_digest(store, OkNotifier(), 70, 55)
    assert res["near_misses_sent"] == 10 and res["jobs_sent"] == 0
    rows, overflow = await store.near_miss_candidates(55, 69, 10)
    assert len(rows) == 2 and overflow == 0   # the two omitted stayed unstamped
    res2 = await digest_mod.send_digest(store, OkNotifier(), 70, 55)
    assert res2["near_misses_sent"] == 2


# ─── Amendment-12 matrix: digest formatting and delivery ─────────────────────

class _RecordingNotifier:
    def __init__(self, fail_indexes=()):
        self.sent, self._n, self._fail = [], 0, set(fail_indexes)

    async def notify(self, message):
        idx, self._n = self._n, self._n + 1
        if idx in self._fail:
            return False
        self.sent.append(message)
        return True


@pytest.mark.asyncio
async def test_send_digest_near_miss_only(store):
    ids = await _seed_scored(store, [60, 65])
    n = _RecordingNotifier()
    from core.jobs import digest as digest_mod
    res = await digest_mod.send_digest(store, n, 70, 55)
    assert res == {**res, "sent": 1, "jobs_sent": 0, "near_misses_sent": 2,
                   "failed_chunks": 0, "confirmed_candidates": []}
    assert len(n.sent) == 1
    assert n.sent[0].startswith("### 📋 Near misses · 55–69")
    assert "new job match" not in n.sent[0]
    for jid in ids:
        assert (await store.get_job(jid))["near_miss_notified_at"]


@pytest.mark.asyncio
async def test_send_digest_disabled_skips_query(store, monkeypatch):
    await _seed_scored(store, [60, 65])
    called = []

    async def spy(*a, **k):
        called.append(a)
        return [], 0

    monkeypatch.setattr(store, "near_miss_candidates", spy)
    from core.jobs import digest as digest_mod
    for nm_threshold in (0, 70, 80):   # disabled, ==, and > strong threshold
        res = await digest_mod.send_digest(store, _RecordingNotifier(), 70, nm_threshold)
        assert res["near_misses_sent"] == 0
    assert called == []


def test_build_chunks_both_overflow_footers():
    from core.jobs.digest import _build_chunks
    strong = [{"id": 1, "title": "T", "company_name": "A", "location": "L",
               "score": 90, "rationale": "r", "url": "https://x/1"}]
    near = [{"id": 2, "title": "T2", "company_name": "A", "location": "L", "score": 60}]
    chunks = _build_chunks(strong, 3, near, 4, (55, 69))
    text = "\n".join(c[0] for c in chunks)
    assert "…and 3 more in the dashboard" in text
    assert "…and 4 more" in text


def test_near_miss_lines_bounded_with_absurd_fields():
    from core.jobs.digest import MAX_MESSAGE_LENGTH, _build_chunks, _near_miss_block
    near = [{"id": i, "title": "T" * 500, "company_name": "C" * 500,
             "location": "L" * 500, "score": 60} for i in range(30)]
    line = _near_miss_block(near[0])
    assert len(line) < 200 and "…" in line
    chunks = _build_chunks([], 0, near, 0, (55, 69))
    assert all(len(c[0]) <= MAX_MESSAGE_LENGTH for c in chunks)
    assert all(c[0].startswith("### 📋 Near misses · 55–69") for c in chunks)
    # An implausibly long URL drops the link (no broken masked link) and keeps
    # every emitted chunk within budget even when a row starts a fresh chunk.
    long_url_near = [{"id": i, "title": "T", "company_name": "C", "score": 60,
                      "url": "https://x/" + "u" * 4000} for i in range(3)]
    lurl_line = _near_miss_block(long_url_near[0])
    assert "https://x" not in lurl_line and "](" not in lurl_line
    lurl_chunks = _build_chunks([], 0, long_url_near, 0, (55, 69))
    assert all(len(c[0]) <= MAX_MESSAGE_LENGTH for c in lurl_chunks)


def test_near_miss_header_never_orphaned_on_split():
    from core.jobs.digest import MAX_MESSAGE_LENGTH, _build_chunks
    # A strong chunk sized so the header fits but header+first row does not.
    strong = [{"id": 1, "title": "T", "company_name": "A", "location": "L",
               "score": 90, "rationale": "r" * 1810, "url": "https://x/1"}]
    near = [{"id": 2, "title": "NearMissRole", "company_name": "A",
             "location": "L", "score": 60}]
    chunks = _build_chunks(strong, 0, near, 0, (55, 69))
    for text, _s, n_ids in chunks:
        lines = [l for l in text.splitlines() if l.strip()]
        assert not lines[-1].startswith("### 📋 Near misses")   # never a bare trailing header
        if n_ids:
            assert "### 📋 Near misses · 55–69\n- NearMissRole" in text


@pytest.mark.asyncio
async def test_mixed_partial_delivery_stamps_per_chunk(store):
    ids = await _seed_scored(store, [90, 91, 60])
    # Long rationales force each strong match into its own chunk.
    for jid, sc in zip(ids[:2], (90, 91)):
        await store.save_score(jid, sc, "x" * 1500, "", "claude", "v2", "hash1")

    n = _RecordingNotifier(fail_indexes={1})   # second chunk fails
    from core.jobs import digest as digest_mod
    res = await digest_mod.send_digest(store, n, 70, 55)
    assert res["failed_chunks"] == 1
    stamped_strong = [jid for jid in ids[:2] if (await store.get_job(jid))["notified_at"]]
    assert len(stamped_strong) == 1            # only the delivered chunk's job
    near_stamped = (await store.get_job(ids[2]))["near_miss_notified_at"]
    delivered_near = any("Near misses" in m for m in n.sent)
    assert bool(near_stamped) == delivered_near  # stamp iff its chunk delivered


# ─── Amendment-12 matrix: service summary + settings validation ──────────────

@pytest.mark.asyncio
async def test_service_persists_near_misses_sent_and_no_context_note(store, tmp_path, monkeypatch):
    await store.upsert_company("A", "greenhouse", {"slug": "a"})

    class OkAdapter:
        async def fetch(self, cfg, client): return FetchResult([], True, [])

    monkeypatch.setattr("core.jobs.service.get_adapter", lambda _: OkAdapter())
    resume = tmp_path / "resume.md"
    resume.write_text("resume")
    notes = []

    async def note(text): notes.append(text)

    nm_only = {"sent": 1, "jobs_sent": 0, "failed_chunks": 0, "overflow": 0,
               "near_misses_sent": 3, "confirmed_candidates": []}
    service = JobMonitorService(store, lambda: make_cfg_with_jobs(resume_path=str(resume)),
                                AsyncMock(), context_note=note)
    with patch("core.jobs.matcher.score_pending", AsyncMock(return_value={"scored": 0, "failed": 0})):
        with patch("core.jobs.digest.send_digest", AsyncMock(return_value=nm_only)):
            await service.run("manual")
    runs = await store.get_recent_runs(1)
    assert json.loads(runs[0]["summary_json"])["near_misses_sent"] == 3
    assert notes == []                          # context notes stay strong-only


def _stub_cron_trigger(monkeypatch):
    """test_helix.py leaves bare apscheduler stubs in sys.modules; give
    put_jobs_settings a working CronTrigger regardless of suite order."""
    import sys
    mod = types.ModuleType("apscheduler.triggers.cron")

    class CronTrigger:
        @classmethod
        def from_crontab(cls, expr, timezone=None):
            if len(expr.split()) != 5:
                raise ValueError(f"bad cron: {expr!r}")
            return cls()

    mod.CronTrigger = CronTrigger
    monkeypatch.setitem(sys.modules, "apscheduler.triggers.cron", mod)


def _settings_cfg(**overrides):
    jobs = types.SimpleNamespace(
        enabled=False, schedule="0 3 * * *", score_threshold=70,
        near_miss_threshold=55, max_scored_per_run=30, scorer_backend="claude",
        scorer_model="test", resume_path="/r.md",
        preferences_path="/p.md", scorer_concurrency=3,
        us_only=True, rescore_min_score=30,
        hybrid_enabled=False,
        hybrid_local_model="gemma4-local-100k:latest",
        hybrid_escalation_threshold=40,
        hybrid_local_concurrency=1)
    for k, v in overrides.items():
        setattr(jobs, k, v)
    return types.SimpleNamespace(jobs=jobs, timezone="America/Los_Angeles")


@pytest.mark.asyncio
@pytest.mark.parametrize("body", [
    {"near_miss_threshold": "55"},      # numeric string
    {"near_miss_threshold": 55.0},      # integral float
    {"near_miss_threshold": 55.9},      # fractional float
    {"near_miss_threshold": True},      # bool
    {"near_miss_threshold": -5},        # negative
    {"near_miss_threshold": 70},        # == score_threshold
    {"near_miss_threshold": 80},        # > score_threshold
    {"score_threshold": "70"},          # strictness applies to peers too
    {"max_scored_per_run": 30.0},
    {"us_only": "yes"},                 # must be bool
    {"us_only": 1},                     # int is not bool
    {"rescore_min_score": 30.0},        # float rejected
    {"rescore_min_score": True},        # bool rejected
    {"rescore_min_score": -1},          # below range
    {"rescore_min_score": 101},         # above range
    {"hybrid_enabled": 1},             # must be bool
    {"hybrid_local_model": ""},        # required even while disabled
    {"hybrid_escalation_threshold": 40.0},
    {"hybrid_escalation_threshold": -1},
    {"hybrid_escalation_threshold": 101},
    {"hybrid_local_concurrency": True},
    {"hybrid_local_concurrency": 0},
    {"hybrid_local_concurrency": 11},
    {"hybrid_enabled": True, "scorer_backend": "ollama"},
])
async def test_put_jobs_settings_rejects_invalid(monkeypatch, body):
    import web.app as webapp
    from fastapi import HTTPException
    _stub_cron_trigger(monkeypatch)
    monkeypatch.setattr(webapp, "get_config", lambda: _settings_cfg())
    monkeypatch.setattr(webapp, "save_config", lambda cfg: pytest.fail("must not save"))
    with pytest.raises(HTTPException) as exc:
        await webapp.put_jobs_settings(body)
    assert exc.value.status_code == 422


@pytest.mark.asyncio
@pytest.mark.parametrize("cfg_over,body", [
    ({}, {"near_miss_threshold": 0}),                        # 0 disables
    ({"score_threshold": 0}, {"near_miss_threshold": 0,      # 0 valid even when
                              "score_threshold": 0}),        # strong threshold is 0
    ({}, {"near_miss_threshold": 69}),                       # top of the band
    ({}, {}),                                                # partial update keeps merged state valid
    ({}, {"us_only": True, "rescore_min_score": 42}),        # new config fields persist
    ({}, {"hybrid_enabled": True, "hybrid_local_model": "gemma4-local-100k:latest",
          "hybrid_escalation_threshold": 40, "hybrid_local_concurrency": 1}),
])
async def test_put_jobs_settings_accepts_valid(monkeypatch, cfg_over, body):
    import web.app as webapp
    _stub_cron_trigger(monkeypatch)
    monkeypatch.setattr(webapp, "_scheduler", None)
    cfg = _settings_cfg(**cfg_over)
    saved = []
    monkeypatch.setattr(webapp, "get_config", lambda: cfg)
    monkeypatch.setattr(webapp, "save_config", lambda c: saved.append(c))
    monkeypatch.setattr(webapp, "jobs_status", AsyncMock(return_value={"next_run": None}))
    await webapp.put_jobs_settings(body)
    assert saved
    
    if "near_miss_threshold" in body:
        assert saved[0].jobs.near_miss_threshold == body["near_miss_threshold"]
    if "us_only" in body:
        assert saved[0].jobs.us_only == body["us_only"]
    if "rescore_min_score" in body:
        assert saved[0].jobs.rescore_min_score == body["rescore_min_score"]
    for key in ("hybrid_enabled", "hybrid_local_model",
                "hybrid_escalation_threshold", "hybrid_local_concurrency"):
        if key in body:
            assert getattr(saved[0].jobs, key) == body[key]


@pytest.mark.asyncio
async def test_jobs_status_passes_rescore_floor(monkeypatch):
    import web.app as webapp
    from core.jobs.matcher import PROMPT_VERSION
    from unittest.mock import AsyncMock
    cfg = _settings_cfg()
    cfg.jobs.rescore_min_score = 42
    monkeypatch.setattr(webapp, "get_config", lambda: cfg)
    monkeypatch.setattr(webapp, "_jobs_ready", lambda: None)
    monkeypatch.setattr(webapp, "_scheduler", None)
    monkeypatch.setattr(webapp, "_job_service", AsyncMock(running=False))
    
    # Force get_inputs_hash to return true-ish
    monkeypatch.setattr("core.jobs.matcher.get_inputs_hash", lambda r, p: "hash123")
    
    mock_store = AsyncMock()
    mock_store.count_stale_scores.return_value = 5
    mock_store.get_recent_runs.return_value = []
    mock_store.list_companies.return_value = []
    mock_store.unscored_jobs.return_value = []
    monkeypatch.setattr(webapp, "_job_store", mock_store)
    
    res = await webapp.jobs_status()
    assert res["stale_scores"] == 5
    # verify the floor was passed down correctly (arg 3)
    mock_store.count_stale_scores.assert_awaited_with("hash123", PROMPT_VERSION, 42)


@pytest.mark.asyncio
async def test_rescore_stale_jobs_passes_rescore_floor(monkeypatch):
    import web.app as webapp
    from core.jobs.matcher import PROMPT_VERSION
    from unittest.mock import AsyncMock, Mock
    cfg = _settings_cfg()
    cfg.jobs.rescore_min_score = 42
    monkeypatch.setattr(webapp, "get_config", lambda: cfg)
    monkeypatch.setattr(webapp, "_jobs_ready", lambda: None)
    
    monkeypatch.setattr("core.jobs.matcher.get_inputs_hash", lambda r, p: "hash123")
    
    mock_store = AsyncMock()
    mock_store.reset_stale_scores.return_value = 2
    monkeypatch.setattr(webapp, "_job_store", mock_store)
    
    mock_service = Mock(running=False)
    monkeypatch.setattr(webapp, "_job_service", mock_service)
    
    res = await webapp.rescore_stale_jobs()
    assert res["reset_count"] == 2
    # verify the floor was passed down correctly (arg 3)
    mock_store.reset_stale_scores.assert_awaited_with("hash123", PROMPT_VERSION, 42)


# ─── Amendment-12 matrix: setup template seeding ─────────────────────────────

def test_setup_seeds_preferences_template_without_overwrite(tmp_path):
    import setup as setup_mod
    ws = tmp_path / "workspace"
    (ws / "jobs").mkdir(parents=True)
    (ws / "jobs" / "resume.md").write_text("MY RESUME")

    setup_mod._copy_templates(ws)
    prefs = ws / "jobs" / "preferences.md"
    assert prefs.exists() and "Dealbreakers" in prefs.read_text()
    assert (ws / "jobs" / "resume.md").read_text() == "MY RESUME"

    prefs.write_text("MY EDITS")
    setup_mod._copy_templates(ws)
    assert prefs.read_text() == "MY EDITS"      # re-runs never clobber


def test_load_scorer_inputs_never_creates_prefs_file(tmp_path):
    resume = _write(tmp_path / "resume.md", "r")
    custom = tmp_path / "custom" / "prefs.md"
    matcher.load_scorer_inputs(resume, str(custom))
    assert not custom.exists() and not custom.parent.exists()

@pytest.mark.asyncio
async def test_wave_semantics_and_hard_failures(store):
    cid = await store.upsert_company("A", "greenhouse", {"slug": "test"})
    # 5 jobs: testing final partial wave and failures
    jobs = [make_job(cid, f"r{i}") for i in range(5)]
    await store.sync_jobs(cid, FetchResult(jobs, True, []))
    pending = await store.list_jobs()
    
    backend = AsyncMock()
    backend.name = "claude"
    backend.preflight.return_value = None
    
    call_records = []
    
    async def mock_score(model, resume, job_list, prefs=""):
        job = job_list[0]
        call_records.append(job["id"])
        
        # job 3 throws hard error (second wave)
        if job["external_id"] == "r3":
            raise RuntimeError("hard error in wave 2")
            
        return [{"job_id": job["id"], "score": 80, "rationale": "r", "missing_skills": ""}]
        
    backend.score_batch.side_effect = mock_score
    
    cfg = make_jobs_cfg(scorer_backend="claude", scorer_model="test", max_scored_per_run=10, scorer_concurrency=3)
    with patch("core.jobs.matcher.get_backend", return_value=backend):
        out = await matcher.score_pending(store, cfg, "resume", "", "hash1")
        
    # First wave (r0, r1, r2) succeeds
    # Second wave (r3, r4) hits hard failure on r3. r4 succeeds.
    # Because hard failure in wave 2, r4 is saved, r3 is not soft-retried, aborts.
    assert "scored" in out
    assert out["scored"] == 4
    assert out["failed"] == 0
    assert "errors" in out
    assert len(out["errors"]) == 1
    assert "hard error in wave 2" in out["errors"][0]
    
@pytest.mark.asyncio
async def test_hard_failure_during_soft_retry(store):
    cid = await store.upsert_company("A", "greenhouse", {"slug": "test"})
    await store.sync_jobs(cid, FetchResult([make_job(cid, "r1")], True, []))
    
    backend = AsyncMock()
    backend.name = "claude"
    backend.preflight.return_value = None
    
    call_count = 0
    async def mock_score(model, resume, job_list, prefs=""):
        nonlocal call_count
        call_count += 1
        if call_count == 1:
            return None # Trigger soft retry
        raise RuntimeError("hard failure on soft retry")
        
    backend.score_batch.side_effect = mock_score
    
    cfg = make_jobs_cfg(scorer_backend="claude", scorer_model="test", scorer_concurrency=1)
    with patch("core.jobs.matcher.get_backend", return_value=backend):
        out = await matcher.score_pending(store, cfg, "resume", "", "hash1")
        
    assert "errors" in out
    assert "hard failure on soft retry" in out["errors"][0]

def test_uncapped_jd():
    from core.jobs.matcher import build_user_message, JD_MAX_CHARS
    
    assert JD_MAX_CHARS == 24000
    
    long_desc = "A" * 15000
    j = {"id": 1, "title": "SWE", "description": long_desc}
    msg = build_user_message("resume", [j])
    assert long_desc in msg # Should not be truncated
    
    way_too_long = "B" * 25000
    j2 = {"id": 2, "title": "SWE", "description": way_too_long}
    msg2 = build_user_message("resume", [j2])
    assert "B" * 24000 in msg2
    assert "B" * 24001 not in msg2

@pytest.mark.asyncio
async def test_subprocess_cleanup_on_timeout():
    from core.cli_backend import call_claude_text_only
    import asyncio
    
    with patch("core.cli_backend.asyncio.create_subprocess_exec") as spawn:
        proc = AsyncMock()
        proc.communicate.side_effect = asyncio.TimeoutError()
        from unittest.mock import MagicMock
        proc.kill = MagicMock()
        proc.wait = AsyncMock()
        spawn.return_value = proc
        
        with pytest.raises(TimeoutError):
            await call_claude_text_only("m", "s", "u", 1)
            
        proc.kill.assert_called_once()
        proc.wait.assert_awaited_once()


# ─── US-only location filter + rescore floor (skip-at-scoring) ──────────────

from core.jobs.location import is_us_location


@pytest.mark.parametrize("loc,expected", [
    ("Los Angeles, USA", True),
    ("San Francisco, CA", True),
    ("Austin, Texas", True),
    ("Remote - USA", True),
    ("United States ", True),
    ("Los Angeles, USA; Sydney, Australia", True),   # any US office -> keep
    ("Mercer Island, USA; Redwood City, USA", True),
    ("Shanghai, China", False),
    ("Singapore", False),
    ("Sydney, Australia", False),
    ("London, United Kingdom", False),
    ("Toronto, Canada", False),                       # explicit Canada guard
    ("Berlin, Germany", False),
    (None, True),                                     # unknown -> fail open
    ("", True),
    ("   ", True),
    ("Vancouver, Canada; Seattle, WA", True),
    ("Lausanne, Switzerland", False),
    ("Medusa, Greece", False),
    ("Remote - US", True),
    ("Boston, United Kingdom", False),
    ("Indianapolis, IN", True),                       # 'india' must not false-match
    ("Chinatown, San Francisco", True),               # 'china' must not false-match
])
def test_is_us_location(loc, expected):
    assert is_us_location(loc) is expected


@pytest.mark.asyncio
async def test_unscored_jobs_us_only_filter(store):
    cid = await store.upsert_company("A", "greenhouse", {"slug": "a"})
    jobs = [
        make_job(cid, "us1", location="Los Angeles, USA"),
        make_job(cid, "cn1", location="Shanghai, China"),
        make_job(cid, "multi", location="Los Angeles, USA; Sydney, Australia"),
        make_job(cid, "blank", location=None),
        make_job(cid, "sg1", location="Singapore"),
    ]
    await store.sync_jobs(cid, FetchResult(jobs, True, []))

    all_ids = {j["external_id"]: j["id"] for j in await store.list_jobs()}
    # us_only off: every unscored job is a candidate
    off = {j["id"] for j in await store.unscored_jobs(100, us_only=False)}
    assert off == set(all_ids.values())
    # us_only on: non-US (China, Singapore) skipped; US + multi-office + blank kept
    on = {j["id"] for j in await store.unscored_jobs(100, us_only=True)}
    assert all_ids["us1"] in on and all_ids["multi"] in on and all_ids["blank"] in on
    assert all_ids["cn1"] not in on and all_ids["sg1"] not in on


@pytest.mark.asyncio
async def test_unscored_jobs_us_only_respects_limit(store):
    cid = await store.upsert_company("A", "greenhouse", {"slug": "a"})
    # interleave non-US so a naive SQL LIMIT would starve US jobs
    jobs = []
    for i in range(5):
        jobs.append(make_job(cid, f"cn{i}", location="Shanghai, China"))
        jobs.append(make_job(cid, f"us{i}", location="Seattle, WA"))
    await store.sync_jobs(cid, FetchResult(jobs, True, []))
    
    # Force distinct first_seen_at so we can test newest-first order
    for i in range(5):
        # f"{i:02d}" ensures string sorting works nicely (00, 01, ..., 04)
        await store._db.execute("UPDATE jobs SET first_seen_at = ? WHERE external_id = ?", (f"2023-01-01T00:00:{i*2:02d}Z", f"cn{i}"))
        await store._db.execute("UPDATE jobs SET first_seen_at = ? WHERE external_id = ?", (f"2023-01-01T00:00:{i*2+1:02d}Z", f"us{i}"))
    await store._db.commit()

    picked = await store.unscored_jobs(3, us_only=True)
    assert len(picked) == 3
    # Expect newest US jobs: us4, us3, us2
    assert [j["external_id"] for j in picked] == ["us4", "us3", "us2"]

@pytest.mark.asyncio
async def test_stale_reset_integration_us_only(store):
    cid = await store.upsert_company("A", "greenhouse", {"slug": "a"})
    await store.sync_jobs(cid, FetchResult(
        [make_job(cid, "cn_stale", location="Shanghai, China"),
         make_job(cid, "us_stale", location="Los Angeles, USA")], True, []))
    ids = {j["external_id"]: j["id"] for j in await store.list_jobs()}
    
    # Both scored under an old prompt version -> stale vs "v3"
    await store.save_score(ids["cn_stale"], 90, "r", "", "claude:m", "v2", "h")
    await store.save_score(ids["us_stale"], 90, "r", "", "claude:m", "v2", "h")
    
    # Reset stale scores
    count = await store.reset_stale_scores("h", "v3", 30)
    assert count == 2
    
    # Fetch unscored with us_only=True
    picked = await store.unscored_jobs(10, us_only=True)
    assert len(picked) == 1
    assert picked[0]["external_id"] == "us_stale"


@pytest.mark.asyncio
async def test_rescore_floor_excludes_low_scores(store):
    cid = await store.upsert_company("A", "greenhouse", {"slug": "a"})
    await store.sync_jobs(cid, FetchResult(
        [make_job(cid, "hi"), make_job(cid, "lo")], True, []))
    ids = {j["external_id"]: j["id"] for j in await store.list_jobs()}
    # both scored under an old prompt version -> stale vs "v3"
    await store.save_score(ids["hi"], 82, "r", "", "claude:m", "v2", "h")
    await store.save_score(ids["lo"], 12, "r", "", "claude:m", "v2", "h")
    
    # floor 30 boundary: job scored exactly 30 is counted/re-queued, 29 is NOT
    await store.save_score(ids["lo"], 29, "r", "", "claude:m", "v2", "h")
    ids["mid"] = (await store.upsert_company("A", "greenhouse", {"slug": "a"})) # hack to just get another job
    await store.sync_jobs(cid, FetchResult([make_job(cid, "mid")], True, []))
    ids["mid"] = [j["id"] for j in await store.list_jobs() if j["external_id"] == "mid"][0]
    await store.save_score(ids["mid"], 30, "r", "", "claude:m", "v2", "h")

    # floor 30: hi(82) and mid(30) count, lo(29) does not
    assert await store.count_stale_scores("h", "v3", 30) == 2
    assert await store.reset_stale_scores("h", "v3", 30) == 2
    # the 29 job kept its score (not re-queued), the high & mid jobs were nulled
    assert (await store.get_job(ids["lo"]))["score"] == 29
    assert (await store.get_job(ids["mid"]))["score"] is None
    assert (await store.get_job(ids["hi"]))["score"] is None
    # floor 0: all three are stale
    await store.save_score(ids["hi"], 82, "r", "", "claude:m", "v2", "h")
    await store.save_score(ids["mid"], 30, "r", "", "claude:m", "v2", "h")
    assert await store.count_stale_scores("h", "v3", 0) == 3

def test_mask_link_helper():
    from core.jobs.digest import _mask_link
    assert _mask_link("t(e)s t", "http://x") == "[t(e)s t](http://x)"
    assert _mask_link("a[b]c\\d", "http://x") == "[a(b)c/d](http://x)"
    assert _mask_link("link", "http://x?a=1&b=2%20") == "[link](http://x?a=1&b=2%20)"
    assert _mask_link("title", None) == "title"
    assert _mask_link("title", "ftp://host") == "title"
    assert _mask_link("a]b", "http://x") == "[a)b](http://x)"

def test_job_block_no_url():
    from core.jobs.digest import _job_block
    cand = {"id": 1, "title": "SWE", "company_name": "A"}
    block = _job_block(cand)
    assert block.startswith("## 🎯 SWE\n")

def test_job_block_no_location():
    from core.jobs.digest import _job_block
    cand = {"id": 1, "title": "SWE", "company_name": "A", "location": "  "}
    block = _job_block(cand)
    assert "-# A · match **0**" in block
    assert "No location specified" not in block

def test_near_miss_block_includes_location():
    from core.jobs.digest import _near_miss_block
    row = _near_miss_block({"id": 1, "title": "SWE", "company_name": "Acme",
                            "location": "Seattle, WA", "score": 66, "url": "http://x"})
    assert row == "- [SWE](http://x) · Acme · Seattle, WA · **66**"
    # Location omitted (not "No location specified") when blank.
    blank = _near_miss_block({"id": 2, "title": "SWE", "company_name": "Acme",
                              "location": "  ", "score": 61})
    assert blank == "- SWE · Acme · **61**"
    assert "No location" not in blank

def test_near_miss_block_includes_detected_date():
    from core.jobs.digest import _near_miss_block
    from datetime import datetime, timezone
    ts = int(datetime(2026, 7, 21, 19, 0, 0, tzinfo=timezone.utc).timestamp())
    row = _near_miss_block({"id": 1, "title": "SWE", "company_name": "Acme",
                            "location": "SF", "score": 66, "url": "http://x",
                            "first_seen_at": "2026-07-21T19:00:00+00:00"})
    assert row.endswith(f"**66** · <t:{ts}:R>")
    # Missing / unparseable first_seen_at -> no date segment, no crash.
    assert "<t:" not in _near_miss_block({"id": 2, "title": "X", "company_name": "A", "score": 60})
    assert "<t:" not in _near_miss_block({"id": 3, "title": "X", "company_name": "A",
                                          "score": 60, "first_seen_at": "not-a-date"})

def test_job_block_multiline_rationale():
    from core.jobs.digest import _job_block
    cand = {"id": 1, "title": "SWE", "rationale": "line1\nline2\nline3"}
    block = _job_block(cand)
    assert "> line1\n> line2\n> line3" in block

def test_job_block_prefixes():
    from core.jobs.digest import _job_block
    cand = {"id": 1, "title": "SWE", "company_name": "A", "url": "http://x"}
    block = _job_block(cand)
    assert block.startswith("## 🎯 [SWE](http://x)\n-# A")

def test_build_chunks_tall_blocks():
    from core.jobs.digest import _build_chunks
    cand2 = {"id": 1, "title": "SWE", "company_name": "A", "rationale": "r\n" * 500, "url": "http://x"}
    chunks2 = _build_chunks([cand2, cand2], 0, [], 0, (0,0))
    assert len(chunks2) == 2

def test_recap_pathological_long_field():
    from core.jobs.digest import _build_recap_message
    long_title = "A" * 3000
    long_url = "http://" + "x" * 3000
    msg = _build_recap_message([{"id": 1, "title": long_title, "url": long_url, "company_name": "C"}])
    assert msg is not None
    assert len(msg) <= 1900
    assert "-# Best still-open matches, newest first" in msg
    assert "[" not in msg  # It skips the row completely


@pytest.mark.asyncio
async def test_service_passes_us_only_to_digest(store, monkeypatch, tmp_path):
    resume = tmp_path / "resume.md"
    resume.write_text("resume")
    cfg = make_cfg_with_jobs(resume_path=str(resume), us_only=True)
    service = JobMonitorService(store, lambda: cfg, AsyncMock())
    
    with patch("core.jobs.service.get_adapter", lambda _: AsyncMock()):
        with patch("core.jobs.matcher.score_pending", AsyncMock(return_value={"scored": 0, "failed": 0})):
            digest_mock = AsyncMock(return_value={"sent": 0, "jobs_sent": 0, "overflow": 0})
            with patch("core.jobs.digest.send_digest", digest_mock):
                await service.run()
                assert digest_mock.call_count == 1
                assert digest_mock.call_args.kwargs.get("us_only") is True


@pytest.mark.asyncio
async def test_us_only_store_methods(store):
    cid = await store.upsert_company("A", "greenhouse", {"slug": "a"})
    # 3 jobs: one US, one SG, one blank
    await store.sync_jobs(cid, FetchResult(
        [make_job(cid, "sg", location="Singapore"),
         make_job(cid, "us", location="San Francisco, CA"),
         make_job(cid, "blank", location="   ")], True, []))
    jobs = await store.list_jobs()
    ids = {j["external_id"]: j["id"] for j in jobs}
    
    # Score them all high so they qualify for digest/near-miss/recap
    for j in jobs:
        await store.save_score(j["id"], 90, "r", "", "claude:m", "v2", "h")
        
    # digest_candidates
    cand_all, _ = await store.digest_candidates(80, 10, us_only=False)
    assert len(cand_all) == 3
    cand_us, _ = await store.digest_candidates(80, 10, us_only=True)
    assert len(cand_us) == 2
    assert "sg" not in {c["external_id"] for c in cand_us}
    
    # near_miss_candidates
    await store._db.execute("UPDATE scores SET score = 60") # move to near-miss
    await store._db.commit()
    nm_all, _ = await store.near_miss_candidates(50, 70, 10, us_only=False)
    assert len(nm_all) == 3
    nm_us, _ = await store.near_miss_candidates(50, 70, 10, us_only=True)
    assert len(nm_us) == 2
    assert "sg" not in {c["external_id"] for c in nm_us}
    
    # top_recent_matches
    await store._db.execute("UPDATE scores SET score = 90") # move back up
    await store._db.commit()
    picks_all = await store.top_recent_matches(80, limit=5, us_only=False)
    assert len(picks_all) == 3
    picks_us = await store.top_recent_matches(80, limit=5, us_only=True)
    assert len(picks_us) == 2
    assert "sg" not in {c["external_id"] for c in picks_us}


@pytest.mark.asyncio
async def test_us_only_overflow(store):
    cid = await store.upsert_company("A", "greenhouse", {"slug": "a"})
    # 3 US + 2 foreign qualifying, limit 2
    jobs = [
        make_job(cid, "f1", location="London"),
        make_job(cid, "f2", location="Tokyo"),
        make_job(cid, "u1", location="NY, USA"),
        make_job(cid, "u2", location="SF, CA"),
        make_job(cid, "u3", location="Austin, TX"),
    ]
    await store.sync_jobs(cid, FetchResult(jobs, True, []))
    
    # Give them distinct first_seen_at
    for i, j in enumerate(jobs):
        await store._db.execute("UPDATE jobs SET first_seen_at = ? WHERE external_id = ?",
                                (f"2023-01-01T00:00:0{i}Z", j.external_id))
    await store._db.commit()
        
    for j in await store.list_jobs():
        await store.save_score(j["id"], 90, "r", "", "claude:m", "v2", "h")
        
    cand, overflow = await store.digest_candidates(80, 2, us_only=True)
    # The 2 newest US rows should be picked (u3 and u2 have latest timestamps since they were inserted last)
    assert len(cand) == 2
    assert cand[0]["external_id"] == "u3"
    assert cand[1]["external_id"] == "u2"
    assert overflow == 1 # 3 eligible - 2 limit = 1


@pytest.mark.asyncio
async def test_send_digest_end_to_end_us_only(store):
    cid = await store.upsert_company("A", "greenhouse", {"slug": "a"})
    jobs = [
        make_job(cid, "f_nm", location="London"), # foreign near-miss
        make_job(cid, "f_strong", location="Tokyo"), # foreign pick (strong)
        make_job(cid, "u_nm", location="NY, USA"), # US near-miss
    ]
    await store.sync_jobs(cid, FetchResult(jobs, True, []))
    ids = {j["external_id"]: j["id"] for j in await store.list_jobs()}
    
    await store.save_score(ids["f_nm"], 60, "r", "", "claude:m", "v2", "h")
    await store.save_score(ids["f_strong"], 95, "r", "", "claude:m", "v2", "h")
    await store.save_score(ids["u_nm"], 65, "r", "", "claude:m", "v2", "h")
    
    sent = []
    class DummyNotifier:
        async def notify(self, m):
            sent.append(m)
            return True
            
    from core.jobs import digest as digest_mod
    res = await digest_mod.send_digest(store, DummyNotifier(), 70, 50, us_only=True)
    
    # foreign strong neither sent nor stamped
    assert not (await store.get_job(ids["f_strong"]))["notified_at"]
    # foreign near-miss neither sent nor stamped
    assert not (await store.get_job(ids["f_nm"]))["near_miss_notified_at"]
    # US near miss stamped
    assert (await store.get_job(ids["u_nm"]))["near_miss_notified_at"]
    
    assert res["sent"] == 1
    assert "Tokyo" not in sent[0]
    assert "London" not in sent[0]
    assert "NY, USA" in sent[0]


def test_parse_scores_rejects_malformed_items():
    from core.jobs.matcher import parse_scores
    raw = json.dumps([
        {"job_id": 1, "score": True, "rationale": "", "missing_skills": ""},
        {"job_id": 2, "score": 50, "rationale": ["not", "text"], "missing_skills": ""},
        {"job_id": 3, "score": 70, "rationale": "fine", "missing_skills": ""},
        "not an object",
    ])
    assert [item["job_id"] for item in parse_scores(raw)] == [3]


@pytest.mark.asyncio
async def test_changed_posting_drops_cached_gemma_score(tmp_path):
    from core.jobs.store import JobStore
    store = JobStore(tmp_path / "jobs.db")
    await store.open()
    try:
        await store._db.execute(
            "INSERT INTO companies (id, name, adapter) VALUES (1, 'Acme', 'greenhouse')")
        await store._db.execute(
            "INSERT INTO jobs (id, company_id, external_id, title, url, description, location,"
            " first_seen_at, last_seen_at) VALUES (1, 1, 'x', 'Engineer', 'u', 'old', 'NYC', 'n', 'n')")
        await store._db.commit()
        await store.save_local_score(1, 10, "r", "", "gemma", "v1", "h")
        await store.update_job_details(1, {"description": "old"})
        cur = await store._db.execute("SELECT COUNT(*) FROM local_scores")
        assert (await cur.fetchone())[0] == 1
        await store.update_job_details(1, {"description": "new text"})
        cur = await store._db.execute("SELECT COUNT(*) FROM local_scores")
        assert (await cur.fetchone())[0] == 0
    finally:
        await store.close()


@pytest.mark.asyncio
async def test_failed_migration_leaves_version_unchanged(tmp_path, monkeypatch):
    import aiosqlite
    from core.jobs import store as store_module
    path = tmp_path / "jobs.db"
    broken = list(store_module.MIGRATIONS[:-1]) + [
        "CREATE TABLE local_scores (job_id INTEGER); CREATE TABLE nope (;"]
    monkeypatch.setattr(store_module, "MIGRATIONS", broken)
    with pytest.raises(Exception):
        await store_module.JobStore(path).open()
    async with aiosqlite.connect(path) as db:
        version = (await (await db.execute("PRAGMA user_version")).fetchone())[0]
        tables = [r[0] for r in await (await db.execute(
            "SELECT name FROM sqlite_master WHERE name='local_scores'")).fetchall()]
    assert version == len(broken) - 1 and tables == []


# --- Google removed-posting page (Dec 2026 layout) and unlisted-job liveness ---
@pytest.mark.asyncio
async def test_google_fetch_details_not_found_page():
    from core.jobs.adapters.custom.google import GoogleCareersAdapter
    ad = GoogleCareersAdapter()
    html_text = (FIXTURES / "google_detail_not_found.html").read_text()
    job = make_job(1, "137359440260014790", url="https://www.google.com/job/x")
    assert await ad.fetch_details(job, FakeClient(html_text)) == {"closed": True}
    # The same page for a different requisition id must never close a job.
    other = make_job(1, "999", url="https://www.google.com/job/999")
    details = await ad.fetch_details(other, FakeClient(html_text))
    assert details is None or "closed" not in details
    # Empty ds:0 without the not-found heading is ambiguous: no closure.
    blank = html_text.replace("Job not found.", "Loading")
    details = await ad.fetch_details(job, FakeClient(blank))
    assert details is None or "closed" not in details


@pytest.mark.asyncio
async def test_check_unlisted_jobs_closes_gone_and_refreshes_live(store, monkeypatch):
    cid = await store.upsert_company("G", "google", {"queries": ["swe"]})
    await store.sync_jobs(cid, FetchResult(
        [make_job(cid, "gone"), make_job(cid, "live"), make_job(cid, "ambiguous"),
         make_job(cid, "listed")], False, []))
    await store._db.execute(
        "UPDATE jobs SET last_seen_at='2020-01-01' WHERE external_id IN ('gone','live','ambiguous')")
    await store._db.commit()
    calls = []

    class Adapter:
        needs_liveness_checks = True
        async def fetch_details(self, job, client):
            calls.append(job.external_id)
            return {"gone": {"closed": True},
                    "live": {"title": "Still here", "location": "MTV", "description": "d"},
                    "ambiguous": {"description": "body text only"}}[job.external_id]

    monkeypatch.setattr("core.jobs.service.get_adapter", lambda _: Adapter())
    service = JobMonitorService(store, lambda: make_cfg_with_jobs(), AsyncMock())
    companies = [{"id": cid, "adapter": "google"}]
    summary = {"warnings": []}
    await service._check_unlisted_jobs(AsyncMock(), companies, summary, "2026-01-01")
    assert "listed" not in calls                      # seen in this run's listing
    by_ext = {j["external_id"]: j for j in await store.list_jobs(include_closed=True)}
    assert by_ext["gone"]["misses"] == 1 and by_ext["gone"]["closed_at"] is None
    assert by_ext["live"]["last_seen_at"] > "2026-01-01" and by_ext["live"]["misses"] == 0
    assert by_ext["ambiguous"]["last_seen_at"] == "2020-01-01"

    await service._check_unlisted_jobs(AsyncMock(), companies, summary, "2026-01-01")
    by_ext = {j["external_id"]: j for j in await store.list_jobs(include_closed=True)}
    assert by_ext["gone"]["closed_at"] is not None and summary["closed"] == 1
    assert calls.count("live") == 1                   # refreshed job left the queue


@pytest.mark.asyncio
async def test_check_unlisted_jobs_skips_complete_sources(store, monkeypatch):
    cid = await store.upsert_company("C", "greenhouse", {"slug": "c"})
    await store.sync_jobs(cid, FetchResult([make_job(cid, "a")], True, []))

    class Adapter:  # no needs_liveness_checks flag
        async def fetch_details(self, job, client):
            raise AssertionError("complete sources close jobs through listings")

    monkeypatch.setattr("core.jobs.service.get_adapter", lambda _: Adapter())
    service = JobMonitorService(store, lambda: make_cfg_with_jobs(), AsyncMock())
    await service._check_unlisted_jobs(AsyncMock(), [{"id": cid, "adapter": "greenhouse"}],
                                       {"warnings": []}, "2999-01-01")


# --- Review fixes: per-job scorer failures, liveness double-count, Google queries ---
async def _score_row(store, job_id):
    cur = await store._db.execute("SELECT score, attempts FROM scores WHERE job_id=?", (job_id,))
    return await cur.fetchone()


def _per_job_backend(poison_ext, exc):
    backend = AsyncMock()
    backend.name = "claude"
    backend.preflight.return_value = None

    async def mock_score(model, resume, job_list, prefs=""):
        job = job_list[0]
        if job["external_id"] == poison_ext:
            raise exc
        return [{"job_id": job["id"], "score": 80, "rationale": "r", "missing_skills": ""}]

    backend.score_batch.side_effect = mock_score
    return backend


@pytest.mark.asyncio
@pytest.mark.parametrize("exc_kind", ["invalid_output", "context"])
async def test_per_job_scorer_failure_retires_poison_job(store, exc_kind):
    from core.cli_backend import InvalidScorerOutput
    exc = (InvalidScorerOutput("Scorer returned invalid output") if exc_kind == "invalid_output"
           else matcher.OllamaContextError("job too large"))
    cid = await store.upsert_company("A", "greenhouse", {"slug": "a"})
    await store.sync_jobs(cid, FetchResult([make_job(cid, f"r{i}") for i in range(3)], True, []))
    ids = {j["external_id"]: j["id"] for j in await store.list_jobs()}
    backend = _per_job_backend("r1", exc)
    cfg = make_jobs_cfg(scorer_backend="claude", scorer_model="test", scorer_concurrency=3)

    with patch("core.jobs.matcher.get_backend", return_value=backend):
        out = await matcher.score_pending(store, cfg, "resume", "", "hash1")
    assert out["scored"] == 2 and out["failed"] == 1 and not out.get("errors")
    assert (await _score_row(store, ids["r0"]))["score"] == 80
    assert (await _score_row(store, ids["r2"]))["score"] == 80
    assert (await _score_row(store, ids["r1"]))["attempts"] == 1

    with patch("core.jobs.matcher.get_backend", return_value=backend):
        for _ in range(2):
            await matcher.score_pending(store, cfg, "resume", "", "hash1")
    assert (await _score_row(store, ids["r1"]))["attempts"] == 3
    assert ids["r1"] not in [j["id"] for j in await store.unscored_jobs(100)]


@pytest.mark.asyncio
async def test_outage_stops_pass_without_burning_attempts(store):
    cid = await store.upsert_company("A", "greenhouse", {"slug": "a"})
    await store.sync_jobs(cid, FetchResult([make_job(cid, "r0"), make_job(cid, "r1")], True, []))
    ids = {j["external_id"]: j["id"] for j in await store.list_jobs()}
    backend = _per_job_backend("r1", RuntimeError("claude CLI exit 1: rate limited"))
    cfg = make_jobs_cfg(scorer_backend="claude", scorer_model="test", scorer_concurrency=2)
    with patch("core.jobs.matcher.get_backend", return_value=backend):
        out = await matcher.score_pending(store, cfg, "resume", "", "hash1")
    assert "rate limited" in out["errors"][0]
    assert await _score_row(store, ids["r1"]) is None   # no attempt burned
    assert (await _score_row(store, ids["r0"]))["score"] == 80


@pytest.mark.asyncio
async def test_invalid_output_on_soft_retry_is_per_job(store):
    from core.cli_backend import InvalidScorerOutput
    cid = await store.upsert_company("A", "greenhouse", {"slug": "a"})
    await store.sync_jobs(cid, FetchResult([make_job(cid, "r0"), make_job(cid, "r1")], True, []))
    ids = {j["external_id"]: j["id"] for j in await store.list_jobs()}
    backend = AsyncMock()
    backend.name = "claude"
    backend.preflight.return_value = None
    calls = {"r0": 0}

    async def mock_score(model, resume, job_list, prefs=""):
        job = job_list[0]
        if job["external_id"] == "r0":
            calls["r0"] += 1
            if calls["r0"] == 1:
                return None             # triggers the soft retry
            raise InvalidScorerOutput("Scorer returned invalid output")
        return [{"job_id": job["id"], "score": 70, "rationale": "r", "missing_skills": ""}]

    backend.score_batch.side_effect = mock_score
    cfg = make_jobs_cfg(scorer_backend="claude", scorer_model="test", scorer_concurrency=1)
    with patch("core.jobs.matcher.get_backend", return_value=backend):
        out = await matcher.score_pending(store, cfg, "resume", "", "hash1")
    assert out == {"scored": 1, "failed": 1}
    assert (await _score_row(store, ids["r0"]))["attempts"] == 1
    assert (await _score_row(store, ids["r1"]))["score"] == 70


@pytest.mark.asyncio
async def test_call_claude_text_only_raises_invalid_scorer_output():
    from core import cli_backend
    with patch("core.cli_backend._text_only_once", AsyncMock(return_value="not json")):
        with pytest.raises(cli_backend.InvalidScorerOutput):
            await cli_backend.call_claude_text_only(
                "m", "sys", "user", validator=lambda _: False, local_first=False)


@pytest.mark.asyncio
async def test_run_liveness_skips_enriched_jobs_and_failed_companies(store, monkeypatch, tmp_path):
    good = await store.upsert_company("G", "google", {"queries": ["swe"]})
    bad = await store.upsert_company("B", "google", {"queries": ["pm"]})
    part = await store.upsert_company("P", "google", {"queries": ["tpm"]})
    await store.sync_jobs(good, FetchResult(
        [make_job(good, "gone", description="short")], False, []))
    await store.sync_jobs(bad, FetchResult([make_job(bad, "b1", description="x" * 250)], False, []))
    await store.sync_jobs(part, FetchResult([make_job(part, "p1", description="x" * 250)], False, []))
    await store._db.execute("UPDATE jobs SET last_seen_at='2020-01-01'")
    await store._db.commit()
    calls = []

    class Adapter:
        needs_liveness_checks = True
        async def fetch(self, cfg, client):
            if cfg["queries"] == ["pm"]:
                raise RuntimeError("429 Too Many Requests")
            if cfg["queries"] == ["tpm"]:              # some queries were rate-limited
                return FetchResult([], False, [], partial_failure=True)
            return FetchResult([], False, [])          # "gone" dropped off page 1
        async def fetch_details(self, job, client):
            calls.append(job.external_id)
            return {"closed": True}

    monkeypatch.setattr("core.jobs.service.get_adapter", lambda _: Adapter())
    resume = tmp_path / "resume.md"
    resume.write_text("resume")
    service = JobMonitorService(store, lambda: make_cfg_with_jobs(resume_path=str(resume)), AsyncMock())
    with patch("core.jobs.matcher.score_pending", AsyncMock(return_value={"scored": 0, "failed": 0})):
        with patch("core.jobs.digest.send_digest", AsyncMock(return_value={"sent": 0, "jobs_sent": 0, "overflow": 0})):
            await service.run("manual")

    assert calls == ["gone"]               # one fetch, none for the 429 / partial companies
    by_ext = {j["external_id"]: j for j in await store.list_jobs(include_closed=True)}
    assert by_ext["gone"]["misses"] == 1 and by_ext["gone"]["closed_at"] is None
    assert by_ext["b1"]["misses"] == 0 and by_ext["p1"]["misses"] == 0


@pytest.mark.asyncio
async def test_enrich_valid_record_marks_job_alive(store, monkeypatch):
    cid = await store.upsert_company("G", "google", {"queries": ["swe"]})
    await store.sync_jobs(cid, FetchResult([make_job(cid, "j", description="short")], False, []))
    await store._db.execute("UPDATE jobs SET last_seen_at='2020-01-01'")
    await store._db.commit()

    class Adapter:
        async def fetch_details(self, job, client):
            return {"title": "Live", "location": "MTV", "description": "d" * 300}

    monkeypatch.setattr("core.jobs.service.get_adapter", lambda _: Adapter())
    service = JobMonitorService(store, lambda: make_cfg_with_jobs(), AsyncMock())
    fetched = await service._enrich_descriptions(
        AsyncMock(), [{"id": cid, "adapter": "google"}], {"warnings": []})
    job = (await store.list_jobs())[0]
    assert fetched == {job["id"]}
    assert job["last_seen_at"] > "2026-01-01"


class _QueryClient:
    def __init__(self, html_text, failing):
        self._html = html_text
        self._failing = failing
        self.requested = []

    async def get(self, url, **kw):
        self.requested.append(url)
        if any(f"q={q}" in url for q in self._failing):
            raise RuntimeError("429 Too Many Requests")
        return FakeResponse(self._html)


@pytest.mark.asyncio
async def test_google_adapter_keeps_results_when_one_query_fails():
    html_text = (FIXTURES / "google.html").read_text()
    ad = get_adapter("google")
    res = await ad.fetch({"queries": ["a", "b"]}, _QueryClient(html_text, ["a"]))
    assert len(res.jobs) >= 3 and res.complete is False and res.partial_failure is True
    assert any("'a'" in w and "429" in w for w in res.warnings)
    ok = await ad.fetch({"queries": ["a", "b"]}, _QueryClient(html_text, []))
    assert ok.partial_failure is False
    with pytest.raises(RuntimeError, match="429"):
        await ad.fetch({"queries": ["a", "b"]}, _QueryClient(html_text, ["a", "b"]))


def test_google_config_rejects_string_queries():
    ad = get_adapter("google")
    with pytest.raises(ValueError):
        ad.config_schema({"queries": "swe"})   # would iterate as s, w, e
    with pytest.raises(ValueError):
        ad.config_schema({"queries": ["ok", 3]})
    assert ad.config_schema({"queries": [" swe "]}) == {"queries": ["swe"]}

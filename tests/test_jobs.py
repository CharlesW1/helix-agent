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
    )
    for k, v in overrides.items():
        setattr(cfg, k, v)
    return cfg


@pytest.mark.asyncio
async def test_score_pending_parses_and_saves(store):
    cid = await store.upsert_company("A", "greenhouse", {"slug": "a"})
    await store.sync_jobs(cid, FetchResult([make_job(cid, "r1"), make_job(cid, "r2")], True, []))
    ids = [j["id"] for j in await store.list_jobs()]
    reply = json.dumps([
        {"job_id": ids[0], "score": 88, "rationale": "strong", "missing_skills": ""},
        {"job_id": ids[1], "score": 30, "rationale": "weak", "missing_skills": "go"},
    ])
    backend = AsyncMock()
    backend.name = "claude"
    backend.score_batch.return_value = json.loads(reply)
    backend.preflight.return_value = None
    cfg = make_jobs_cfg(scorer_backend="claude", max_scored_per_run=30)
    with patch.object(matcher, "get_backend", return_value=backend):
        out = await matcher.score_pending(store, cfg, "resume text")
    assert out["scored"] == 2
    job = await store.get_job(ids[0])
    assert job["score"] == 88 and job["model"].startswith("claude:")


@pytest.mark.asyncio
async def test_score_pending_respects_cap(store):
    cid = await store.upsert_company("A", "greenhouse", {"slug": "a"})
    await store.sync_jobs(cid, FetchResult([make_job(cid, f"r{i}") for i in range(5)], True, []))
    backend = AsyncMock()
    backend.score_batch.side_effect = lambda model, resume, jobs: [
        {"job_id": j["id"], "score": 50, "rationale": "x", "missing_skills": ""} for j in jobs]
    backend.preflight.return_value = None
    cfg = make_jobs_cfg(max_scored_per_run=3)
    with patch.object(matcher, "get_backend", return_value=backend):
        out = await matcher.score_pending(store, cfg, "resume")
    assert out["scored"] == 3           # cap enforced; rest carry over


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

    assert "15 new job match(es)" in msgs[0]
    assert "15 new job match(es)" not in msgs[1]

    assert "5 more in the dashboard" in msgs[-1]
    assert "5 more in the dashboard" not in msgs[0]

    all_text = "".join(msgs)
    for i in range(15):
        assert f"https://example.com/job/{i}" in all_text

@pytest.mark.asyncio
async def test_send_digest_confirmed_behavior():
    class MockStore:
        async def digest_candidates(self, threshold, limit=10):
            cands = [
                {"id": 1, "company_id": 10, "title": "A", "score": 90, "url": "url1"},
                {"id": 2, "company_id": 10, "title": "B", "score": 85, "url": "url2"},
                {"id": 3, "company_id": 10, "title": "C", "score": 80, "url": "url3"},
            ]
            return cands, 2
        async def list_companies(self):
            return [{"id": 10, "name": "Company X"}]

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
    assert res["sent"] == 1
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
            "url": f"url{i}"
        })

    class MockStore:
        async def digest_candidates(self, threshold, limit=10):
            return cands, 0
        async def list_companies(self):
            return [{"id": 10, "name": "Company X"}]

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
    assert res["sent"] == 2
    assert set(store.notified) == {1, 3}


# ---------------------------------------------------------------------------
# Task 7 — Service orchestration
# ---------------------------------------------------------------------------
from core.jobs.service import JobMonitorService


def make_cfg_with_jobs(**overrides):
    jobs = types.SimpleNamespace(
        resume_path="/definitely/missing/resume.md", score_threshold=70,
        scorer_backend="claude", scorer_model="test", max_scored_per_run=30,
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
async def test_omitted_batch_ids_fall_back_then_record_failure(store):
    cid = await store.upsert_company("A", "greenhouse", {"slug": "test"})
    await store.sync_jobs(cid, FetchResult([make_job(cid, "r1"), make_job(cid, "r2")], True, []))
    backend = AsyncMock()
    backend.name = "claude"
    backend.preflight.return_value = None
    # batch scores r1 but omits r2. fallback for r2 also returns empty
    backend.score_batch.side_effect = [
        [{"job_id": 1, "score": 90}], # batch result (r1 is id 1)
        []                            # single fallback for r2 (id 2) returns empty
    ]
    cfg = make_jobs_cfg(scorer_backend="claude", scorer_model="test")
    with patch("core.jobs.matcher.get_backend", return_value=backend):
        out = await matcher.score_pending(store, cfg, "resume")
    assert out["scored"] == 1
    assert out["failed"] == 1
    j2 = await store.get_job(2)
    assert j2["score"] is None
    assert j2["attempts"] == 1
    assert j2["last_error"] == "unparseable scorer output"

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


# --- area 3: Health alerting ---
@pytest.mark.asyncio
async def test_health_alerting_transitions(store):
    notifier = AsyncMock()
    notifier.notify.return_value = True
    service = JobMonitorService(store, None, notifier)

    run1 = await store.create_run("manual")
    await store.update_run(run1, "failed", {"errors": ["e1"]})
    await service._send_health_alert(run1, "failed", {"errors": ["e1"]})
    assert notifier.notify.call_count == 1
    assert "Job monitor run failed" in notifier.notify.call_args[0][0]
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
    assert "Job monitor run failed" in notifier.notify.call_args[0][0]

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
            assert f"#{jobs[0]['id']} " in msg or f"#{jobs[1]['id']} " in msg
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
    assert summary["closed"] == 1
    assert any("Enrichment failed" in w for w in summary["warnings"])

    all_jobs = await store.list_jobs(include_closed=True)
    by_ext = {j["external_id"]: j for j in all_jobs}
    assert by_ext["short0"]["closed_at"] is not None      # closed despite score
    assert by_ext["short8"]["description"] == "short"     # raise → untouched
    assert by_ext["short9"]["description"] == "short"     # None → untouched
    enriched = [j for j in all_jobs if j["description"].startswith("enriched_")]
    assert enriched and all(j["location"] == "Sunnyvale, CA, USA" for j in enriched)
    # Closed job is excluded from scoring and digest selection
    assert by_ext["short0"]["id"] not in [j["id"] for j in await store.unscored_jobs(100)]
    cands, _ = await store.digest_candidates(0, 50)
    assert by_ext["short0"]["id"] not in [c["id"] for c in cands]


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

"""Job monitor data shapes. See docs/superpowers/specs/2026-07-09-job-monitor-design.md."""
from dataclasses import dataclass, field


@dataclass
class Job:
    company_id: int
    external_id: str   # immutable requisition id from the source — never a URL slug
    title: str
    url: str
    description: str   # plain text — adapters strip HTML at ingestion
    location: str | None = None
    department: str | None = None
    posted_at: str | None = None   # ISO date if the source provides one
    raw_json: str = "{}"


@dataclass
class FetchResult:
    jobs: list[Job]
    complete: bool     # True only if the adapter saw the whole board
    warnings: list[str] = field(default_factory=list)
    # Some requests failed (e.g. one rate-limited query): unlisted jobs may
    # just be missing from the failed part, so skip liveness checks this run.
    partial_failure: bool = False

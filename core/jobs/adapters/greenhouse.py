"""Greenhouse Job Board API adapter.
Endpoint: https://boards-api.greenhouse.io/v1/boards/{slug}/jobs?content=true
Public postings, no auth. One request per run. robots.txt: n/a (API host).
"""
import json

from core.jobs.models import FetchResult, Job
from core.jobs.adapters.base import checked_get, strip_html


class GreenhouseAdapter:
    name = "greenhouse"
    allowed_hosts = ["boards-api.greenhouse.io"]

    def config_schema(self, cfg: dict) -> dict:
        slug_raw = (cfg or {}).get("slug", "")
        if not isinstance(slug_raw, str):
            raise ValueError(f"greenhouse adapter 'slug' must be a string, got {type(slug_raw).__name__}")
        slug = slug_raw.strip()
        if not slug:
            raise ValueError("greenhouse adapter requires config {'slug': <board slug>}")
        return {"slug": slug}

    async def fetch(self, cfg: dict, client) -> FetchResult:
        cfg = self.config_schema(cfg)
        url = f"https://boards-api.greenhouse.io/v1/boards/{cfg['slug']}/jobs?content=true"
        data = (await checked_get(client, url, self.allowed_hosts)).json()
        jobs = []
        warnings: list[str] = []
        for item in data.get("jobs", []):
            try:
                jobs.append(Job(
                    company_id=0,  # service fills real id before sync
                    external_id=str(item["id"]),
                    title=item.get("title", ""),
                    url=item.get("absolute_url", ""),
                    description=strip_html(item.get("content", "")),
                    location=(item.get("location") or {}).get("name"),
                    department=", ".join(
                        d.get("name", "") for d in item.get("departments", []) if d.get("name")
                    ) or None,
                    posted_at=item.get("updated_at"),
                    raw_json=json.dumps(item)[:20000],
                ))
            except (KeyError, TypeError, AttributeError) as exc:
                warnings.append(f"skipped malformed entry: {exc!r}")
        if not jobs:
            return FetchResult(jobs=[], complete=False, warnings=warnings + ['empty payload — treated as incomplete to avoid mass-closing; verify board manually if persistent'])
        return FetchResult(jobs=jobs, complete=not bool(warnings), warnings=warnings)

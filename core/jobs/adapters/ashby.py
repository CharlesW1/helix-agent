"""Ashby Job Board API adapter.
Endpoint: https://api.ashbyhq.com/posting-api/job-board/{slug}
Public postings, no auth. One request per run.
"""
import json

from core.jobs.models import FetchResult, Job
from core.jobs.adapters.base import checked_get, strip_html


class AshbyAdapter:
    name = "ashby"
    allowed_hosts = ["api.ashbyhq.com"]

    def config_schema(self, cfg: dict) -> dict:
        slug_raw = (cfg or {}).get("slug", "")
        if not isinstance(slug_raw, str):
            raise ValueError(f"ashby adapter 'slug' must be a string, got {type(slug_raw).__name__}")
        slug = slug_raw.strip()
        if not slug:
            raise ValueError("ashby adapter requires config {'slug': <board slug>}")
        return {"slug": slug}

    async def fetch(self, cfg: dict, client) -> FetchResult:
        cfg = self.config_schema(cfg)
        url = f"https://api.ashbyhq.com/posting-api/job-board/{cfg['slug']}"
        data = (await checked_get(client, url, self.allowed_hosts)).json()
        jobs = []
        warnings: list[str] = []
        for item in data.get("jobs", []):
            try:
                # Skip unlisted postings
                if not item.get("isListed", True):
                    continue

                # Build location: primary + secondaryLocations aggregated
                locations = []
                primary_loc = item.get("location")
                if primary_loc:
                    locations.append(primary_loc)
                for sec in item.get("secondaryLocations", []):
                    loc_name = sec if isinstance(sec, str) else sec.get("location", "")
                    if loc_name and loc_name not in locations:
                        locations.append(loc_name)
                location = ", ".join(locations) if locations else None

                # Prefer descriptionPlain; fall back to stripping descriptionHtml
                desc = item.get("descriptionPlain") or strip_html(
                    item.get("descriptionHtml", "")
                )

                jobs.append(Job(
                    company_id=0,
                    external_id=str(item["id"]),
                    title=item.get("title", ""),
                    url=item.get("jobUrl", ""),
                    description=desc,
                    location=location,
                    department=item.get("department"),
                    posted_at=item.get("publishedAt"),
                    raw_json=json.dumps(item)[:20000],
                ))
            except (KeyError, TypeError, AttributeError) as exc:
                warnings.append(f"skipped malformed entry: {exc!r}")
        if not jobs:
            return FetchResult(jobs=[], complete=False, warnings=warnings + ['empty payload — treated as incomplete to avoid mass-closing; verify board manually if persistent'])
        return FetchResult(jobs=jobs, complete=not bool(warnings), warnings=warnings)

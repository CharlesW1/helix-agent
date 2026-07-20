"""Lever Postings API adapter.
Endpoint: https://api.lever.co/v0/postings/{slug}?mode=json
Public postings, no auth. One request per run.
"""
import json
from datetime import datetime, timezone

from core.jobs.models import FetchResult, Job
from core.jobs.adapters.base import checked_get, strip_html


class LeverAdapter:
    name = "lever"
    allowed_hosts = ["api.lever.co"]

    def config_schema(self, cfg: dict) -> dict:
        slug_raw = (cfg or {}).get("slug", "")
        if not isinstance(slug_raw, str):
            raise ValueError(f"lever adapter 'slug' must be a string, got {type(slug_raw).__name__}")
        slug = slug_raw.strip()
        if not slug:
            raise ValueError("lever adapter requires config {'slug': <company slug>}")
        return {"slug": slug}

    async def fetch(self, cfg: dict, client) -> FetchResult:
        cfg = self.config_schema(cfg)
        url = f"https://api.lever.co/v0/postings/{cfg['slug']}?mode=json"
        data = (await checked_get(client, url, self.allowed_hosts)).json()
        jobs = []
        warnings: list[str] = []
        for item in data:
            try:
                # createdAt is millisecond epoch — convert to ISO date string
                created_ms = item.get("createdAt")
                posted_at = None
                if created_ms is not None:
                    posted_at = datetime.fromtimestamp(
                        created_ms / 1000.0, tz=timezone.utc
                    ).isoformat()

                # Prefer descriptionPlain; fall back to stripping description HTML
                desc = item.get("descriptionPlain") or strip_html(item.get("description", ""))

                categories = item.get("categories") or {}
                jobs.append(Job(
                    company_id=0,
                    external_id=str(item["id"]),
                    title=item.get("text", ""),
                    url=item.get("hostedUrl", ""),
                    description=desc,
                    location=categories.get("location"),
                    department=categories.get("team"),
                    posted_at=posted_at,
                    raw_json=json.dumps(item)[:20000],
                ))
            except (KeyError, TypeError, AttributeError) as exc:
                warnings.append(f"skipped malformed entry: {exc!r}")
        if not jobs:
            return FetchResult(jobs=[], complete=False, warnings=warnings + ['empty payload — treated as incomplete to avoid mass-closing; verify board manually if persistent'])
        return FetchResult(jobs=jobs, complete=not bool(warnings), warnings=warnings)

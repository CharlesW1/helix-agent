"""Google Careers adapter — first page of filtered queries ONLY.
Endpoints: https://www.google.com/about/careers/applications/jobs/results?q=...
Public postings; server-rendered HTML; stable numeric requisition ids in URLs.
robots.txt (checked 2026-07-09) disallows '?page=' results URLs — this adapter
never paginates and therefore always returns complete=False (jobs from this
source are never auto-closed). Requests per run = len(queries), bounded by
config validation to <= 5.
"""
import json
import re
from urllib.parse import quote

from core.jobs.models import FetchResult, Job
from core.jobs.adapters.base import checked_get

_LINK_RE = re.compile(r'"jobs/results/(\d+)-([^"?]*)')


class GoogleCareersAdapter:
    name = "google"
    allowed_hosts = ["www.google.com"]

    def config_schema(self, cfg: dict) -> dict:
        queries = (cfg or {}).get("queries") or []
        if not queries or not all(isinstance(q, str) and q.strip() for q in queries):
            raise ValueError("google adapter requires config {'queries': [<search terms>]}")
        if len(queries) > 5:
            raise ValueError("google adapter allows at most 5 queries per company")
        out = {"queries": [q.strip() for q in queries]}
        if cfg.get("location"):
            out["location"] = str(cfg["location"]).strip()
        return out

    async def fetch(self, cfg: dict, client) -> FetchResult:
        cfg = self.config_schema(cfg)
        seen, jobs, warnings = set(), [], []
        for q in cfg["queries"]:
            url = f"https://www.google.com/about/careers/applications/jobs/results?q={quote(q)}"
            if cfg.get("location"):
                url += f"&location={quote(cfg['location'])}"
            html_text = (await checked_get(client, url, self.allowed_hosts)).text
            matches = _LINK_RE.findall(html_text)
            if not matches:
                warnings.append(f"query {q!r}: no job links found — page layout may have changed")
            for req_id, slug in matches:
                if req_id in seen:
                    continue
                seen.add(req_id)
                title = slug.replace("-", " ").strip().title()
                jobs.append(Job(
                    company_id=0,
                    external_id=req_id,
                    title=title,
                    url=f"https://www.google.com/about/careers/applications/jobs/results/{req_id}-{slug}",
                    description=f"(Google Careers listing: {title} — open URL for full description)",
                    location=cfg.get("location"),
                    department=None, posted_at=None,
                    raw_json=json.dumps({"query": q, "id": req_id, "slug": slug}),
                ))
        return FetchResult(jobs=jobs, complete=False, warnings=warnings)

    async def fetch_description(self, job, client) -> str | None:
        """Fetch the job detail page and return its plain text. Network/parse
        errors propagate — the service records them as per-job warnings."""
        from core.jobs.adapters.base import strip_html
        resp = await checked_get(client, job.url, self.allowed_hosts)
        text = resp.text
        body_match = re.search(r"<body.*?>(.*?)</body>", text, re.DOTALL | re.IGNORECASE)
        plain = strip_html(body_match.group(1) if body_match else text)
        # Detail pages open the role content with this heading; slicing there
        # drops nav/boilerplate that would eat the scorer's character budget.
        anchor = plain.find("Minimum qualifications")
        if anchor > 0:
            plain = plain[anchor:]
        return plain[:8000] or None

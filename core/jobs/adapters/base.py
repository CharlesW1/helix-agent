"""Adapter contract + shared helpers. Descriptions leave adapters as PLAIN TEXT."""
import html as html_mod
import re
from typing import Protocol
from urllib.parse import urlparse

import httpx

from core.jobs.models import FetchResult

TIMEOUT = httpx.Timeout(15.0)
# Only strip real-looking tags (name starts with a letter or /) and comments,
# so escaped literals like "&lt;5 ms&gt;" survive the unescape-then-strip order.
_TAG_RE = re.compile(r"</?[a-zA-Z][^>]*>|<!--.*?-->", re.DOTALL)


def strip_html(text: str) -> str:
    """Unescape entities first, then strip tags, then collapse whitespace.

    Greenhouse ships its ``content`` field entity-escaped (e.g. ``&lt;div&gt;``),
    so we must unescape before the tag regex can match anything.
    """
    return re.sub(r"\s+", " ", _TAG_RE.sub(" ", html_mod.unescape(text or ""))).strip()


async def checked_get(client, url: str, allowed_hosts: list[str]):
    host = urlparse(url).hostname or ""
    if host not in allowed_hosts:
        raise ValueError(f"host {host!r} not in adapter allowlist {allowed_hosts}")
    resp = await client.get(url, timeout=TIMEOUT, headers={"User-Agent": "helix-job-monitor/1.0"})
    resp.raise_for_status()
    return resp


class BoardAdapter(Protocol):
    name: str
    allowed_hosts: list[str]
    def config_schema(self, cfg: dict) -> dict: ...
    async def fetch(self, cfg: dict, client) -> FetchResult: ...

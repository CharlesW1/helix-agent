"""Digest formatting and confirmed-delivery handling for job matches."""

from __future__ import annotations

MAX_MESSAGE_LENGTH = 1900


def _truncate(text: object, limit: int) -> str:
    value = str(text or "")
    if limit <= 0:
        return ""
    if len(value) <= limit:
        return value
    return value[: limit - 1] + "…"


def _job_block(candidate: dict) -> str:
    """Format one candidate within a safe upper bound for a Discord message."""
    company = _truncate(candidate.get("company_name", "Unknown"), 100)
    location = _truncate(candidate.get("location") or "No location specified", 120)
    url = _truncate(candidate.get("url"), 500)
    prefix = f"**#{candidate['id']} {{title}}** @ {company} ({location}) — score {candidate.get('score', 0)}\n"
    title_limit = max(1, min(1500, MAX_MESSAGE_LENGTH - len(prefix) - len(url) - 2))
    title = _truncate(candidate.get("title", "Unknown Role"), title_limit)
    fixed = prefix.format(title=title)
    rationale = _truncate(candidate.get("rationale"), MAX_MESSAGE_LENGTH - len(fixed) - len(url) - 1)
    return f"{fixed}{rationale}\n{url}"


def _build_chunks(candidates: list[dict], overflow: int) -> list[tuple[str, list[int]]]:
    """Build bounded messages while retaining the job ids carried by each."""
    if not candidates:
        return []

    header = f"📋 {len(candidates)} new job match(es)"
    footer = f"…and {overflow} more in the dashboard" if overflow else ""
    chunks: list[tuple[str, list[int]]] = []
    current = header
    current_ids: list[int] = []

    for index, candidate in enumerate(candidates):
        block = _job_block(candidate)
        suffix = f"\n\n{footer}" if footer and index == len(candidates) - 1 else ""
        addition = ("\n\n" if current else "") + block
        if current_ids and len(current) + len(addition) + len(suffix) > MAX_MESSAGE_LENGTH:
            chunks.append((current, current_ids))
            current, current_ids = block, []
        else:
            current += addition
        current_ids.append(candidate["id"])

    if footer:
        current += f"\n\n{footer}"
    chunks.append((current, current_ids))
    return chunks


def build_messages(candidates: list[dict], overflow: int) -> list[str]:
    """Format candidates for Discord, splitting messages below its 2,000-char cap."""
    return [message for message, _ in _build_chunks(candidates, overflow)]


async def send_digest(store, notifier, threshold: int) -> dict:
    """Send new strong matches and stamp only messages confirmed by a notifier."""
    candidates, overflow = await store.digest_candidates(threshold, limit=10)
    if not candidates:
        return {"sent": 0, "jobs_sent": 0, "failed_chunks": 0, "overflow": 0}

    companies = await store.list_companies()
    names = {company["id"]: company["name"] for company in companies}
    enriched = [
        {**candidate, "company_name": names.get(candidate["company_id"], "Unknown")}
        for candidate in candidates
    ]

    chunks = _build_chunks(enriched, overflow)
    sent = 0
    confirmed_ids: list[int] = []
    for message, job_ids in chunks:
        if await notifier.notify(message):
            sent += 1
            confirmed_ids.extend(job_ids)

    if confirmed_ids:
        await store.mark_notified(confirmed_ids)
    return {"sent": sent, "jobs_sent": len(confirmed_ids),
            "failed_chunks": len(chunks) - sent, "overflow": overflow,
            "confirmed_candidates": [c for c in enriched if c["id"] in confirmed_ids]}

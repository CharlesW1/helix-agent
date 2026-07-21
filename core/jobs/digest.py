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

def _near_miss_block(candidate: dict) -> str:
    company = _truncate(candidate.get("company_name", "Unknown"), 40)
    location = _truncate(candidate.get("location") or "No location specified", 40)
    title = _truncate(candidate.get("title", "Unknown Role"), 60)
    return f"#{candidate['id']} {title} @ {company} ({location}) — score {candidate.get('score', 0)}"

def _build_recap_message(picks: list[dict]) -> str | None:
    if not picks:
        return None
    lines = ["⭐ **Top recent picks:**"]
    for pick in picks:
        lines.append(_near_miss_block(pick))
    
    msg = "\n".join(lines)
    if len(msg) > MAX_MESSAGE_LENGTH:
        msg = msg[:MAX_MESSAGE_LENGTH - 1] + "…"
    return msg



def _build_chunks(
    strong: list[dict], strong_overflow: int,
    near_miss: list[dict], near_miss_overflow: int,
    near_miss_bounds: tuple[int, int]
) -> list[tuple[str, list[int], list[int]]]:
    """Build bounded messages while retaining the job ids carried by each."""
    chunks = []
    current = ""
    current_s_ids = []
    current_n_ids = []

    header = f"📋 {len(strong)} new job match(es)" if strong else ""
    footer = f"…and {strong_overflow} more in the dashboard" if strong_overflow else ""

    for index, candidate in enumerate(strong):
        if not current:
            current = header
        block = _job_block(candidate)
        suffix = f"\n\n{footer}" if footer and index == len(strong) - 1 else ""
        addition = ("\n\n" if current else "") + block

        if current_s_ids and len(current) + len(addition) + len(suffix) > MAX_MESSAGE_LENGTH:
            chunks.append((current, current_s_ids, current_n_ids))
            current = block
            current_s_ids = []
            current_n_ids = []
        else:
            current += addition
        current_s_ids.append(candidate["id"])

    if footer and current_s_ids:
        current += f"\n\n{footer}"

    if near_miss:
        lower, upper = near_miss_bounds
        nm_header = f"Near misses ({lower}–{upper}):"
        nm_footer = f"…and {near_miss_overflow} more" if near_miss_overflow else ""

        # The header only ever appears attached to a row: with the first row
        # in-line, and repeated at the top of any chunk a split opens with —
        # a chunk must never end with a bare "Near misses:" header.
        header_pending = True
        for index, candidate in enumerate(near_miss):
            block = _near_miss_block(candidate)
            if header_pending:
                piece = f"{nm_header}\n{block}"
                addition = f"\n\n{piece}" if current else piece
            else:
                addition = "\n" + block
            suffix = f"\n{nm_footer}" if nm_footer and index == len(near_miss) - 1 else ""

            if (current_s_ids or current_n_ids) and len(current) + len(addition) + len(suffix) > MAX_MESSAGE_LENGTH:
                chunks.append((current, current_s_ids, current_n_ids))
                current = f"{nm_header}\n{block}"
                current_s_ids = []
                current_n_ids = []
            else:
                current += addition
            header_pending = False
            current_n_ids.append(candidate["id"])

        if nm_footer and (current_s_ids or current_n_ids):
            current += f"\n{nm_footer}"

    if current_s_ids or current_n_ids:
        chunks.append((current, current_s_ids, current_n_ids))

    return chunks

def build_messages(candidates: list[dict], overflow: int) -> list[str]:
    """Format candidates for Discord, splitting messages below its 2,000-char cap."""
    return [message for message, _, _ in _build_chunks(candidates, overflow, [], 0, (0, 0))]


async def send_digest(store, notifier, threshold: int, near_miss_threshold: int = 0) -> dict:
    """Send new strong matches and stamp only messages confirmed by a notifier."""
    candidates, overflow = await store.digest_candidates(threshold, limit=10)
    near_misses, near_overflow = [], 0
    nm_bounds = (0, 0)
    if near_miss_threshold > 0 and near_miss_threshold < threshold:
        nm_bounds = (near_miss_threshold, threshold - 1)
        near_misses, near_overflow = await store.near_miss_candidates(nm_bounds[0], nm_bounds[1], limit=10)

    if not candidates and not near_misses:
        return {"sent": 0, "jobs_sent": 0, "failed_chunks": 0, "overflow": 0, "near_misses_sent": 0}

    picks = await store.top_recent_matches(
        threshold, limit=5, exclude_ids=tuple(c["id"] for c in candidates)
    )

    companies = await store.list_companies()
    names = {company["id"]: company["name"] for company in companies}
    enriched = [
        {**candidate, "company_name": names.get(candidate["company_id"], "Unknown")}
        for candidate in candidates
    ]
    enriched_nm = [
        {**candidate, "company_name": names.get(candidate["company_id"], "Unknown")}
        for candidate in near_misses
    ]
    enriched_picks = [
        {**pick, "company_name": names.get(pick["company_id"], "Unknown")}
        for pick in picks
    ]

    chunks = _build_chunks(enriched, overflow, enriched_nm, near_overflow, nm_bounds)
    recap_message = _build_recap_message(enriched_picks)
    if recap_message:
        chunks.append((recap_message, [], []))

    sent = 0
    confirmed_strong_ids: list[int] = []
    confirmed_near_ids: list[int] = []
    recap_sent = 0
    for message, strong_ids, near_ids in chunks:
        if await notifier.notify(message):
            sent += 1
            confirmed_strong_ids.extend(strong_ids)
            confirmed_near_ids.extend(near_ids)
            if recap_message and message == recap_message:
                recap_sent = len(enriched_picks)

    if confirmed_strong_ids:
        await store.mark_notified(confirmed_strong_ids)
    if confirmed_near_ids:
        await store.mark_near_miss_notified(confirmed_near_ids)

    return {"sent": sent, "jobs_sent": len(confirmed_strong_ids),
            "failed_chunks": len(chunks) - sent, "overflow": overflow,
            "confirmed_candidates": [c for c in enriched if c["id"] in confirmed_strong_ids],
            "near_misses_sent": len(confirmed_near_ids),
            "recap_sent": recap_sent}

"""Digest formatting and confirmed-delivery handling for job matches."""

from __future__ import annotations

import urllib.parse
import re
from datetime import datetime

MAX_MESSAGE_LENGTH = 1900


def _truncate(text: object, limit: int) -> str:
    value = str(text or "")
    if limit <= 0:
        return ""
    if len(value) <= limit:
        return value
    return value[: limit - 1] + "…"


def _mask_link(text: str, url: object) -> str:
    """Return a Discord masked link '[text](url)' when url is a valid http(s)
    URL, else just the (escaped) text. Never emits a link that can break."""
    url_str = str(url or "").strip()
    valid_url = False
    safe_url = ""
    host = ""
    
    if url_str:
        try:
            parsed = urllib.parse.urlsplit(url_str)
            if parsed.scheme in ("http", "https") and parsed.netloc:
                valid_url = True
                host = parsed.netloc
                safe_url = urllib.parse.quote(url_str, safe="/:?#[]@!$&'*+,;=%~._-")
                safe_url = safe_url.replace("(", "%28").replace(")", "%29").replace(" ", "%20")
        except ValueError:
            pass

    text_str = str(text or "").strip()
    if not text_str:
        text_str = host if host else "link"
        
    text_str = text_str.replace("[", "(").replace("]", ")").replace("\\", "/")
    text_str = re.sub(r"[\r\n]+", " ", text_str)

    if valid_url:
        return f"[{text_str}]({safe_url})"
    return text_str


def _job_block(candidate: dict) -> str:
    """Format one candidate within a safe upper bound for a Discord message."""
    company = _truncate(candidate.get("company_name", "Unknown"), 100)
    loc_val = candidate.get("location")
    loc_str = f" · {_truncate(loc_val, 120)}" if loc_val and str(loc_val).strip() else ""
    score = candidate.get("score", 0)
    job_id = candidate.get("id")
    
    subtext = f"-# {company}{loc_str} · match **{score}** · `#{job_id}`\n"
    
    url = _truncate(candidate.get("url"), 500)
    raw_title = candidate.get("title", "Unknown Role")
    
    chunk_overhead = 150
    title_limit = max(1, min(1500, MAX_MESSAGE_LENGTH - chunk_overhead - len("## 🎯 \n") - len(subtext) - len(url) - 10))
    title = _truncate(raw_title, title_limit)
    
    header = f"## 🎯 {_mask_link(title, url)}\n"
    fixed = f"{header}{subtext}"
    
    raw_rationale = str(candidate.get("rationale") or "")
    if not raw_rationale:
        quoted_rationale = ""
    else:
        quoted_rationale = "\n".join(f"> {line}" for line in raw_rationale.split("\n"))
        
    budget = MAX_MESSAGE_LENGTH - chunk_overhead - len(fixed)
    rationale = _truncate(quoted_rationale, budget)
    
    if rationale:
        return f"{fixed}{rationale}"
    return fixed.rstrip("\n")


def _detected_suffix(candidate: dict) -> str:
    """Discord relative timestamp ('· 2 days ago') for when the job was first
    detected. Renders client-side per the viewer's locale; omitted (never
    raises) when first_seen_at is missing or unparseable."""
    raw = candidate.get("first_seen_at")
    if not raw:
        return ""
    try:
        ts = int(datetime.fromisoformat(str(raw)).timestamp())
    except (ValueError, TypeError):
        return ""
    return f" · <t:{ts}:R>"


def _near_miss_block(candidate: dict) -> str:
    company = _truncate(candidate.get("company_name", "Unknown"), 40)
    title = _truncate(candidate.get("title", "Unknown Role"), 60)
    score = candidate.get("score", 0)
    loc_val = candidate.get("location")
    loc_str = f" · {_truncate(loc_val, 40)}" if loc_val and str(loc_val).strip() else ""
    # Real job-board URLs are short; an implausibly long one would let a single
    # row (which can start a fresh chunk unguarded) blow the 1900 budget, so
    # drop the link rather than emit a broken truncated one.
    url = candidate.get("url")
    if url and len(str(url)) > 300:
        url = None
    return f"- {_mask_link(title, url)} · {company}{loc_str} · **{score}**{_detected_suffix(candidate)}"


def _build_recap_message(picks: list[dict]) -> str | None:
    if not picks:
        return None
        
    header = "### ⭐ Top recent picks"
    footer = "-# Best still-open matches, newest first"
    
    msg = header
    
    for pick in picks:
        block = _near_miss_block(pick)
        addition = f"\n{block}"
        if len(msg) + len(addition) + len("\n" + footer) > MAX_MESSAGE_LENGTH:
            break
        msg += addition
        
    msg += f"\n{footer}"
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

    strong_count = len(strong)
    match_word = "match" if strong_count == 1 else "matches"
    header = f"# 🎯 {strong_count} new job {match_word}" if strong else ""
    footer = f"-# …and {strong_overflow} more in the dashboard" if strong_overflow else ""

    for index, candidate in enumerate(strong):
        if not current:
            current = header
        block = _job_block(candidate)
        
        is_last_strong = index == len(strong) - 1
        suffix = f"\n\n{footer}" if footer and is_last_strong else ""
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
        nm_header = f"### 📋 Near misses · {lower}–{upper}"
        nm_footer = f"-# …and {near_miss_overflow} more" if near_miss_overflow else ""

        header_pending = True
        for index, candidate in enumerate(near_miss):
            block = _near_miss_block(candidate)
            
            is_last_nm = index == len(near_miss) - 1
            suffix = f"\n{nm_footer}" if nm_footer and is_last_nm else ""
            
            if header_pending:
                piece = f"{nm_header}\n{block}"
                addition = f"\n\n{piece}" if current else piece
            else:
                addition = "\n" + block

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


async def send_digest(store, notifier, threshold: int, near_miss_threshold: int = 0, us_only: bool = False) -> dict:
    """Send new strong matches and stamp only messages confirmed by a notifier."""
    candidates, overflow = await store.digest_candidates(threshold, limit=10, us_only=us_only)
    near_misses, near_overflow = [], 0
    nm_bounds = (0, 0)
    if near_miss_threshold > 0 and near_miss_threshold < threshold:
        nm_bounds = (near_miss_threshold, threshold - 1)
        near_misses, near_overflow = await store.near_miss_candidates(nm_bounds[0], nm_bounds[1], limit=10, us_only=us_only)

    if not candidates and not near_misses:
        return {"sent": 0, "jobs_sent": 0, "failed_chunks": 0, "overflow": 0, "near_misses_sent": 0}

    picks = await store.top_recent_matches(
        threshold, limit=5, exclude_ids=tuple(c["id"] for c in candidates), us_only=us_only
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

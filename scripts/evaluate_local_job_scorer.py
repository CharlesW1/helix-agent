#!/usr/bin/env python3
"""Read-only, resumable Ollama agreement evaluation against stored job scores."""

import argparse
import asyncio
import hashlib
import json
import math
import sqlite3
import statistics
import sys
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from core.jobs.matcher import OllamaBackend, OLLAMA_SYSTEM_PROMPT, load_scorer_inputs


def parse_args():
    parser = argparse.ArgumentParser()
    parser.add_argument("--model", required=True)
    parser.add_argument("--cutoff", required=True)
    parser.add_argument("--db", type=Path, default=Path.home() / ".helix/jobs.db")
    parser.add_argument("--resume", default="~/.helix/workspace/jobs/resume.md")
    parser.add_argument("--preferences", default="~/.helix/workspace/jobs/preferences.md")
    parser.add_argument("--prompt-file", type=Path)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--batch-size", type=int, default=4)
    parser.add_argument("--min-context-tokens", type=int, default=100_000)
    parser.add_argument("--context-reserve-tokens", type=int, default=4_096)
    parser.add_argument("--limit", type=int)
    return parser.parse_args()


def load_jobs(db_path: Path, cutoff: str, limit: int | None) -> list[dict]:
    db = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    db.row_factory = sqlite3.Row
    sql = """
        SELECT j.id, j.title, j.location, j.description, c.name AS company_name,
               s.score AS reference_score, s.rationale AS reference_rationale,
               s.missing_skills AS reference_missing_skills, s.model AS reference_model
        FROM jobs j
        JOIN companies c ON c.id = j.company_id
        JOIN scores s ON s.job_id = j.id
        WHERE j.first_seen_at >= ? AND s.score IS NOT NULL
        ORDER BY j.id
    """
    rows = [dict(row) for row in db.execute(sql, (cutoff,)).fetchall()]
    db.close()
    return rows[:limit] if limit else rows


def assign_splits(jobs: list[dict]) -> None:
    bands = {"strong": [], "near_miss": [], "low": []}
    for job in jobs:
        score = job["reference_score"]
        band = "strong" if score >= 70 else "near_miss" if score >= 55 else "low"
        bands[band].append(job)
    for members in bands.values():
        members.sort(key=lambda j: hashlib.sha256(str(j["id"]).encode()).hexdigest())
        holdout_count = max(1, math.ceil(len(members) * 0.2)) if members else 0
        for index, job in enumerate(members):
            job["split"] = "holdout" if index < holdout_count else "development"


def confusion(rows: list[dict], threshold: int) -> dict:
    counts = {"tp": 0, "fp": 0, "fn": 0, "tn": 0}
    for row in rows:
        reference = row["reference_score"] >= threshold
        predicted = row["local_score"] >= threshold
        key = "tp" if reference and predicted else "fn" if reference else "fp" if predicted else "tn"
        counts[key] += 1
    return counts


def metrics(rows: list[dict]) -> dict:
    parsed = [row for row in rows if isinstance(row.get("local_score"), int)]
    result = {"total": len(rows), "parsed": len(parsed), "parse_rate": len(parsed) / len(rows) if rows else 0}
    if not parsed:
        return result
    errors = [row["local_score"] - row["reference_score"] for row in parsed]
    xs = [row["reference_score"] for row in parsed]
    ys = [row["local_score"] for row in parsed]
    mx, my = statistics.mean(xs), statistics.mean(ys)
    denominator = math.sqrt(sum((x - mx) ** 2 for x in xs) * sum((y - my) ** 2 for y in ys))
    result.update({
        "mae": statistics.mean(abs(value) for value in errors),
        "rmse": math.sqrt(statistics.mean(value * value for value in errors)),
        "bias": statistics.mean(errors),
        "pearson": sum((x - mx) * (y - my) for x, y in zip(xs, ys)) / denominator if denominator else None,
        "threshold_55": confusion(parsed, 55),
        "threshold_70": confusion(parsed, 70),
    })
    return result


def save(path: Path, document: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(path.suffix + ".tmp")
    temporary.write_text(json.dumps(document, indent=2) + "\n")
    temporary.replace(path)


async def main():
    args = parse_args()
    if args.batch_size < 1:
        raise SystemExit("--batch-size must be positive")
    if args.min_context_tokens < 1 or args.context_reserve_tokens < 1:
        raise SystemExit("context token settings must be positive")
    prompt = args.prompt_file.read_text() if args.prompt_file else OLLAMA_SYSTEM_PROMPT
    prompt_hash = hashlib.sha256(prompt.encode()).hexdigest()[:16]
    resume, preferences, inputs_hash, warning = load_scorer_inputs(args.resume, args.preferences)
    if resume is None:
        raise SystemExit(f"resume not found: {args.resume}")
    if warning:
        raise SystemExit(warning)
    jobs = load_jobs(args.db, args.cutoff, args.limit)
    assign_splits(jobs)

    backend = OllamaBackend(
        system_prompt=prompt,
        min_context_tokens=args.min_context_tokens,
        context_reserve_tokens=args.context_reserve_tokens,
    )
    context = await backend.preflight(args.model)
    document = {
        "metadata": {
            "model": args.model, "cutoff": args.cutoff, "prompt_hash": prompt_hash,
            "inputs_hash": inputs_hash, "job_count": len(jobs), "batch_size": args.batch_size,
            "context": context,
            "started_at": datetime.now(timezone.utc).isoformat(),
            "reference_note": "Stored Claude scores are a reference, not ground truth.",
        },
        "results": [],
    }
    if args.output.exists():
        previous = json.loads(args.output.read_text())
        keys = ("model", "cutoff", "prompt_hash", "inputs_hash", "job_count", "context")
        if all(previous.get("metadata", {}).get(key) == document["metadata"][key] for key in keys):
            document = previous

    by_id = {row["job_id"]: row for row in document["results"]}
    pending = [job for job in jobs if job["id"] not in by_id]
    batches = []
    current_batch = []
    for job in pending:
        candidate = current_batch + [job]
        if current_batch and (
            len(candidate) > args.batch_size
            or backend.estimate_request_tokens(resume, candidate, preferences)
            > context["effective_tokens"] - context["reserve_tokens"]
        ):
            batches.append(current_batch)
            current_batch = [job]
        else:
            current_batch = candidate
        backend.ensure_context_fits(args.model, resume, current_batch, preferences)
    if current_batch:
        batches.append(current_batch)
    print(
        f"model={args.model} context={context['effective_tokens']} jobs={len(jobs)} "
        f"resumed={len(by_id)} pending={len(pending)} batches={len(batches)}",
        flush=True,
    )

    max_estimated_tokens = 0
    for batch in batches:
        max_estimated_tokens = max(
            max_estimated_tokens,
            backend.ensure_context_fits(args.model, resume, batch, preferences),
        )
        try:
            scores = await backend.score_batch(args.model, resume, batch, preferences) or []
        except Exception as exc:
            scores = []
            batch_error = f"{type(exc).__name__}: {exc}"
        else:
            batch_error = None
        scores_by_id = {item["job_id"]: item for item in scores}
        for job in batch:
            score = scores_by_id.get(job["id"])
            error = batch_error
            if score is None and len(batch) > 1:
                try:
                    retry = await backend.score_batch(args.model, resume, [job], preferences) or []
                    score = next((item for item in retry if item["job_id"] == job["id"]), None)
                    error = None if score else "missing from structured response"
                except Exception as exc:
                    error = f"{type(exc).__name__}: {exc}"
            result = {
                "job_id": job["id"], "company_name": job["company_name"], "title": job["title"],
                "location": job["location"], "split": job["split"],
                "reference_score": job["reference_score"],
                "reference_rationale": job["reference_rationale"],
                "reference_missing_skills": job["reference_missing_skills"],
                "local_score": score.get("score") if score else None,
                "local_rationale": score.get("rationale") if score else None,
                "local_missing_skills": score.get("missing_skills") if score else None,
                "error": error if score is None else None,
            }
            document["results"].append(result)
        document["results"].sort(key=lambda row: row["job_id"])
        document["metrics"] = {
            "overall": metrics(document["results"]),
            "development": metrics([r for r in document["results"] if r["split"] == "development"]),
            "holdout": metrics([r for r in document["results"] if r["split"] == "holdout"]),
        }
        document["metadata"]["max_conservative_input_tokens"] = max_estimated_tokens
        save(args.output, document)
        print(f"completed={len(document['results'])}/{len(jobs)}", flush=True)

    document["metadata"]["finished_at"] = datetime.now(timezone.utc).isoformat()
    document["metrics"] = {
        "overall": metrics(document["results"]),
        "development": metrics([r for r in document["results"] if r["split"] == "development"]),
        "holdout": metrics([r for r in document["results"] if r["split"] == "holdout"]),
    }
    save(args.output, document)
    print(json.dumps(document["metrics"], indent=2), flush=True)


if __name__ == "__main__":
    asyncio.run(main())

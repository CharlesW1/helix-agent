#!/usr/bin/env python3
"""Request a no-tools Claude review of completed local scorer evaluations."""

import asyncio
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from core.cli_backend import call_claude_text_only


SYSTEM = """You are the final reviewer of a local job-scorer benchmark. You have no tools.
Stored Claude scores are a reference rather than objective ground truth. Give a concise verdict on
which local model and prompt version to use in a hybrid system, safe routing thresholds, and key
limitations. Do not claim statistical certainty from only two strong-positive examples."""


async def main():
    base = Path(".agent-work/local-llm-eval")
    names = (
        "baseline-qwen", "round1-qwen", "round2-qwen",
        "baseline-gemma", "round1-gemma", "round2-gemma",
    )
    summary = []
    documents = {}
    for name in names:
        data = json.loads((base / f"{name}.json").read_text())
        documents[name] = data
        summary.append({
            "run": name,
            "overall": data["metrics"]["overall"],
            "holdout": data["metrics"]["holdout"],
        })
    strong_scores = {
        name: [
            {"reference": row["reference_score"], "local": row["local_score"]}
            for row in documents[name]["results"] if row["reference_score"] >= 70
        ]
        for name in ("round2-qwen", "round2-gemma")
    }
    user = json.dumps({
        "method": "Same 197 jobs each run; 156 development and 41 held out; deterministic; all parsed.",
        "runs": summary,
        "final_scores_for_reference_70_plus_jobs": strong_scores,
        "notable_final_behavior": "Gemma round2 had two development false positives at threshold 55.",
    })
    review = await call_claude_text_only("claude-sonnet-4-6", SYSTEM, user, timeout=600)
    output = base / "final-claude-review.txt"
    output.write_text(review.rstrip() + "\n")
    print(review)


if __name__ == "__main__":
    asyncio.run(main())

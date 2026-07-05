"""
Helix Persona Loader
Parses character-sheet files from <workspace>/personas/*.md.
Each file has metadata bullets (Display name / Emoji / Role), free-form
character sections, and a "## Daily Accents" bullet list used for the
date-seeded daily accent pick.
"""

import hashlib
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Optional

ACCENT_HEADING = "## daily accents"
# Persona names become Discord command names ("ask-<name>", 32-char limit).
VALID_NAME = re.compile(r"^[a-z0-9_-]{1,28}$")


@dataclass(frozen=True)
class Persona:
    name: str                 # file stem, e.g. "usagi" — used in /ask-<name>
    display_name: str         # e.g. "Usagi"
    emoji: str                # may be ""
    role: str                 # "main" | "guest"
    body: str                 # sheet markdown WITHOUT the Daily Accents section
    accents: tuple[str, ...]  # bullets from the Daily Accents section


def _extract_field(text: str, label: str) -> str:
    m = re.search(rf"\*\*{re.escape(label)}:\*\*\s*(.+)", text)
    return m.group(1).strip() if m else ""


def _split_accents(text: str) -> tuple[str, tuple[str, ...]]:
    """Return (body_without_accents_section, accents)."""
    body_lines: list[str] = []
    accents: list[str] = []
    in_accents = False
    for line in text.splitlines():
        stripped = line.strip()
        if stripped.lower() == ACCENT_HEADING:
            in_accents = True
            continue
        if in_accents and stripped.startswith("## "):
            in_accents = False  # section ended — keep this next heading
        if in_accents:
            if stripped.startswith("- "):
                accents.append(stripped[2:].strip())
            continue
        body_lines.append(line)
    return "\n".join(body_lines).strip() + "\n", tuple(accents)


def load_persona(personas_dir: Path, name: str) -> Optional[Persona]:
    fp = personas_dir / f"{name}.md"
    if not fp.exists():
        return None
    text = fp.read_text(encoding="utf-8", errors="replace")
    body, accents = _split_accents(text)
    return Persona(
        name=name,
        display_name=_extract_field(text, "Display name") or name.title(),
        emoji=_extract_field(text, "Emoji"),
        role=(_extract_field(text, "Role") or "guest").lower(),
        body=body,
        accents=accents,
    )


def discover_personas(personas_dir: Path) -> dict[str, Persona]:
    """All valid personas in the dir, keyed by name, sorted for stable order."""
    if not personas_dir.is_dir():
        return {}
    out: dict[str, Persona] = {}
    for fp in sorted(personas_dir.glob("*.md")):
        if not VALID_NAME.fullmatch(fp.stem):
            continue
        p = load_persona(personas_dir, fp.stem)
        if p:
            out[p.name] = p
    return out


def guest_personas(personas_dir: Path) -> dict[str, Persona]:
    return {n: p for n, p in discover_personas(personas_dir).items() if p.role == "guest"}


def pick_accent(persona: Persona, date_str: str, agent_id: str) -> Optional[str]:
    """Deterministic daily accent: same (date, agent, persona) → same accent."""
    if not persona.accents:
        return None
    digest = hashlib.sha256(f"{date_str}:{agent_id}:{persona.name}".encode("utf-8")).digest()
    return persona.accents[int.from_bytes(digest[:8], "big") % len(persona.accents)]

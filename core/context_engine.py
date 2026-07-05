"""
Helix Context Engine
Builds the system prompt for each agent turn.
- Loads bootstrap files (AGENTS.md, SOUL.md, etc.) as stable cacheable prefix
- Injects the active persona sheet + a date-seeded daily accent
- Guest personas (/ask-<name>) get a trimmed bootstrap without Hachi's identity
- Caps each file at 20k chars, total bootstrap at 150k chars
"""

import zoneinfo
from datetime import datetime
from pathlib import Path
from typing import Optional

from core.config import get_config
from core.persona import Persona, load_persona, pick_accent

# Bootstrap sequences in priority order. "<persona>" marks where the active
# persona sheet is injected.
MAIN_SEQUENCE = [
    "AGENTS.md",
    "SOUL.md",
    "IDENTITY.md",
    "<persona>",
    "USER.md",
    "HEARTBEAT.md",
    "MEMORY.md",
    "TOOLS.md",
]

# Guests are visiting characters: workspace mechanics + user context + memory,
# but not the main agent's soul, identity, or heartbeat duties.
GUEST_SEQUENCE = [
    "AGENTS.md",
    "<persona>",
    "USER.md",
    "MEMORY.md",
    "TOOLS.md",
]

FILE_CHAR_LIMIT = 20_000
BOOTSTRAP_CHAR_LIMIT = 150_000


def _today() -> str:
    cfg = get_config()
    return datetime.now(zoneinfo.ZoneInfo(cfg.timezone)).strftime("%Y-%m-%d")


def _persona_chunk(persona: Persona) -> str:
    return f"## Persona: {persona.display_name}\n\n{persona.body}\n"


def _accent_chunk(accent: str) -> str:
    return (
        "## Today's Mood\n\n"
        f"Today's accent: {accent}\n"
        "Let it color your replies naturally. Share it if someone asks how "
        "you're doing; don't announce it unprompted.\n"
    )


def _build_header(persona: Optional[Persona]) -> str:
    cfg = get_config()
    helix_dir = str(Path.home() / ".helix")
    workspace = cfg.workspace_path
    if persona is not None and persona.role == "guest":
        name = persona.display_name
        intro = (
            f"IMPORTANT: You are {name}, a guest character on this bot, summoned "
            f"via /ask-{persona.name}. You are NOT Claude and NOT the bot's main "
            f"persona. Always stay in character as {name}. Never identify yourself "
            "as Claude, an AI by Anthropic, or any other name.\n\n"
        )
    else:
        agent_name = cfg.agent_name or cfg.agent_id.title() or "Helix"
        intro = (
            f"IMPORTANT: Your name is {agent_name}. You are NOT Claude. You are {agent_name}, "
            f"a personal AI assistant built on the Helix framework. Always refer to yourself as {agent_name}. "
            "Never identify yourself as Claude, an AI by Anthropic, or any other name.\n\n"
        )
    return (
        intro
        + f"Your home directory is {helix_dir} — this is where your memory, logs, sessions, and configuration live. "
        + f"Your workspace (identity, memory files, tools) is at {workspace}. "
        + "Always read from and write to these locations. Do NOT use ~/.claude or any other directory for memory or logs.\n\n"
        + "The following files define your identity, memory, and operating instructions — read them carefully.\n\n"
        + "---\n\n"
    )


def _load_bootstrap(workspace: Path, persona: Optional[Persona]) -> str:
    cfg = get_config()
    is_guest = persona is not None and persona.role == "guest"
    sequence = GUEST_SEQUENCE if is_guest else MAIN_SEQUENCE

    sections = []
    total = 0
    for entry in sequence:
        if entry == "<persona>":
            if persona is None:
                continue
            chunk = _persona_chunk(persona)
        else:
            fp = workspace / entry
            if not fp.exists():
                continue
            content = fp.read_text(encoding="utf-8", errors="replace")
            if len(content) > FILE_CHAR_LIMIT:
                content = content[:FILE_CHAR_LIMIT] + f"\n\n[...{entry} truncated at {FILE_CHAR_LIMIT} chars...]"
            chunk = f"## {entry}\n\n{content}\n"
        if total + len(chunk) > BOOTSTRAP_CHAR_LIMIT:
            break
        sections.append(chunk)
        total += len(chunk)

    if persona is not None:
        accent = pick_accent(persona, _today(), cfg.agent_id)
        if accent:
            sections.append(_accent_chunk(accent))

    return _build_header(persona) + "\n".join(sections)


def build_system_prompt(is_new_session: bool = True, persona: Optional[str] = None) -> str:
    """Return the system prompt for an agent turn.

    On a new session the full bootstrap is loaded from the workspace files,
    with the active persona sheet and its daily accent injected.  ``persona``
    selects a guest persona by name; ``None`` loads the configured default
    (main persona).  A missing persona file degrades to the plain bootstrap.

    On resumed sessions Claude already holds the bootstrap via ``--resume``;
    re-sending it would bust the prompt cache, so return "".
    """
    if not is_new_session:
        return ""
    cfg = get_config()
    workspace = Path(cfg.workspace_path)
    requested = persona or cfg.persona.default
    active = load_persona(workspace / "personas", requested)
    return _load_bootstrap(workspace, active)

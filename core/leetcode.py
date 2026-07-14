import logging
import discord
from discord import ui
import secrets
from core.cli_backend import call_claude_text_only
from core.config import get_config

logger = logging.getLogger("helix.leetcode")

TWO_SUM_FIXTURE = {
    "title": "Two Sum",
    "url": "https://leetcode.com/problems/two-sum/",
    "category": "Arrays & Hashing",
    "pattern": "Hash Map",
    "invariant": "For each element num, the complement (target - num) must exist in the array to form a valid pair.",
    "complexity": "O(N) time, O(N) space",
    "pitfall": "Using the same element twice (must ensure index is different) or returning the numbers instead of indices.",
}

SYSTEM_PROMPT = """Create a neutral, two-to-five word real-world scenario label for a Two Sum recall drill.
Do not name an algorithm or data structure, reveal an approach, mention complexity, provide a hint,
include code, or give scheduling instructions. Output only the label."""

MAX_TRIAL_CHARS = 1200
MAX_SCENARIO_CHARS = 60
FORBIDDEN_AI_PHRASES = (
    "schedule", "scheduling", "auto-grade", "automatically grade", "grade every", "anki",
    "hash map", "hash table", "complement", "invariant", "complexity", "o(", "solution",
)

def _fallback_scenario() -> str:
    return "Fintech Pairing Drill"


def _initial_trial(scenario: str) -> str:
    return (
        f"🧩 **Two Sum — {scenario}**\n\n"
        "Your team receives a list of transaction amounts and needs the **indices** of the two "
        "transactions that add to an exact threshold. You may assume exactly one valid pair exists.\n\n"
        "`transactions = [12, 7, 3, 19, 4]`\n"
        "`threshold = 11`\n"
        "`→ [1, 4]`\n\n"
        "**Your mission:**\n"
        "1. Describe a baseline way to search for the pair and why it will not scale.\n"
        "2. Explain what information you would retain as you scan the list once.\n"
        "3. State what you must return, and how you avoid using one transaction twice.\n\n"
        "Use **Hint** only if you want a directional nudge; **Reveal Approach** shows the full recall check."
    )

def _valid_trial_text(value: str) -> str | None:
    text = value.strip()
    if len(text) < 3 or len(text) > MAX_SCENARIO_CHARS or "\n" in text:
        return None
    lower_text = text.lower()
    if any(phrase in lower_text for phrase in FORBIDDEN_AI_PHRASES):
        return None
    return text

async def generate_trial() -> str:
    cfg = get_config()
    model = cfg.models.default_id or "claude-3-5-sonnet-20241022"
    metadata_text = "\n".join(f"{k.capitalize()}: {v}" for k, v in TWO_SUM_FIXTURE.items())
    try:
        challenge = await call_claude_text_only(
            model_id=model,
            system=SYSTEM_PROMPT,
            user_message=f"Create a neutral scenario label for:\n{metadata_text}"
        )
        scenario = _valid_trial_text(challenge)
        if not scenario:
            raise ValueError("Invalid AI response")
        return _initial_trial(scenario)
    except Exception as e:
        logger.warning(f"Failed to generate LeetCode trial: {e}")
        return _initial_trial(_fallback_scenario())

class LeetCodeTrialView(ui.View):
    def __init__(self, original_user_id: int):
        super().__init__(timeout=600)  # 10 minutes timeout
        self.original_user_id = original_user_id
        self.session_nonce = secrets.token_hex(8)
        self.message = None
        self._answered = False
        # This view owns its short-lived audit state. It deliberately contains
        # no card IDs, scheduling data, or persistent storage.
        self.outcomes: list[str] = []
        
        self.add_item(ui.Button(label="Open Problem", url=TWO_SUM_FIXTURE["url"], style=discord.ButtonStyle.link))
        
        # Add nonce to component IDs to prevent cross-message collisions
        for child in self.children:
            if getattr(child, "url", None) is None and getattr(child, "custom_id", None):
                child.custom_id = f"{child.custom_id}_{self.session_nonce}"

    def attach_message(self, message):
        self.message = message
        
    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id != self.original_user_id:
            await interaction.response.send_message("This trial is not for you.", ephemeral=True)
            return False
        return True

    def _disable_interactions(self):
        for child in self.children:
            if getattr(child, "url", None) is None:
                child.disabled = True

    async def on_timeout(self) -> None:
        self._disable_interactions()
        if self.message:
            try:
                await self.message.edit(view=self)
            except Exception as e:
                logger.warning(f"Failed to edit message on timeout: {e}")

    @ui.button(label="Hint", style=discord.ButtonStyle.secondary, custom_id="hint")
    async def hint_button(self, interaction: discord.Interaction, button: ui.Button):
        await interaction.response.send_message(
            "**Hint:** As you inspect each transaction, ask which one earlier amount would make the "
            "total reach the threshold.",
            ephemeral=True,
        )

    @ui.button(label="Reveal Approach", style=discord.ButtonStyle.secondary, custom_id="reveal")
    async def reveal_button(self, interaction: discord.Interaction, button: ui.Button):
        await interaction.response.send_message(
            f"**Approach:** {TWO_SUM_FIXTURE['pattern']}\n"
            f"**Invariant:** {TWO_SUM_FIXTURE['invariant']}\n"
            f"**Complexity:** {TWO_SUM_FIXTURE['complexity']}\n"
            f"**Pitfall:** {TWO_SUM_FIXTURE['pitfall']}", 
            ephemeral=True
        )

    async def _handle_outcome(self, interaction: discord.Interaction, outcome: str):
        if self._answered:
            await interaction.response.send_message("You have already recorded an outcome for this trial.", ephemeral=True)
            return
        self._answered = True
        self.outcomes.append(outcome)
        
        self._disable_interactions()
        await interaction.response.edit_message(view=self)
        recap = ""
        if outcome == "Solved solo":
            recap = (
                f"\n\n**Self-check:** the expected recall is {TWO_SUM_FIXTURE['pattern']}, "
                f"with {TWO_SUM_FIXTURE['complexity']}."
            )
        elif outcome == "Used hint":
            recap = "\n\nUse **Reveal Approach** in your next trial if you want the full explanation."
        await interaction.followup.send(
            f"Outcome recorded: {outcome} (audit only, no Anki sync){recap}",
            ephemeral=True,
        )
        logger.info(f"LeetCode Trial outcome: {outcome}")
        self.stop()

    @ui.button(label="Solved solo", style=discord.ButtonStyle.success, custom_id="solved")
    async def solved_solo(self, interaction: discord.Interaction, button: ui.Button):
        await self._handle_outcome(interaction, "Solved solo")

    @ui.button(label="Used hint", style=discord.ButtonStyle.primary, custom_id="used_hint")
    async def used_hint(self, interaction: discord.Interaction, button: ui.Button):
        await self._handle_outcome(interaction, "Used hint")

    @ui.button(label="Review later", style=discord.ButtonStyle.danger, custom_id="review")
    async def review_later(self, interaction: discord.Interaction, button: ui.Button):
        await self._handle_outcome(interaction, "Review later")

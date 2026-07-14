import pytest
from unittest.mock import AsyncMock, patch, MagicMock

import discord
from core.leetcode import generate_trial, LeetCodeTrialView, TWO_SUM_FIXTURE, MAX_TRIAL_CHARS


def button(view: LeetCodeTrialView, label: str) -> discord.ui.Button:
    return next(child for child in view.children if isinstance(child, discord.ui.Button) and child.label == label)

@pytest.fixture
def mock_claude():
    with patch("core.leetcode.call_claude_text_only", new_callable=AsyncMock) as mock:
        yield mock

@pytest.fixture
def mock_config():
    with patch("core.leetcode.get_config") as mock:
        mock.return_value.models.default_id = "test-model"
        yield mock

@pytest.mark.asyncio
async def test_generate_trial_success(mock_claude, mock_config):
    mock_claude.return_value = "Fintech Pairing Drill"
    result = await generate_trial()
    assert "Two Sum — Fintech Pairing Drill" in result
    assert "Hash Map" not in result
    mock_claude.assert_called_once()
    kwargs = mock_claude.call_args[1]
    assert kwargs["model_id"] == "test-model"
    assert "Two Sum" in kwargs["user_message"]

@pytest.mark.asyncio
async def test_generate_trial_fallback_on_error(mock_claude, mock_config):
    mock_claude.side_effect = Exception("API Error")
    result = await generate_trial()
    assert "Fintech Pairing Drill" in result
    assert "Two Sum" in result

@pytest.mark.asyncio
async def test_generate_trial_fallback_on_empty(mock_claude, mock_config):
    mock_claude.return_value = "   "
    result = await generate_trial()
    assert "Fintech Pairing Drill" in result

@pytest.mark.asyncio
async def test_generate_trial_fallback_on_forbidden_or_oversized_output(mock_claude, mock_config):
    mock_claude.return_value = "Please reschedule every card automatically."
    result = await generate_trial()
    assert "Fintech Pairing Drill" in result

    mock_claude.return_value = "x" * (MAX_TRIAL_CHARS + 100)
    result = await generate_trial()
    assert "Two Sum" in result

@pytest.mark.asyncio
async def test_leetcode_view_auth_check():
    view = LeetCodeTrialView(original_user_id=123)
    
    mock_interaction = MagicMock(spec=discord.Interaction)
    mock_interaction.user.id = 456
    mock_interaction.response = AsyncMock()
    
    # Check unauthorized user
    result = await view.interaction_check(mock_interaction)
    assert not result
    mock_interaction.response.send_message.assert_called_with("This trial is not for you.", ephemeral=True)
    
    # Check authorized user
    mock_interaction.user.id = 123
    result = await view.interaction_check(mock_interaction)
    assert result

@pytest.mark.asyncio
async def test_leetcode_view_hint():
    view = LeetCodeTrialView(original_user_id=123)
    mock_interaction = MagicMock(spec=discord.Interaction)
    mock_interaction.response = AsyncMock()
    
    await button(view, "Hint").callback(mock_interaction)
    mock_interaction.response.send_message.assert_called_once()
    args, kwargs = mock_interaction.response.send_message.call_args
    assert "Hint:" in args[0]
    assert "earlier amount" in args[0]
    assert kwargs["ephemeral"] is True

@pytest.mark.asyncio
async def test_leetcode_view_reveal():
    view = LeetCodeTrialView(original_user_id=123)
    mock_interaction = MagicMock(spec=discord.Interaction)
    mock_interaction.response = AsyncMock()
    
    await button(view, "Reveal Approach").callback(mock_interaction)
    mock_interaction.response.send_message.assert_called_once()
    args, kwargs = mock_interaction.response.send_message.call_args
    assert "Approach:" in args[0]
    assert TWO_SUM_FIXTURE["pattern"] in args[0]
    assert TWO_SUM_FIXTURE["invariant"] in args[0]

@pytest.mark.asyncio
async def test_leetcode_view_outcome():
    view = LeetCodeTrialView(original_user_id=123)
    mock_interaction = MagicMock(spec=discord.Interaction)
    mock_interaction.response = AsyncMock()
    mock_interaction.followup = AsyncMock()
    
    await button(view, "Solved solo").callback(mock_interaction)
    
    mock_interaction.response.edit_message.assert_called_once_with(view=view)
    mock_interaction.followup.send.assert_called_once()
    args, kwargs = mock_interaction.followup.send.call_args
    assert "Outcome recorded: Solved solo" in args[0]
    assert "Self-check:" in args[0]
    assert view.outcomes == ["Solved solo"]
    
    # Check buttons are disabled
    for child in view.children:
        if isinstance(child, discord.ui.Button) and child.label in ["Solved solo", "Used hint", "Review later"]:
            assert child.disabled is True
            
    # Check stale/replayed clicks are rejected
    mock_interaction.response.send_message = AsyncMock()
    await button(view, "Solved solo").callback(mock_interaction)
    mock_interaction.response.send_message.assert_called_once_with("You have already recorded an outcome for this trial.", ephemeral=True)

def test_leetcode_view_component_ids_are_unique_per_trial():
    first = LeetCodeTrialView(original_user_id=123)
    second = LeetCodeTrialView(original_user_id=123)
    first_ids = {child.custom_id for child in first.children if isinstance(child, discord.ui.Button) and child.url is None}
    second_ids = {child.custom_id for child in second.children if isinstance(child, discord.ui.Button) and child.url is None}
    assert first_ids.isdisjoint(second_ids)

@pytest.mark.asyncio
async def test_leetcode_view_timeout_disables_interactions():
    view = LeetCodeTrialView(original_user_id=123)
    message = MagicMock()
    message.edit = AsyncMock()
    view.attach_message(message)
    await view.on_timeout()
    assert all(child.disabled for child in view.children if isinstance(child, discord.ui.Button) and child.url is None)
    message.edit.assert_awaited_once_with(view=view)

"""Regression checks for integrating upstream skills with fork permissions."""
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from core import skill_manager as skills


@pytest.mark.parametrize('level', ['root', 'directory', 'file'])
def test_symlink_skill_paths_cannot_read_or_overwrite_outside_workspace(tmp_path, level):
    workspace = tmp_path / 'workspace'
    workspace.mkdir()
    outside = tmp_path / 'outside'
    outside.mkdir()
    secret = outside / 'SKILL.md'
    secret.write_text('private original')
    root = workspace / 'skills'
    if level == 'root':
        root.symlink_to(outside, target_is_directory=True)
    else:
        root.mkdir()
        if level == 'directory':
            (root / 'sample').symlink_to(outside, target_is_directory=True)
        else:
            (root / 'sample').mkdir()
            (root / 'sample' / 'SKILL.md').symlink_to(secret)
    for operation in [
        lambda: skills.read_skill(str(workspace), 'sample'),
        lambda: skills.write_skill(str(workspace), 'sample', 'overwritten'),
        lambda: skills.create_skill(str(workspace), 'sample'),
    ]:
        with pytest.raises(ValueError, match='symlink'):
            operation()
    if level == 'root':
        with pytest.raises(ValueError, match='symlink'):
            skills.list_skills(str(workspace))
    else:
        assert skills.list_skills(str(workspace)) == []
    assert secret.read_text() == 'private original'


def test_skill_size_limits_use_bytes_and_preserve_existing_content(tmp_path):
    skills.create_skill(str(tmp_path), 'sample', content='# Original')
    too_large = 'é' * (skills.MAX_SKILL_BYTES // 2 + 1)
    with pytest.raises(ValueError, match='512 KB'):
        skills.write_skill(str(tmp_path), 'sample', too_large)
    assert skills.read_skill(str(tmp_path), 'sample')['content'] == '# Original'
    with pytest.raises(ValueError, match='512 KB'):
        skills.create_skill(str(tmp_path), 'large', content=too_large)
    assert not (tmp_path / 'skills/large/SKILL.md').exists()
    (tmp_path / 'skills/sample/SKILL.md').write_text(too_large)
    with pytest.raises(ValueError, match='512 KB'):
        skills.read_skill(str(tmp_path), 'sample')
    assert skills.list_skills(str(tmp_path)) == []


@pytest.mark.asyncio
@pytest.mark.parametrize('command', ['/skills', '/skill sample', '/skill new example'])
@pytest.mark.parametrize('can_manage', [False, True])
async def test_non_owner_skill_commands_are_denied_in_private_and_shared_chats(
    tmp_path, monkeypatch, command, can_manage
):
    from channels import slash_commands
    monkeypatch.setattr(slash_commands, 'get_config', lambda: SimpleNamespace(workspace_path=str(tmp_path)))
    reply = AsyncMock()
    assert await slash_commands.handle_slash(command, 'discord', 'user', None, None,
                                            reply, allow_bash=False, can_manage_session=can_manage)
    assert 'owner-only' in reply.call_args.args[0]
    assert not (tmp_path / 'skills').exists()


@pytest.fixture
def skill_api(tmp_path, monkeypatch):
    from fastapi.testclient import TestClient
    from web import app as web
    monkeypatch.setattr(web, 'get_config', lambda: SimpleNamespace(workspace_path=str(tmp_path)))
    monkeypatch.setattr(web, '_verify_token', lambda token: token == 'test-token')
    return TestClient(web.app, raise_server_exceptions=False)


def test_skill_api_requires_auth_and_valid_typed_input(skill_api, tmp_path):
    assert skill_api.get('/api/skills').status_code in (401, 403)
    headers = {'Authorization': 'Bearer test-token'}
    for body in [{'name': []}, {'name': 'sample', 'content': None}, {'name': 'sample', 'content': {}}]:
        assert skill_api.post('/api/skills', json=body, headers=headers).status_code == 422
    assert skill_api.post('/api/skills', json={'name': 'sample', 'content': '# Original'}, headers=headers).status_code == 200
    # Missing content must not silently erase the skill.
    assert skill_api.put('/api/skills/sample', json={}, headers=headers).status_code == 422
    assert (tmp_path / 'skills/sample/SKILL.md').read_text() == '# Original'
    assert skill_api.put('/api/skills/sample', json={'content': 'é' * (skills.MAX_SKILL_BYTES // 2 + 1)}, headers=headers).status_code == 422


@pytest.mark.parametrize('kind', ['directory', 'fifo', 'hardlink'])
def test_skill_special_files_are_rejected_without_modifying_target(tmp_path, kind):
    import os
    folder = tmp_path / 'skills/sample'
    folder.mkdir(parents=True)
    target = folder / 'SKILL.md'
    original = tmp_path / 'original'
    original.write_text('keep')
    if kind == 'directory':
        target.mkdir()
    elif kind == 'fifo':
        os.mkfifo(target)
    else:
        os.link(original, target)
    for action in [lambda: skills.read_skill(str(tmp_path), 'sample'),
                   lambda: skills.write_skill(str(tmp_path), 'sample', 'replace')]:
        with pytest.raises(ValueError, match='regular'):
            action()
    assert skills.list_skills(str(tmp_path)) == []
    assert original.read_text() == 'keep'


def test_rejected_content_does_not_create_skill_directory(tmp_path):
    with pytest.raises(ValueError):
        skills.create_skill(str(tmp_path), 'large', content='x' * (skills.MAX_SKILL_BYTES + 1))
    assert not (tmp_path / 'skills/large').exists()


def test_long_skill_name_has_usable_identifier(tmp_path):
    result = skills.create_skill(str(tmp_path), 'a' * 100)
    assert len(result['id']) == 64
    assert skills.read_skill(str(tmp_path), result['id'])['name'] == 'a' * 100


def test_swapped_symlink_is_rejected_at_open(tmp_path, monkeypatch):
    original = tmp_path / 'secret'
    original.write_text('keep')
    skills.create_skill(str(tmp_path), 'sample', content='original')
    real_open = skills.os.open
    def swap(path, flags, *args, **kwargs):
        if path == 'SKILL.md':
            target = tmp_path / 'skills/sample/SKILL.md'
            target.unlink()
            target.symlink_to(original)
        return real_open(path, flags, *args, **kwargs)
    monkeypatch.setattr(skills.os, 'open', swap)
    with pytest.raises(ValueError, match='symlink'):
        skills.write_skill(str(tmp_path), 'sample', 'overwrite')
    assert original.read_text() == 'keep'


@pytest.mark.asyncio
async def test_skill_new_without_name_returns_usage(tmp_path, monkeypatch):
    from channels import slash_commands
    monkeypatch.setattr(slash_commands, 'get_config', lambda: SimpleNamespace(workspace_path=str(tmp_path)))
    reply = AsyncMock()
    await slash_commands.handle_slash('/skill new', 'discord', 'owner', None, None, reply)
    assert 'Usage:' in reply.call_args.args[0]

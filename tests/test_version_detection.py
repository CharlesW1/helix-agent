"""Runtime version remains usable with release tags or a tagless fork."""
import subprocess
from unittest.mock import Mock

import pytest


@pytest.mark.parametrize('tag', ['v1.4.0', '1.4.0'])
def test_version_prefers_release_tag(monkeypatch, tag):
    import main
    git = Mock(return_value=tag + '\n')
    monkeypatch.setattr(subprocess, 'check_output', git)
    assert main._get_version() == '1.4.0'
    assert git.call_count == 1


@pytest.mark.parametrize('first', [subprocess.CalledProcessError(128, 'git'), 'scratch-tag\n'])
def test_tagless_or_nonrelease_tag_uses_release_history(monkeypatch, first):
    import main
    git = Mock(side_effect=[first, 'Fix editor\nrelease: v1.4.0\nrelease: v1.3.2\n'])
    monkeypatch.setattr(subprocess, 'check_output', git)
    assert main._get_version() == '1.4.0'


def test_missing_git_does_not_prevent_startup(monkeypatch):
    import main
    monkeypatch.setattr(subprocess, 'check_output', Mock(side_effect=FileNotFoundError()))
    assert main._get_version() == 'unknown'

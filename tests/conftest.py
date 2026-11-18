import pytest

import core.config as config_module


@pytest.fixture(autouse=True)
def isolated_helix_config(tmp_path, monkeypatch):
    """Keep tests off the real ~/.helix/config.json.

    Its live settings (local_first, timeouts) change routing, and load_config
    writes a default file when none exists. Tests that need other settings
    patch get_config themselves.
    """
    config_path = tmp_path / "helix-config.json"
    monkeypatch.setattr(config_module.load_config, "__defaults__", (config_path, False))
    monkeypatch.setattr(config_module.save_config, "__defaults__", (config_path,))
    monkeypatch.setattr(config_module, "_config_cache", None)
    monkeypatch.setattr(config_module, "_config_mtime", 0.0)

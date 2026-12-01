"""Gateway config writes: project config, exclusive mode, restore, persistence errors.

Every test redirects client config paths, the backup dir and ~/.kitsune into
tmp_path; nothing here touches real client configs.
"""

import json

import pytest

from kitsune_mcp import gateway


@pytest.fixture
def env(tmp_path, monkeypatch):
    home = tmp_path / "kitsune"
    monkeypatch.setattr(gateway, "_KITSUNE_HOME", home)
    monkeypatch.setattr(gateway, "_ABSORBED_PATH", home / "absorbed_servers.json")
    monkeypatch.setattr(gateway, "_BACKUP_DIR", home / "backup")

    cfg = tmp_path / "client" / "claude.json"
    cfg.parent.mkdir()
    original = {
        "projects": {"/x": {"history": ["a"]}},
        "mcpServers": {
            "brave": {"command": "npx", "args": ["brave"]},
            "notion": {"command": "npx", "args": ["notion"]},
            "kitsune": {"command": "npx", "args": ["-y", "kitsune-mcp"]},
        },
    }
    cfg.write_text(json.dumps(original))
    monkeypatch.setattr(gateway, "_client_config_paths", lambda: {"claude-code-user": cfg})
    return cfg, original, home


# ─── _write_exclusive_config ──────────────────────────────────────────────────


def test_exclusive_keeps_kitsune_and_listed_and_other_keys(env):
    cfg, original, home = env
    backup = gateway._write_exclusive_config("claude-code-user", ["notion"])

    data = json.loads(cfg.read_text())
    assert set(data["mcpServers"]) == {"notion", "kitsune"}
    assert data["projects"] == original["projects"]
    assert json.loads(backup.read_text()) == original


def test_exclusive_unknown_client_raises(env):
    with pytest.raises(FileNotFoundError):
        gateway._write_exclusive_config("cursor", [])


def test_exclusive_twice_keeps_original_backup(env):
    """Regression: a second exclusive run overwrote the backup with the
    already-stripped config, so restore could never bring the servers back."""
    cfg, original, _ = env
    gateway._write_exclusive_config("claude-code-user", [])
    backup = gateway._write_exclusive_config("claude-code-user", [])

    assert json.loads(backup.read_text())["mcpServers"] == original["mcpServers"]
    assert gateway._restore_config("claude-code-user") is True
    assert json.loads(cfg.read_text())["mcpServers"] == original["mcpServers"]


def test_exclusive_write_failure_leaves_config_and_no_temp(env, monkeypatch):
    cfg, original, _ = env

    def boom(*a, **k):
        raise OSError("disk full")

    monkeypatch.setattr(gateway.os, "replace", boom)
    with pytest.raises(OSError):
        gateway._write_exclusive_config("claude-code-user", [])
    assert json.loads(cfg.read_text()) == original
    assert list(cfg.parent.iterdir()) == [cfg]


# ─── _restore_config ──────────────────────────────────────────────────────────


def test_restore_without_backup_returns_false(env):
    assert gateway._restore_config("claude-code-user") is False


def test_restore_missing_client_config_returns_false(env, monkeypatch):
    gateway._write_exclusive_config("claude-code-user", [])
    monkeypatch.setattr(gateway, "_client_config_paths", lambda: {})
    assert gateway._restore_config("claude-code-user") is False


def test_restore_only_puts_back_mcp_servers(env):
    """Clients like Claude Code rewrite ~/.claude.json constantly; restore must
    not revert unrelated state written after exclusive mode was applied."""
    cfg, original, _ = env
    gateway._write_exclusive_config("claude-code-user", [])

    data = json.loads(cfg.read_text())
    data["projects"]["/y"] = {"history": ["new"]}
    data["mcpServers"]["added-later"] = {"command": "uvx", "args": ["x"]}
    cfg.write_text(json.dumps(data))

    assert gateway._restore_config("claude-code-user") is True
    restored = json.loads(cfg.read_text())
    assert restored["projects"]["/y"] == {"history": ["new"]}
    assert set(restored["mcpServers"]) == {"brave", "notion", "kitsune", "added-later"}


def test_restore_consumes_backup_so_next_exclusive_takes_fresh_one(env):
    cfg, _, home = env
    gateway._write_exclusive_config("claude-code-user", [])
    assert gateway._restore_config("claude-code-user") is True
    assert not (home / "backup" / "claude-code-user.json").exists()

    data = json.loads(cfg.read_text())
    data["mcpServers"]["fresh"] = {"command": "uvx", "args": ["f"]}
    cfg.write_text(json.dumps(data))
    backup = gateway._write_exclusive_config("claude-code-user", [])
    assert "fresh" in json.loads(backup.read_text())["mcpServers"]


def test_restore_falls_back_to_full_file_when_current_is_corrupt(env):
    cfg, original, _ = env
    gateway._write_exclusive_config("claude-code-user", [])
    cfg.write_text("{not json")
    assert gateway._restore_config("claude-code-user") is True
    assert json.loads(cfg.read_text()) == original


# ─── _write_project_config ────────────────────────────────────────────────────


def test_write_project_config(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    path = gateway._write_project_config()
    assert path == tmp_path / ".claude" / "mcp.json"
    assert json.loads(path.read_text()) == {
        "mcpServers": {"kitsune": {"command": "npx", "args": ["-y", "kitsune-mcp"]}}
    }


def test_write_project_config_failure_cleans_temp(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)

    def boom(*a, **k):
        raise OSError("ro")

    monkeypatch.setattr(gateway.os, "replace", boom)
    with pytest.raises(OSError):
        gateway._write_project_config()
    assert list((tmp_path / ".claude").iterdir()) == []


# ─── absorbed server persistence errors ───────────────────────────────────────


def test_load_absorbed_corrupt_file_returns_empty(env):
    _, _, home = env
    home.mkdir()
    (home / "absorbed_servers.json").write_text("[{bad")
    assert gateway._load_absorbed_servers() == []


def test_save_absorbed_failure_cleans_temp(env, monkeypatch):
    _, _, home = env

    def boom(*a, **k):
        raise OSError("ro")

    monkeypatch.setattr(gateway.os, "replace", boom)
    with pytest.raises(OSError):
        gateway._save_absorbed_servers([gateway.AbsorbedServer(id="a", command="x")])
    assert list(home.iterdir()) == []

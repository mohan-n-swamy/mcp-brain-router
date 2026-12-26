"""Tests for mcp-brain-router-install CLI flags (--help, --dry-run) and skippable prompts."""

from __future__ import annotations

import os
import stat
import subprocess
import sys
from pathlib import Path

import pytest

from mcp_brain_router import config as config_mod
from mcp_brain_router import install


def test_help_flag_prints_usage_and_writes_nothing(tmp_path, capsys):
    cfg = tmp_path / ".config" / "mcp-brain-router" / "config.toml"
    with pytest.raises(SystemExit) as exc:
        install.main(["--help"])
    assert exc.value.code == 0
    out = capsys.readouterr().out
    assert "mcp-brain-router-install" in out
    assert "--dry-run" in out
    assert not cfg.exists()


def test_help_flag_via_subprocess_leaves_home_empty(tmp_path):
    env = {**os.environ, "HOME": str(tmp_path)}
    res = subprocess.run(
        [sys.executable, "-m", "mcp_brain_router.install", "--help"],
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert res.returncode == 0
    assert "--dry-run" in res.stdout
    assert list(tmp_path.iterdir()) == []


def test_dry_run_prints_plan_and_writes_nothing(tmp_path, monkeypatch, capsys):
    cfg_dir = tmp_path / ".config" / "mcp-brain-router"
    cfg_file = cfg_dir / "config.toml"
    monkeypatch.setattr(install, "CONFIG_FILE", cfg_file)
    monkeypatch.setattr(config_mod, "CONFIG_DIR", cfg_dir)
    monkeypatch.setattr(config_mod, "CONFIG_FILE", cfg_file)
    monkeypatch.setattr(install, "detect_headroom_proxy", lambda: None)

    def _forbid_subprocess(*_a, **_kw):
        raise AssertionError("dry-run must not invoke subprocess.run")

    monkeypatch.setattr(install.subprocess, "run", _forbid_subprocess)

    rc = install.main(["--dry-run"])
    assert rc == 0
    out = capsys.readouterr().out
    assert "Dry run" in out
    assert str(cfg_file) in out
    assert "0600" in out
    assert "Client registrations:" in out
    assert not cfg_file.exists()
    assert not cfg_dir.exists()


def test_dry_run_via_subprocess_leaves_home_empty(tmp_path):
    env = {**os.environ, "HOME": str(tmp_path)}
    env.pop("HEADROOM_BASE_URL", None)
    res = subprocess.run(
        [sys.executable, "-m", "mcp_brain_router.install", "--dry-run"],
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert res.returncode == 0
    assert str(tmp_path / ".config" / "mcp-brain-router" / "config.toml") in res.stdout
    assert list(tmp_path.iterdir()) == []


def test_prompt_for_key_is_skippable_with_enter(monkeypatch):
    monkeypatch.setattr(install.getpass, "getpass", lambda *_a, **_kw: "")
    assert install.prompt_for_key("DeepSeek API Key") is None


def test_normal_run_succeeds_with_no_api_keys(tmp_path, monkeypatch):
    cfg_dir = tmp_path / ".config" / "mcp-brain-router"
    cfg_file = cfg_dir / "config.toml"
    monkeypatch.setattr(install, "CONFIG_FILE", cfg_file)
    monkeypatch.setattr(config_mod, "CONFIG_DIR", cfg_dir)
    monkeypatch.setattr(config_mod, "CONFIG_FILE", cfg_file)
    monkeypatch.setattr(install.getpass, "getpass", lambda *_a, **_kw: "")
    monkeypatch.setattr("builtins.input", lambda *_a, **_kw: "")
    monkeypatch.setattr(install, "detect_codex_on_path", lambda: False)
    monkeypatch.setattr(install, "detect_headroom_proxy", lambda: None)
    monkeypatch.setattr(install, "register_in_supported_clients", lambda: True)
    monkeypatch.setattr(install, "run_smoke_test", lambda **_kw: {})

    rc = install.main([])
    assert rc == 0
    assert cfg_file.exists()
    assert stat.S_IMODE(cfg_file.stat().st_mode) == 0o600
    loaded = config_mod.Config.load()
    assert loaded.deepseek_key is None
    assert loaded.codex_enabled is False

"""Drift guard: scripts/check-helium-defaults.py catches reverts back to Gemini 4."""
from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts" / "check-helium-defaults.py"
ROUTER_PY = ROOT / "src" / "mcp_brain_router" / "router.py"
CONFIG_PY = ROOT / "src" / "mcp_brain_router" / "config.py"


def _run(router_py: Path, config_py: Path, settings: Path, models_file: Path):
    return subprocess.run(
        [
            sys.executable,
            str(SCRIPT),
            "--router-py", str(router_py),
            "--config-py", str(config_py),
            "--agy-settings", str(settings),
            "--agy-models-file", str(models_file),
        ],
        capture_output=True,
        text=True,
    )


def test_helium_guard_passes_on_repo_and_helium_settings(tmp_path):
    models = tmp_path / "models.txt"
    models.write_text("gemini-helium-high\tGemini Helium (High)\ngemini-4-neon-xhigh\tGemini Neon (XHigh)\n")
    settings = tmp_path / "settings.json"
    settings.write_text(json.dumps({"model": "Gemini Helium (High)"}))
    r = _run(ROUTER_PY, CONFIG_PY, settings, models)
    assert r.returncode == 0, r.stderr + r.stdout
    assert "OK:" in r.stdout


def test_helium_guard_fails_on_reverted_defaults(tmp_path):
    models = tmp_path / "models.txt"
    models.write_text("gemini-helium-high\tGemini Helium (High)\ngemini-4-carbon-high\tGemini Carbon (High)\n")
    bad_router = tmp_path / "router.py"
    bad_router.write_text(ROUTER_PY.read_text().replace('"gemini-helium-xhigh"', '"gemini-4-neon-xhigh"'))
    bad_config = tmp_path / "config.py"
    bad_config.write_text(CONFIG_PY.read_text().replace('"gemini-helium"', '"gemini-4-hydrogen"'))
    bad_settings = tmp_path / "settings.json"
    bad_settings.write_text(json.dumps({"model": "Gemini 4 Carbon (High)"}))
    r = _run(bad_router, bad_config, bad_settings, models)
    assert r.returncode == 1
    assert "router.py antigravity default drifted" in r.stderr
    assert "config.py still references" in r.stderr
    assert "agy settings.json model drifted" in r.stderr


def test_helium_guard_skips_when_helium_not_in_models(tmp_path):
    models = tmp_path / "models.txt"
    models.write_text("gemini-4-neon-xhigh\tGemini Neon (XHigh)\n")
    bad_settings = tmp_path / "settings.json"
    bad_settings.write_text(json.dumps({"model": "Gemini 4 Carbon (High)"}))
    r = _run(ROUTER_PY, CONFIG_PY, bad_settings, models)
    assert r.returncode == 0
    assert "SKIP:" in r.stdout

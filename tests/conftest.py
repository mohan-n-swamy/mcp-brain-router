"""Shared pytest config for mcp-brain-router tests."""

# Register the `slow` marker so live-subprocess tests (spec 002 SC-1/SC-5) don't
# trip pytest's unknown-marker warning. They are SKIPPED by default — opt in
# with RUN_AGENTIC_LIVE=1.
def pytest_configure(config):
    config.addinivalue_line(
        "markers",
        "slow: live subprocess test (skipped unless RUN_AGENTIC_LIVE=1)",
    )


import pytest


@pytest.fixture(autouse=True)
def _state_dir_in_tmp(tmp_path_factory, monkeypatch):
    """Provider env builders install the git guard shim under the state dir: never the LIVE one."""
    monkeypatch.setenv("BRAIN_ROUTER_STATE_DIR", str(tmp_path_factory.mktemp("router-state")))


@pytest.fixture(autouse=True)
def _delegation_log_in_tmp(tmp_path, monkeypatch):
    """Never let a test append to the LIVE audit log. 274 rows with
    caller=unknown / elapsed_ms=0 in ~/.local/state/brain-router-delegations.jsonl
    were pytest (found 2026-09-02, rig-consolidation D-R-01); the ops watchdog
    and brain-router-check read that file."""
    from mcp_brain_router import server

    monkeypatch.setattr(server, "_DELEGATION_LOG", tmp_path / "delegations.jsonl")


@pytest.fixture(autouse=True)
def _ping_cache_in_tmp(tmp_path, monkeypatch):
    """Never read or write the LIVE ping cache: a stale 'down' would skip real models."""
    from mcp_brain_router import ping

    monkeypatch.setattr(ping, "CACHE", tmp_path / "ping.json")


@pytest.fixture(autouse=True)
def _quota_files_in_tmp(tmp_path, monkeypatch):
    """Never let this machine's real quota caches steer a test's role order."""
    from mcp_brain_router import quota

    monkeypatch.setattr(quota, "STATE_DIR", tmp_path / "no-quota-state")


@pytest.fixture(autouse=True)
def _quota_in_tmp(tmp_path, monkeypatch):
    """Pacing reads a quota file, the status-line caches and writes an ops heartbeat: never the LIVE ones."""
    from mcp_brain_router import quota

    monkeypatch.setattr(quota, "PACING_FILE", tmp_path / "quota.json", raising=False)
    monkeypatch.setattr(quota, "STATE_DIR", tmp_path / "no-state")
    monkeypatch.setattr(quota, "HEARTBEAT_DIR", tmp_path / "heartbeat", raising=False)
    monkeypatch.setattr(quota, "_warned", set(), raising=False)

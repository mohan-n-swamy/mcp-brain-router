"""Fail-open role cascade (rig-consolidation D-R-01, 2026-09-02).

Before: the role loop advanced only on quota / transient results, so a
process_error from the first tier ended the call. Live 2026-09-02: the then
first tier failed after ~190 s on 35 of 35 `simple` calls in 48 h and nothing
reached the next one.
"""
from __future__ import annotations

import inspect
import json
import subprocess
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from mcp_brain_router import backends, server
from mcp_brain_router.backends import BackendError
from mcp_brain_router.config import Config
from mcp_brain_router.router import RouteResult


@pytest.fixture
def role_config():
    return Config(
        deepseek_key="ds",
        codex_enabled=True,
        roles={
            "worker": ["kimi", "grok-4.5", "gpt-6.1-sol", "claude-sonnet-5"],
            "simple": ["apple-fm", "gpt-oss:20b", "claude-haiku-5-5"],
        },
    )


def _ok(model="grok-4.5", backend="grok"):
    return RouteResult(
        content="built", model=model, backend=backend, complexity=None, headroom_used=False
    )


def _err(kind="process_error", elapsed_ms=190_000, backend="kimi"):
    return BackendError(
        f"{backend} {kind}", backend=backend, failure_kind=kind, elapsed_ms=elapsed_ms
    )


def _quota():
    return RouteResult(
        content="quota", model="", backend="none", complexity=None, headroom_used=False,
        exhausted=True, failure_kind="quota_exhausted", failure_reason="quota",
    )


async def _run(role_config, side_effect, role="worker", orchestrator="opus"):
    with (
        patch.object(server, "_load_config", return_value=role_config),
        patch(
            "mcp_brain_router.server.route_assignment",
            new_callable=AsyncMock,
            side_effect=side_effect,
        ) as route_call,
    ):
        response = await server._delegate_role_impl(role, "build", orchestrator, cwd="/tmp",
                                                     tools="none")
    return response, route_call


@pytest.mark.asyncio
async def test_delegate_role_advances_on_process_error(role_config):
    response, route_call = await _run(role_config, [_err(), _ok()])
    assert response["answer"] == "built"
    assert response["backend"] == "grok"
    assert response["tried"] == ["kimi", "grok"]
    assert response["retried"] == []
    assert "failure_kind" not in response
    assert route_call.await_count == 2


@pytest.mark.asyncio
async def test_all_candidates_failed_reports_last_failure_kind(role_config):
    # rigor: small — skip-self is adversary-only (2026-09-07), so the worker
    # walk under an opus orchestrator is kimi, grok, codex, anthropic-cli.
    response, route_call = await _run(
        role_config, [_err(), _err(backend="grok"), _err(backend="codex"),
                      _err("invalid_output", backend="anthropic-cli")]
    )
    assert response["backend"] == "none"
    assert response["exhausted"] is True
    assert response["failure_kind"] == "invalid_output"
    assert response["tried"] == ["kimi", "grok", "codex", "anthropic-cli"]
    assert route_call.await_count == 4


@pytest.mark.asyncio
async def test_mixed_quota_and_process_error_is_not_labelled_quota(role_config):
    # rigor: small — four candidates now (sonnet-worker no longer skipped)
    response, _ = await _run(role_config, [_quota(), _err(backend="grok"), _quota(), _quota()])
    assert response["exhausted"] is True
    # the LAST failure was quota, but not EVERY failure was: honest kind wins
    assert response["failure_kind"] == "process_error"


@pytest.mark.asyncio
async def test_all_quota_keeps_quota_contract(role_config):
    # rigor: small — four candidates now (sonnet-worker no longer skipped)
    response, _ = await _run(role_config, [_quota(), _quota(), _quota(), _quota()])
    assert response["exhausted"] is True
    assert response["failure_kind"] == "quota_exhausted"


@pytest.mark.asyncio
async def test_fast_failure_retried_once(role_config):
    response, route_call = await _run(role_config, [_err(elapsed_ms=800), _ok("kimi", "kimi")])
    assert response["answer"] == "built"
    assert response["tried"] == ["kimi", "kimi"]
    assert response["retried"] == ["kimi"]
    assert route_call.await_count == 2
    assert [c.args[0].model for c in route_call.await_args_list] == ["kimi", "kimi"]


@pytest.mark.asyncio
async def test_fast_failure_twice_then_advances(role_config):
    response, route_call = await _run(
        role_config, [_err(elapsed_ms=800), _err(elapsed_ms=900), _ok()]
    )
    assert response["answer"] == "built"
    assert response["tried"] == ["kimi", "kimi", "grok"]
    assert response["retried"] == ["kimi"]
    assert route_call.await_count == 3


@pytest.mark.asyncio
async def test_slow_failure_never_retried(role_config):
    response, route_call = await _run(role_config, [_err(elapsed_ms=190_000), _ok()])
    assert response["retried"] == []
    assert response["tried"] == ["kimi", "grok"]


@pytest.mark.asyncio
async def test_timeout_never_retried(role_config):
    # a timeout surfaces as a transient (exhausted=True) result from route_assignment
    timeout = RouteResult(
        content="t", model="", backend="none", complexity=None, headroom_used=False,
        exhausted=True, failure_kind="timeout", failure_reason="timed out",
    )
    response, route_call = await _run(role_config, [timeout, _ok()])
    assert response["retried"] == []
    assert response["tried"] == ["kimi", "grok"]
    # and a raised timeout-kind error with tiny elapsed is still not retried
    response, route_call = await _run(role_config, [_err("timeout", elapsed_ms=10), _ok()])
    assert response["retried"] == []


@pytest.mark.asyncio
async def test_configuration_error_never_retried(role_config):
    response, _ = await _run(role_config, [_err("configuration_error", elapsed_ms=5), _ok()])
    assert response["retried"] == []
    assert response["tried"] == ["kimi", "grok"]


def test_retry_window_is_well_under_the_agentic_timeout():
    assert server.RETRY_FAST_MS <= 15_000
    assert server.RETRY_FAST_MS < backends.AGENTIC_TIMEOUT_SECONDS * 1000 / 10
    assert not server._retryable("process_error", None)
    assert not server._retryable("process_error", server.RETRY_FAST_MS)
    assert server._retryable("network_error", 1)


def test_retry_predicate_does_not_read_tokens_out():
    assert "tokens_out" not in inspect.getsource(server._retryable)
    loop = inspect.getsource(server._delegate_role_impl)
    retry_lines = [l for l in loop.splitlines() if "_retryable(" in l]
    assert retry_lines and all("tokens_out" not in l for l in retry_lines)


@pytest.mark.asyncio
async def test_log_record_carries_role_and_retried(role_config, tmp_path):
    log = tmp_path / "log.jsonl"
    with patch.object(server, "_DELEGATION_LOG", log):
        await _run(role_config, [_err(elapsed_ms=800), _ok("kimi", "kimi")])
    rows = [json.loads(l) for l in log.read_text().splitlines()]
    assert len(rows) == 1
    assert rows[0]["role"] == "worker"
    assert rows[0]["retried"] == ["kimi"]
    assert rows[0]["tried"] == ["kimi", "kimi"]


def test_every_cli_spawn_closes_stdin():
    """Live 2026-09-02 failure text: 'no stdin data received in 3s … redirect
    stdin explicitly: < /dev/null' — the child inherited the MCP stdio pipe."""
    src = inspect.getsource(backends)
    calls = src.count("result = subprocess.run(")
    # codex, grok, antigravity, the Claude worker and apple-fm: the non-Claude
    # agentic workers left with tools-off (lean-rig §6).
    assert calls == 5, calls
    # The invariant is the docstring's: a child must NOT inherit the MCP stdio
    # pipe. Two mechanisms satisfy it -- stdin=DEVNULL, or input=, which opens a
    # stdin pipe and closes it. The original assertion demanded DEVNULL
    # specifically, and the two codex adapters passed BOTH, which raises
    # ValueError("stdin and input arguments may not both be used") and killed
    # every codex call: 308 validation_errors, the commonest failure in the log.
    # Asserting the property instead of one mechanism is what lets that be fixed.
    closed = (src.count("stdin=subprocess.DEVNULL,") + src.count("input=f\"")
              + src.count("argv, input=prompt,"))
    assert closed == calls, f"{closed} spawns close stdin, expected {calls}"
    cases = (
        (backends.call_codex, ("p", "gpt-6.1-sol")),
        (backends.call_grok, ("p", "grok-4.5")),
        (backends.call_antigravity, ("p", "gemini-4-hydrogen-low")),
        (backends.call_anthropic_agentic, ("p", "claude-sonnet-5", "/tmp")),
        (backends.call_fm, ("p", "mini")),
    )
    for fn, args in cases:
        with patch("mcp_brain_router.backends.subprocess.run") as mrun, patch(
            "mcp_brain_router.backends._resolve_agentic_cwd", return_value="/tmp"
        ):
            mrun.return_value = MagicMock(returncode=0, stdout="ok", stderr="")
            try:
                fn(*args)
            except BackendError:
                pass  # some workers validate the stdout shape; the spawn kwargs are what we check
            kw = mrun.call_args.kwargs
            # Same property, same reason as above: DEVNULL or input=, never both.
            closed = kw.get("stdin") is subprocess.DEVNULL or kw.get("input") is not None
            assert closed, f"{fn.__name__} inherits the MCP stdio pipe"
            assert not (kw.get("stdin") is not None and kw.get("input") is not None), (
                f"{fn.__name__} passes BOTH stdin and input -> ValueError at runtime"
            )


def test_cli_snippet_keeps_tail():
    banner = "Claude Code -> provider (big[1m], fast=flash) via a proxy. " * 6
    text = backends._cli_snippet(banner + "real error: connect ECONNREFUSED at the end")
    assert "real error: connect ECONNREFUSED at the end" in text
    assert len(text) <= 240


@pytest.mark.asyncio
async def test_unbounded_job_gives_every_model_the_whole_job_limit(role_config):
    """Async jobs (UNBOUNDED_JOB): per-call timeout is the job limit, not 360 s / role/2."""
    seen = []

    async def capture(*a, **kw):
        seen.append(backends._timeout(backends.CODEX_TIMEOUT_SECONDS))
        return _ok()

    tok = server.UNBOUNDED_JOB.set(True)
    try:
        response, _ = await _run(role_config, capture, role="worker")
    finally:
        server.UNBOUNDED_JOB.reset(tok)
    assert response["answer"] == "built"
    assert seen and seen[0] > 20 * 60 * 60  # ~24 h, far past the 15-min role deadline


@pytest.mark.asyncio
async def test_bounded_walk_keeps_role_deadline(role_config):
    seen = []

    async def capture(*a, **kw):
        seen.append(backends._timeout(backends.CODEX_TIMEOUT_SECONDS))
        return _ok()

    response, _ = await _run(role_config, capture, role="worker")
    assert response["answer"] == "built"
    assert seen and seen[0] <= 15 * 60

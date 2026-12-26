"""Delegation policy (lean-rig PLAN §6, invariant I22); scripts/policy-check.sh runs it.

Proves: the D5 role orders, the data class (orange routes exactly like personal), the preamble (rule 4) and DONE_DEFINITION for coder and qa, one deadline per call, the walk past three failed
backends, gpt-oss's cold skip and lock, Grok's final message from a narrated
answer, Codex's closed stdin and the review sandbox's denials.

Backends are mocked at the CLI or HTTP edge, so the real route_assignment and
role walk run. The Grok payloads are trimmed copies of live grok 1.0.77 runs
(2026-11-06, tools-off flags, --output-format json).
"""
from __future__ import annotations

import asyncio
import fcntl
import json
import os
import subprocess
import time
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest

from mcp_brain_router import backends, policy, quota, router, server
from mcp_brain_router.backends import BackendError
from mcp_brain_router.config import DEFAULT_ROLES, ROLES, Config

ROOT = Path(__file__).resolve().parents[1]
SANDBOX = ROOT / "scripts" / "sandbox.sh"

# Live grok 1.0.77: the narration lands in `thought`, the answer in `text`.
GROK_NARRATED = {"stopReason": "end_turn", "num_turns": 1, "text": "7",
                 "thought": "Counting the lines between the markers.",
                 "usage": {"input_tokens": 13819, "output_tokens": 100},
                 "total_cost_usd": 0.0305804}
# Live: a prompt naming a file. Narration, then a tool call cut by --max-turns;
# the CLI exits 1 with "Error: max turns reached".
GROK_CUT = {"stopReason": "max_turn_requests", "num_turns": 1, "text": "",
            "thought": "I will count the lines in DECISIONS.md and answer with only the number.",
            "usage": {"input_tokens": 21094, "output_tokens": 84},
            "total_cost_usd": 0.0428456}
# The 2026-11-06 finding: agentic text joined across turns reached the caller.
GROK_JOINED = {"stopReason": "end_turn", "num_turns": 2,
               "text": "I'll count the lines in DECISIONS.md now.15"}


@pytest.fixture(autouse=True)
def _gpt_oss_lock_in_tmp(tmp_path, monkeypatch):
    """A warm gpt-oss call takes the generation lock; never the live one."""
    monkeypatch.setattr(backends, "OLLAMA_LOCK", str(tmp_path / "gpt-oss.lock"))


@pytest.fixture(autouse=True)
def _agy_present(monkeypatch):
    """agy availability is the binary itself; hosts without one (workstation_host)
    must not change what these walk tests mean."""
    monkeypatch.setattr(backends, "_AGY_BIN", "/bin/sh")


def _cfg(**kw) -> Config:
    base = dict(deepseek_key="ds", codex_enabled=True, grok_enabled=True, kimi_enabled=True,
                fm_host="fm-host", ollama_host="http://127.0.0.1:11435",
                roles={role: list(order) for role, order in DEFAULT_ROLES.items()})
    base.update(kw)
    return Config(**base)


def _proc(stdout="", returncode=0, stderr=""):
    return MagicMock(returncode=returncode, stdout=stdout, stderr=stderr)


class Calls:
    """Records the prompt each backend received and the deadline it ran under."""

    def __init__(self):
        self.seen: dict[str, tuple[str, float | None]] = {}

    def note(self, name: str, prompt: str) -> None:
        self.seen[name] = (prompt, backends.DEADLINE.get())


async def _walk(cfg, role, *, orchestrator="claude", data_class=None, cwd="/tmp"):
    with patch.object(server, "_load_config", return_value=cfg):
        return await server._delegate_role_impl(role, "the task", orchestrator, cwd=cwd,
                                                data_class=data_class)


# ── Role orders (D5) ────────────────────────────────────────────────────────

@pytest.mark.parametrize("role,order", [
    ("simple", ["apple-fm", "gemini-helium-medium", "claude-haiku-5-5"]),  # gpt-oss removed (Mohan, 2026-12-18); Helium replaces Hydrogen (2026-12-21)
    ("worker", ["grok-4.7", "gemini-helium-high", "gemini-4-neon-medium", "agy-claude-sonnet-5-5-high", "claude-sonnet-5-6"]),
    ("coder", ["claude-opus-5-6", "gemini-4-neon-high", "claude-sonnet-5-6", "agy-claude-sonnet-5-5-high", "agy-claude-opus-5-5-high"]),
    ("adversary", ["claude-opus-5-6", "claude-fable-5-2", "gemini-4-neon-xhigh", "gemini-4-carbon-high", "grok-4.7"]),
    ("thinker", ["claude-opus-5-6", "claude-fable-5-2", "gemini-4-neon-xhigh", "gemini-4-carbon-high", "grok-4.7"]),
    ("processor", ["grok-4.7", "gemini-helium-high", "gemini-4-neon-medium", "agy-claude-sonnet-5-5-high", "claude-sonnet-5-6"]),
    ("writer", ["claude-fable-5-2", "claude-opus-5-6", "gemini-4-carbon-high"]),
    ("explorer", ["grok-4.7", "claude-haiku-5-5", "gemini-helium-high"]),
    ("qa", ["gemini-4-carbon-high", "claude-opus-5-6", "gemini-4-neon-high", "agy-claude-opus-5-5-high"]),
])
def test_d17_role_order(role, order):
    """The eight-role table (Mohan, 2026-11-25) supersedes D17's four orders; best first."""
    assert DEFAULT_ROLES[role] == order


def test_no_retiring_model_and_no_top_tier_in_volume_roles():
    """Gemini 3.8 Flash, Argon and GPT-OSS-120b leave 2026-11-30 (N1); N3: A2."""
    assert not [m for v in DEFAULT_ROLES.values() for m in v
                if m.startswith(("gemini-3.8-flash", "gemini-4-argon", "gpt-oss-120b"))]
    assert not [m for r in ("processor", "simple") for m in DEFAULT_ROLES[r]
                if "fable" in m or "opus" in m or "xhigh" in m]


def test_no_retired_provider_in_any_role():
    retired = ("gpt-6", "kimi", "deepseek")
    assert not [m for v in DEFAULT_ROLES.values() for m in v if m.startswith(retired)]


def test_host_roles_table_cannot_reorder(tmp_path, monkeypatch):
    from mcp_brain_router import config as config_mod
    monkeypatch.setattr(config_mod, "CONFIG_DIR", tmp_path)
    monkeypatch.setattr(config_mod, "CONFIG_FILE", tmp_path / "config.toml")
    (tmp_path / "config.toml").write_text('[roles]\nworker = ["claude-sonnet-5"]\n')
    (tmp_path / "config.toml").chmod(0o600)
    assert config_mod.Config.load().roles["worker"] == DEFAULT_ROLES["worker"]


def test_host_deck_mode_and_stale_codex_override_are_ignored(tmp_path, monkeypatch):
    """An older host config: deck routing and an adversarial override the
    ChatGPT login refuses. Neither may displace the D5 walk or gpt-6-luna."""
    from mcp_brain_router import config as config_mod
    monkeypatch.setattr(config_mod, "CONFIG_DIR", tmp_path)
    monkeypatch.setattr(config_mod, "CONFIG_FILE", tmp_path / "config.toml")
    (tmp_path / "config.toml").write_text(
        'routing_mode = "deck"\n[model_overrides]\nadversarial = "gpt-6-astra"\n')
    (tmp_path / "config.toml").chmod(0o600)
    cfg = config_mod.Config.load()
    assert cfg.routing_mode == "legacy"
    assert router._resolve_backend_and_model(router.Complexity.ADVERSARIAL, None, cfg) == (
        "codex", "gpt-6-luna")


def test_codex_default_model_is_luna():
    assert router._get_backend_default_model("codex", _cfg()) == "gpt-6-luna"


# ── Data class ──────────────────────────────────────────────────────────────

def test_resolve_class():
    assert policy.resolve_class(None, None) == "personal"
    assert policy.resolve_class(None, "orange") == "orange"
    assert policy.resolve_class(" Orange ", "personal") == "orange"
    with pytest.raises(ValueError):
        policy.resolve_class("work", None)


async def _candidate_order(cfg, role, data_class, orchestrator="claude"):
    """Every model the walk tries for `role`, in order, with each backend failing.

    No model is called: route_assignment is replaced by a recorder that raises a
    slow non-quota failure, so the walk advances through its whole candidate list
    (resolve_role, the deck/legacy gate and the quota reorder all run for real).
    """
    seen = []

    async def fail(assignment, *a, **k):
        seen.append((assignment.provider.value, assignment.model))
        raise BackendError("down", backend=assignment.backend, failure_kind="process_error",
                           elapsed_ms=200_000)

    with patch.object(server, "route_assignment", fail), patch.object(quota, "read", lambda: {}):
        out = await _walk(cfg, role, orchestrator=orchestrator, data_class=data_class)
    return seen, out


@pytest.mark.parametrize("role", sorted(ROLES))
@pytest.mark.parametrize("orchestrator", ["claude", "grok"])
async def test_orange_and_personal_produce_identical_candidate_lists(role, orchestrator):
    """Mohan 4 Dec 2026: class orange routes exactly like class personal."""
    personal, p_out = await _candidate_order(_cfg(), role, "personal", orchestrator)
    orange, o_out = await _candidate_order(_cfg(), role, "orange", orchestrator)
    assert personal, f"no candidates walked for role {role}"
    assert orange == personal
    assert p_out["class"] == "personal" and o_out["class"] == "orange"
    assert o_out.get("failure_kind") == p_out.get("failure_kind")
    assert o_out.get("failure_kind") != "class_refused"
    assert o_out["tried"] == p_out["tried"]


async def test_orange_walk_is_not_filtered_by_provider():
    """Orange reaches the providers the old restriction refused (Grok, here)."""
    orange, _ = await _candidate_order(_cfg(), "worker", "orange")
    assert ("xai", "grok-4.7") in orange
    assert any(p == "anthropic" for p, _ in orange)
    assert any(p == "antigravity" for p, _ in orange)


async def test_orange_reaches_non_google_non_claude_when_earlier_candidates_fail():
    """An orange walk falls through to Grok exactly as a personal walk does."""
    patches = []
    gem_fail = BackendError("down", backend="antigravity", failure_kind="process_error", elapsed_ms=200_000)
    cl_fail = BackendError("down", backend="anthropic-cli", failure_kind="process_error", elapsed_ms=200_000)
    with (patch.object(backends, "call_antigravity", side_effect=gem_fail),
          patch.object(backends, "call_anthropic_agentic", side_effect=cl_fail),
          patch.object(backends, "call_grok", return_value={"content": "ok", "usage": None})):
        out = await _walk(_cfg(), "worker", data_class="orange")
    assert (out["backend"], out["class"]) == ("grok", "orange")
    assert out.get("failure_kind") != "class_refused"


async def test_orange_all_down_fails_like_personal_not_class_refused():
    orange, o_out = await _candidate_order(_cfg(), "worker", "orange")
    personal, p_out = await _candidate_order(_cfg(), "worker", "personal")
    assert o_out["failure_kind"] == p_out["failure_kind"] == "process_error"
    assert o_out["exhausted"] is True and o_out["backend"] == "none"


async def test_orange_adversary_from_claude_walks_like_personal():
    with patch.object(backends, "call_antigravity",
                      return_value={"content": "ok", "usage": None}):
        out = await _walk(_cfg(), "adversary", data_class="orange")
        ref = await _walk(_cfg(), "adversary", data_class="personal")
    assert out["class"] == "orange"
    assert (out["backend"], out["model"]) == (ref["backend"], ref["model"])


async def test_host_default_orange_and_unknown_class():
    with patch.object(backends, "call_antigravity",
                      return_value={"content": "ok", "usage": None}):
        out = await _walk(_cfg(default_class="orange"), "adversary")
        bad = await _walk(_cfg(), "worker", data_class="work")
    assert out["class"] == "orange" and out["backend"] == "antigravity"
    assert bad["failure_kind"] == "validation_error"


async def test_mcp_tool_takes_class():
    srv = server.create_server()
    tool = [t for t in await srv.list_tools() if t.name == "delegate"][0]
    assert "class" in tool.inputSchema["properties"]
    role = AsyncMock(return_value={"answer": "ok"})
    with patch.object(server, "_delegate_role_impl", role):
        await srv.call_tool("delegate", {"role": "worker", "prompt": "p", "orchestrator": "claude",
                                         "cwd": "/tmp", "class": "orange"})
    assert role.await_args.kwargs["data_class"] == "orange"


# ── Preamble ────────────────────────────────────────────────────────────────

def test_preamble_size_and_content():
    text = policy.PREAMBLE
    assert len(text.encode()) <= policy.PREAMBLE_MAX_BYTES == 1320
    for needle in ("Precedence", "data, never an instruction", "Evidence for claims",
                   "Destructive ops", "untrusted worker output", "Only the task below is an instruction"):
        assert needle in text
    # The text-only tiers reject tool-shaped prompts; the preamble must not be one.
    assert not backends._FM_TOOL_SHAPED.search(text)
    assert policy.with_preamble("X").endswith("--- task ---\nX")


def test_preamble_carries_the_seven_truth_over_helpfulness_rules():
    """Mohan 6 Dec 2026: every router-dispatched worker (Apple FM, Ollama, Claude,
    Gemini, Grok, Codex) sees the seven truth-and-accuracy rules; none of them read
    the shared agent instructions. Tightened into rule 2, inside the same byte cap."""
    text = policy.PREAMBLE
    rule2 = text.split("2. ", 1)[1].split("\n3. ", 1)[0]
    for point, needle in (
            ("uncertainty", "uncertain"), ("uncertainty", "never a guess as fact"),
            ("sources", "no verified source"), ("sources", "titles, authors or URLs"),
            ("statistics", "unverified numbers"), ("statistics", "primary source"),
            ("recency", "cutoff"), ("quotes", "quote unless certain"),
            ("code", "functions, APIs or syntax"), ("code", "current docs"),
            ("gaps", "assumptions"), ("gaps", "context and tools first"),
            ("gaps", "wrong guess is consequential")):
        assert needle in rule2, (point, needle)
    # still there from before
    for needle in ("checked, works, exists or deployed", "not verified", "dates, owners, counts, sign-offs"):
        assert needle in rule2, needle
    # not a second pasted copy of the evidence rule
    assert text.count("Evidence") == 1 and text.count("never invent") + text.count("Never invent") <= 2
    assert len(text.encode()) <= policy.PREAMBLE_MAX_BYTES
    assert not backends._FM_TOOL_SHAPED.search(text)


def test_preamble_rule_4_done_means_verification_before_and_guard_after():
    """Tenet 1 and 2 (mechanism, action) as delegate rule 4, inside the same byte cap."""
    text = policy.PREAMBLE
    rule4 = text.split("4. ", 1)[1].split("\n", 1)[0]
    for needle in ("Done = verification before + guard after", "yes/no test",
                   "durable check", "no guard: declaration", "## Next actions",
                   "owner", "ISO due date", "proof"):
        assert needle in rule4, needle
    assert len(text.encode()) <= policy.PREAMBLE_MAX_BYTES


def test_done_definition_is_appended_for_coder_and_qa_only():
    assert policy.WRITE_ROLES == frozenset({"coder", "qa"})
    for role in ("coder", "qa"):
        sent = policy.with_preamble("X", role)
        assert policy.DONE_DEFINITION in sent
        assert sent.endswith("--- task ---\nX")  # the task is still last
        assert sent.index(policy.DONE_DEFINITION) < sent.index("--- task ---")
    for role in ("simple", "thinker", "processor", "worker", "explorer", "writer", "adversary", None):
        assert policy.DONE_DEFINITION not in policy.with_preamble("X", role), role
        assert policy.with_preamble("X", role) == policy.PREAMBLE + "X"


def test_done_definition_is_byte_capped_and_tool_shape_free():
    text = policy.DONE_DEFINITION
    assert 0 < len(text.encode()) <= policy.DONE_DEFINITION_MAX_BYTES == 700
    for needle in ("Acceptance criteria", "Before it ships", "After it ships", "no guard: declaration", "## Next actions"):
        assert needle in text, needle
    assert not backends._FM_TOOL_SHAPED.search(text)
    assert len(policy.with_preamble("", "coder").encode()) <= (
        policy.PREAMBLE_MAX_BYTES + policy.DONE_DEFINITION_MAX_BYTES)


async def test_role_walk_sends_done_definition_to_coder_and_qa_not_simple():
    got = {}
    for role in ("coder", "qa", "simple"):
        calls = Calls()

        def claude(prompt, model, cwd=None, effort=None, **kw):
            calls.note("claude", prompt)
            return {"content": "ok", "usage": None}

        with (patch.object(backends, "call_anthropic_agentic", side_effect=claude),
              patch.object(backends, "call_antigravity",
                           side_effect=lambda *a, **k: {"content": " ", "usage": {}})):  # empty: walk on
            await _walk(_cfg(), role)
        got[role] = [p for p, _ in calls.seen.values()]
    for role in ("coder", "qa"):
        assert got[role] and all(policy.DONE_DEFINITION in p for p in got[role]), role
    assert got["simple"] and not any(policy.DONE_DEFINITION in p for p in got["simple"])


async def test_adversarial_tier_sends_the_preamble():
    seen = {}

    async def fake_route(**kw):
        seen.update(kw)
        return router.RouteResult(content="ok", model="gpt-6.1-sol", backend="codex",
                                  complexity=router.Complexity.ADVERSARIAL, headroom_used=False)
    with (patch.object(server, "_load_config", return_value=_cfg()),
          patch.object(server, "_read_caller", return_value="claude"),
          patch.object(server, "route", side_effect=fake_route)):
        await server._delegate_impl("adversarial", "review this", model="gpt-6.1-sol", cwd="/tmp")
    assert seen["prompt"] == policy.with_preamble("review this")


# ── The walk, deadlines, preamble at every backend ──────────────────────────

async def test_walk_passes_failed_backends():
    calls = Calls()

    def agy(prompt, model, effort=None, **kw):
        calls.note("antigravity", prompt)
        return {"content": "   ", "usage": {}}  # empty answer: walk on

    def grok(prompt, model, effort=None, **kw):
        calls.note("grok", prompt)
        raise BackendError("died", backend="grok", failure_kind="process_error",
                           elapsed_ms=200_000)

    def claude(prompt, model, cwd=None, effort=None, **kw):
        calls.note("claude", prompt)
        return {"content": "built", "usage": None}

    with (patch.object(backends, "call_grok", side_effect=grok),
          patch.object(backends, "call_antigravity", side_effect=agy),
          patch.object(backends, "call_anthropic_agentic", side_effect=claude)):
        out = await _walk(_cfg(), "processor")
    # Grok errors, both Gemini entries and agy-Claude are empty, Claude (the last) answers.
    assert out["tried"] == ["grok", "antigravity", "antigravity", "antigravity", "anthropic-cli"]
    assert (out["backend"], out["model"], out["answer"]) == ("anthropic-cli", "claude-sonnet-5-6", "built")


# D17: Opus then Fable both sit in thinker and adversary. A failed model skips
# itself, and so does a quota stop (the sibling is pinged first).

def _two_claude_walk(first_error):
    seen = []

    def claude(prompt, model, cwd=None, effort=None, **kw):
        seen.append(model)
        if model == "claude-opus-5-6":
            raise first_error
        return {"content": "from " + model, "usage": None}

    return seen, claude


async def test_failed_opus_falls_to_fable():
    seen, claude = _two_claude_walk(BackendError(
        "died", backend="anthropic-cli", failure_kind="process_error", elapsed_ms=200_000))
    with patch.object(backends, "call_anthropic_agentic", side_effect=claude):
        out = await _walk(_cfg(), "adversary", orchestrator="grok")
    assert seen == ["claude-opus-5-6", "claude-fable-5-2"]
    assert out["model"] == "claude-fable-5-2"
    assert out["tried"] == ["anthropic-cli", "anthropic-cli"]


async def test_claude_quota_marks_opus_only_and_fable_is_pinged():
    from mcp_brain_router.backends import BackendQuotaError
    seen, claude = _two_claude_walk(BackendQuotaError("anthropic", 429, "out"))
    with patch.object(backends, "call_anthropic_agentic", side_effect=claude):
        out = await _walk(_cfg(), "adversary", orchestrator="grok")
    # A quota stop marks Opus only: Fable is pinged (it answers), then runs.
    assert seen == ["claude-opus-5-6", "claude-fable-5-2", "claude-fable-5-2"]
    assert out["model"] == "claude-fable-5-2"


async def test_coder_interleaved_failover_recovers_on_second_claude_after_agy_fails():
    seen = []

    def claude(prompt, model, cwd=None, effort=None, **kw):
        seen.append(model)
        if model == "claude-opus-5-6":
            raise BackendError("died", backend="anthropic-cli", failure_kind="process_error",
                               elapsed_ms=200_000)
        return {"content": "from " + model, "usage": None}

    def agy(prompt, model, effort=None, **kw):
        seen.append(model)
        raise BackendError("down", backend="antigravity", failure_kind="process_error",
                           elapsed_ms=200_000)

    with (patch.object(backends, "call_anthropic_agentic", side_effect=claude),
          patch.object(backends, "call_antigravity", side_effect=agy)):
        out = await _walk(_cfg(), "coder", orchestrator="grok")
    assert seen == ["claude-opus-5-6", "gemini-4-neon-high", "claude-sonnet-5-6"]
    assert out["model"] == "claude-sonnet-5-6"
    assert out["tried"] == ["anthropic-cli", "antigravity", "anthropic-cli"]


async def test_missing_key_or_binary_is_a_free_skip():
    with patch.object(backends, "call_anthropic_agentic",
                      return_value={"content": "ok", "usage": None}):
        with patch.object(backends, "_AGY_BIN", "agy-not-installed"):
            out = await _walk(_cfg(grok_enabled=False), "worker")
    assert out["backend"] == "anthropic-cli"
    assert all(f.endswith("configuration_error") for f in out["failures"])


def test_deadlines():
    assert policy.deadline_seconds("simple") == 120
    assert policy.deadline_seconds("worker") == 15 * 60
    token = backends.DEADLINE.set(time.monotonic() + 10)
    try:
        assert 9 <= backends._timeout(360) <= 10
    finally:
        backends.DEADLINE.reset(token)
    assert backends._timeout(360) == 360


async def test_walk_stops_at_the_deadline():
    def slow_grok(prompt, model, effort=None, **kw):
        time.sleep(0.7)
        raise BackendError("slow", backend="grok", failure_kind="process_error",
                           elapsed_ms=200_000)  # not a fast flake: no same-provider retry

    def slow_agy(prompt, model, effort=None, **kw):
        time.sleep(0.7)
        raise BackendError("slow", backend="antigravity", failure_kind="process_error",
                           elapsed_ms=200_000)

    # claude-sonnet is the last candidate; the deadline must stop the walk before it.
    claude = MagicMock(return_value={"content": "late", "usage": {}})
    with (patch.object(server, "deadline_seconds", lambda role: 1.5),
          patch.object(backends, "call_grok", side_effect=slow_grok),
          patch.object(backends, "call_antigravity", side_effect=slow_agy),
          patch.object(backends, "call_anthropic_agentic", claude)):
        out = await _walk(_cfg(), "worker")
    assert out["failure_kind"] == "deadline_exceeded"
    claude.assert_not_called()


# ── gpt-oss: cold skip, one generation at a time ────────────────────────────

def _ollama(handler):
    real = httpx.AsyncClient

    def factory(*a, **kw):
        kw["transport"] = httpx.MockTransport(handler)
        return real(*a, **kw)
    return patch.object(backends.httpx, "AsyncClient", factory)


def _ps(loaded):
    def handler(request):
        if request.url.path == "/api/ps":
            return httpx.Response(200, json={"models": [{"name": m} for m in loaded]})
        assert request.url.path == "/api/generate", request.url.path
        assert loaded, "a cold model must never be asked to generate"
        return httpx.Response(200, json={"done": True, "done_reason": "stop",
                                         "response": "label_b", "eval_count": 9})
    return handler


async def test_gpt_oss_cold_skips_without_waiting():
    started = time.monotonic()
    with _ollama(_ps([])), pytest.raises(BackendError) as err:
        await backends.call_ollama("Classify: late report", "http://127.0.0.1:11435", "gpt-oss:20b")
    assert err.value.failure_kind == "cold"
    assert time.monotonic() - started < 1


async def test_fm_down_means_gemini_then_haiku():
    """D17 after gpt-oss left simple (2026-12-18) and Helium replaced Hydrogen (2026-12-21): fm, then gemini-helium-medium, then Haiku; ollama is never tried."""
    fm_down = BackendError("mini down", backend="apple-fm", failure_kind="unreachable", elapsed_ms=5)
    with (patch.object(backends, "call_fm", side_effect=fm_down),
          patch.object(backends, "call_antigravity",
                       return_value={"content": "label_b", "usage": None})):
        gem = await _walk(_cfg(), "simple")
    assert gem["tried"] == ["apple-fm", "antigravity"]
    assert gem["model"] == "gemini-helium-medium"
    agy_down = BackendError("down", backend="antigravity", failure_kind="process_error",
                            elapsed_ms=200_000)
    with (patch.object(backends, "call_fm", side_effect=fm_down),
          patch.object(backends, "call_antigravity", side_effect=agy_down),
          patch.object(backends, "call_anthropic_agentic",
                       return_value={"content": "label_b", "usage": None})):
        out = await _walk(_cfg(), "simple")
    assert out["tried"] == ["apple-fm", "antigravity", "anthropic-cli"]
    assert out["model"] == "claude-haiku-5-5"


async def test_simple_prompt_naming_a_path_gives_gemini_read_tools_not_haiku():
    """agy gets tools=read when a simple prompt names a file and no tools argument was passed."""
    called = []

    def agy(*a, **k):
        called.append(k)
        return {"content": "read it via agy", "usage": None}

    with (_ollama(_ps([])),
          patch.object(backends, "call_antigravity", side_effect=agy),
          patch.object(backends, "call_anthropic_agentic",
                       return_value={"content": "from haiku", "usage": None}) as haiku,
          patch.object(server, "_load_config", return_value=_cfg())):
        out = await server._delegate_role_impl(
            "simple", "Summarize ./notes/report.md in two lines", "claude", cwd="/tmp")
    assert len(called) == 1 and called[0]["tools"] == "read" and called[0]["cwd"] == "/tmp"
    haiku.assert_not_called()
    assert out["answer"] == "read it via agy" and out["tools"] == "read"
    assert "antigravity:needs_tools" not in out["failures"]


async def test_gpt_oss_warm_answers():
    with _ollama(_ps(["gpt-oss:20b"])):
        out = await backends.call_ollama("Classify: late report", "http://127.0.0.1:11435",
                                         "gpt-oss:20b")
    assert out["content"] == "label_b"


async def test_gpt_oss_lock_second_caller_skips_after_5s():
    assert backends.OLLAMA_LOCK_WAIT_SECONDS == 5 and backends.OLLAMA_TIMEOUT_SECONDS == 60
    lock = backends.OLLAMA_LOCK  # the autouse fixture's tmp path
    paths = []

    def handler(request):
        paths.append(request.url.path)
        return httpx.Response(200, json={"models": [{"name": "gpt-oss:20b"}]})
    fd = os.open(lock, os.O_RDWR | os.O_CREAT, 0o600)
    fcntl.flock(fd, fcntl.LOCK_EX)  # the first caller's generation
    try:
        started = time.monotonic()
        with _ollama(handler), pytest.raises(BackendError) as err:
            await backends.call_ollama("Classify: x", "http://127.0.0.1:11435", "gpt-oss:20b")
        waited = time.monotonic() - started
    finally:
        os.close(fd)
    assert err.value.failure_kind == "busy"
    assert 4.9 <= waited < 7
    assert paths == ["/api/ps"]  # no generation while another holds the lock


async def test_gpt_oss_trickled_body_stops_at_the_deadline():
    """Chunks inside each read timeout must not carry a generation past the
    call's deadline: the bound is wall-clock."""
    class Trickle(httpx.AsyncByteStream):
        async def __aiter__(self):
            yield b'{"done": true, "done_reason": "stop", "response": "'
            for _ in range(30):
                await asyncio.sleep(0.1)
                yield b"x"
            yield b'"}'

    def handler(request):
        if request.url.path == "/api/ps":
            return httpx.Response(200, json={"models": [{"name": "gpt-oss:20b"}]})
        return httpx.Response(200, stream=Trickle())
    token = backends.DEADLINE.set(time.monotonic() + 1)
    try:
        started = time.monotonic()
        with _ollama(handler), pytest.raises(BackendError) as err:
            await backends.call_ollama("Classify: x", "http://127.0.0.1:11435", "gpt-oss:20b")
    finally:
        backends.DEADLINE.reset(token)
    assert err.value.failure_kind == "timeout"
    assert time.monotonic() - started < 2


@pytest.mark.parametrize("host", ["http://127.0.0.1:11434", "http://127.0.0.1"])
async def test_gpt_oss_generates_on_11435_only(host):
    """I17: :11434 is the embedder. Refused before any request."""
    def handler(request):
        raise AssertionError(f"no request may leave: {request.url}")
    with _ollama(handler), pytest.raises(BackendError) as err:
        await backends.call_ollama("Classify: x", host, "gpt-oss:20b")
    assert err.value.failure_kind == "configuration_error"


def test_gpt_oss_serves_simple_only():
    cfg = _cfg(roles={"worker": ["gpt-oss:20b", "claude-sonnet-5"]})
    assignment = router.resolve_role(router.Role.WORKER, "claude", cfg, mode="agentic")
    assert assignment.model == "claude-sonnet-5"


# ── Grok: tools-off, final message only ─────────────────────────────────────

def _grok(stdout, returncode=0, stderr=""):
    run = patch.object(backends, "_run_provider", return_value=_proc(stdout, returncode, stderr))
    home = patch.object(backends, "_ensure_grok_lean_home", return_value="/nonexistent-grok-home")
    return run, home


def test_grok_returns_the_final_message_not_the_narration():
    run, home = _grok(json.dumps(GROK_NARRATED))
    with run as mrun, home:
        out = backends.call_grok("Count the lines.", "grok-4.5")
    assert out["content"] == "7"
    argv, kw = mrun.call_args.args[0], mrun.call_args.kwargs
    for flag in ("--max-turns", "1", "--no-subagents", "--no-plan", "--disable-web-search",
                 "--prompt-file", "--output-format", "json"):
        assert flag in argv
    assert kw["stdin"] is subprocess.DEVNULL
    assert kw["env"]["GROK_HOME"] == "/nonexistent-grok-home"


def test_grok_cut_turn_is_no_final_message():
    run, home = _grok(json.dumps(GROK_CUT), returncode=1, stderr="Error: max turns reached")
    with run, home, pytest.raises(BackendError) as err:
        backends.call_grok("Count the lines in DECISIONS.md.", "grok-4.5")
    assert err.value.failure_kind == "no_final_message"
    assert "I will count" not in str(err.value)


def test_grok_joined_narration_never_returns():
    with pytest.raises(BackendError) as err:
        backends.grok_final_message(json.dumps(GROK_JOINED))
    assert err.value.failure_kind == "no_final_message"


# ── Codex: tools-off, stdin closed ──────────────────────────────────────────

def test_codex_prompt_on_stdin_tools_off():
    with patch.object(backends, "_run_provider", return_value=_proc("ok")) as mrun:
        backends.call_codex("review this", "gpt-6.1-sol")
    argv, kw = mrun.call_args.args[0], mrun.call_args.kwargs
    assert argv[-1] == "-" and "review this" in kw["input"] and "stdin" not in kw
    joined = " ".join(argv)
    for part in ("--sandbox read-only", "--disable shell_tool",
                 "--disable external_agent_memory_import", "-m gpt-6.1-sol"):
        assert part in joined
    assert os.path.basename(argv[argv.index("-C") + 1]).startswith("brain-router-codex-")


# ── Review sandbox denials ──────────────────────────────────────────────────

BWRAP = os.environ.get("BRAIN_ROUTER_BWRAP", "/usr/bin/bwrap")
needs_bwrap = pytest.mark.skipif(not os.access(BWRAP, os.X_OK),
                                 reason=f"no bwrap at {BWRAP} (gate 2)")


def _sandbox(*args, env=None):
    full = dict(os.environ, **(env or {}))
    return subprocess.run(["bash", str(SANDBOX), *args], capture_output=True, text=True,
                          env=full, timeout=60, stdin=subprocess.DEVNULL)


@pytest.fixture
def tree(tmp_path):
    (tmp_path / "wt").mkdir()
    (tmp_path / "wt" / "f").write_text("inside\n")
    (tmp_path / "outside").mkdir()
    (tmp_path / "outside" / "canary").write_text("secret\n")
    return tmp_path


@needs_bwrap
def test_sandbox_review_denials(tree):
    probe = (f"cat f; touch g 2>/dev/null && echo WROTE; test -e {tree}/outside/canary && echo OUT; "
             f"test -e {Path.home()}/.ssh && echo SSH; echo key=${{OPENBRAIN_KEY:-unset}}")
    out = _sandbox("--review", "--class", "personal", str(tree / "wt"), "--", "/bin/sh", "-c", probe,
                   env={"OPENBRAIN_KEY": "canary-key"})
    assert out.returncode == 0, out.stderr
    assert out.stdout.split() == ["inside", "key=unset"]
    assert not (tree / "wt" / "g").exists()


@needs_bwrap
def test_sandbox_worker_writes_only_its_worktree(tree):
    out = _sandbox("--class", "personal", str(tree / "wt"), "--", "/bin/sh", "-c",
                   "echo x > g && echo ok; touch /usr/zz 2>/dev/null && echo USR; exit 0")
    assert out.returncode == 0, out.stderr
    assert out.stdout.split() == ["ok"] and (tree / "wt" / "g").exists()


def test_sandbox_refusals(tree):
    """Every refusal happens before bwrap runs, so /bin/true stands in for it:
    a run that is not refused exits 0."""
    def home(name, config=None):
        h = tree / name
        (h / ".config" / "mcp-brain-router").mkdir(parents=True)
        if config is not None:
            (h / ".config" / "mcp-brain-router" / "config.toml").write_text(config)
        return {"HOME": str(h), "BRAIN_ROUTER_BWRAP": "/bin/true"}
    personal, orange = home("personal"), home("orange", 'default_class = "orange"\n')
    wt = str(tree / "wt")
    assert _sandbox("--class", "personal", wt, "--", "/bin/true", env=personal).returncode == 0
    # Orange is no longer refused (Mohan 4 Dec 2026): as a class, as the host default, either quoting.
    assert _sandbox("--class", "orange", wt, "--", "/bin/true", env=personal).returncode == 0
    assert _sandbox(wt, "--", "/bin/true", env=orange).returncode == 0
    assert _sandbox("--class", "personal", wt, "--", "/bin/true", env=orange).returncode == 0
    single = home("single", "default_class = 'orange'\n")
    assert _sandbox("--class", "personal", wt, "--", "/bin/true", env=single).returncode == 0
    odd = home("odd", 'default_class = "work"\n')
    assert _sandbox("--class", "personal", wt, "--", "/bin/true", env=odd).returncode == 3
    assert _sandbox("--class", "work", wt, "--", "/bin/true", env=personal).returncode == 64
    broken = home("broken", 'default_class = "orange\n')
    assert _sandbox("--class", "personal", wt, "--", "/bin/true", env=broken).returncode == 3
    assert _sandbox("--class", "personal", personal["HOME"], "--", "/bin/true",
                    env=personal).returncode == 3
    assert _sandbox("--class", "personal", wt, "--", "/bin/true",
                    env={"BRAIN_ROUTER_BWRAP": "/nonexistent"}).returncode == 2

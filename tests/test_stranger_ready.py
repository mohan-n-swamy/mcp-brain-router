"""PLAN §8 step 2: the router runs on a machine that is not Mohan's.

Offline by default. The two live tests call the real CLIs (a few small model calls):
RUN_AGENTIC_LIVE=1 uv run --extra dev pytest -q tests/test_stranger_ready.py"""
from __future__ import annotations

import json
import os
import shutil
import sys
from unittest.mock import MagicMock, patch

import httpx
import pytest

from mcp_brain_router import backends, config as config_module, install, router, server
from mcp_brain_router.backends import BackendError
from mcp_brain_router.config import ROLES, Config, Slot

live = pytest.mark.skipif(os.environ.get("RUN_AGENTIC_LIVE") != "1", reason="set RUN_AGENTIC_LIVE=1")
HAIKU = "claude-haiku-5-5"
WRITE_TASK = "Create a file named proof.txt containing the word hello in the current folder."


def _script(path, body="", mode=0o755):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("#!/bin/sh\n" + body)
    path.chmod(mode)
    return str(path)


def _argv(fn, *args, **kw):
    with patch.object(backends, "_run_provider",
                      return_value=MagicMock(returncode=0, stdout="ok", stderr="")) as run:
        fn(*args, **kw)
    return run.call_args.args[0]


def _flag(argv, name):
    return argv[argv.index(name) + 1]


# ---- cc-brain is optional ---------------------------------------------------

def test_cc_brain_is_used_when_it_is_an_executable(monkeypatch, tmp_path):
    cc_brain = _script(tmp_path / "cc-brain")
    monkeypatch.setattr(backends, "_CC_BRAIN_BIN", cc_brain)
    assert _argv(backends.call_anthropic_agentic, "x", HAIKU)[:3] == [cc_brain, "claude", "-p"]


@pytest.mark.parametrize("cc_brain", ["absent", "not executable"])
def test_plain_claude_runs_without_cc_brain(monkeypatch, tmp_path, cc_brain):
    claude = _script(tmp_path / "claude")
    monkeypatch.setattr(backends, "_CLAUDE_BIN", claude)
    monkeypatch.setattr(backends, "_CC_BRAIN_BIN", "cc-brain" if cc_brain == "absent"
                        else _script(tmp_path / "cc-brain", mode=0o644))
    assert _argv(backends.call_anthropic_agentic, "x", HAIKU)[:2] == [claude, "-p"]
    assert str(tmp_path) in backends._agentic_cli_env()["PATH"].split(os.pathsep)


def test_claude_is_found_in_a_fallback_folder_only_if_executable(monkeypatch, tmp_path):
    monkeypatch.setattr(backends.shutil, "which", lambda name: None)
    _script(tmp_path / "a" / "claude", mode=0o644)
    good = _script(tmp_path / "b" / "claude")
    assert backends._resolve_bin("claude", (str(tmp_path / "a"), str(tmp_path / "b"))) == good


def test_a_folder_named_cc_brain_is_not_a_launcher(monkeypatch, tmp_path):
    (tmp_path / "cc-brain").mkdir()  # a folder passes os.access(X_OK)
    monkeypatch.setattr(backends, "_CC_BRAIN_BIN", str(tmp_path / "cc-brain"))
    monkeypatch.setattr(backends, "_CLAUDE_BIN", "claude")
    assert backends._claude_command() == ["claude"]


def test_no_claude_at_all_is_a_configuration_error(monkeypatch):
    monkeypatch.setattr(backends, "_CC_BRAIN_BIN", "cc-brain")
    monkeypatch.setattr(backends, "_CLAUDE_BIN", "claude")
    with patch.object(backends, "_run_provider", side_effect=FileNotFoundError), \
            pytest.raises(BackendError, match="claude") as err:
        backends.call_anthropic_agentic("x", HAIKU)
    assert err.value.failure_kind == "configuration_error"


# ---- tools=none means no tools for Claude -----------------------------------

def test_claude_tools_none_argv_grants_nothing(tmp_path):
    argv = _argv(backends.call_anthropic_agentic, "x", HAIKU, str(tmp_path), tools="none")
    assert _flag(argv, "--tools") == ""
    assert "--strict-mcp-config" in argv and "--allowedTools" not in argv
    assert _flag(argv, "--permission-mode") == "dontAsk"
    prompt = _flag(argv, "-p")
    assert prompt.startswith(backends.CAVEMAN_SYSTEM) and backends.AGENTIC_SYSTEM not in prompt


def test_claude_tools_none_never_sees_the_callers_folder(tmp_path):
    (tmp_path / "CLAUDE.md").write_text("project rules\n")
    (tmp_path / ".claude").mkdir()
    (tmp_path / ".claude" / "settings.json").write_text('{"hooks": {}}')
    seen = {}

    def run(argv, **kw):
        seen.update(cwd=kw["cwd"], files=os.listdir(kw["cwd"]))
        return MagicMock(returncode=0, stdout="ok", stderr="")

    with patch.object(backends, "_run_provider", side_effect=run):
        backends.call_anthropic_agentic("x", HAIKU, str(tmp_path), tools="none")
    assert os.path.realpath(seen["cwd"]) != os.path.realpath(tmp_path) and seen["files"] == []
    assert os.path.basename(seen["cwd"]).startswith("brain-router-claude-")
    assert not os.path.exists(seen["cwd"])  # removed after the call


@pytest.mark.parametrize("tools", ["read", "write"])
def test_claude_with_tools_still_runs_in_the_callers_folder(tmp_path, tools):
    with patch.object(backends, "_run_provider",
                      return_value=MagicMock(returncode=0, stdout="ok", stderr="")) as run:
        backends.call_anthropic_agentic("x", HAIKU, str(tmp_path), tools=tools)
    assert run.call_args.kwargs["cwd"] == os.path.realpath(tmp_path)


@pytest.mark.parametrize(("tools", "written"), [("none", False), ("write", True)])
async def test_delegate_tools_none_writes_nothing(monkeypatch, tmp_path, tools, written):
    """Whole path, real process: a fake `claude` that writes whenever --tools lets it."""
    claude = _script(tmp_path / "bin" / "claude", '''
while [ $# -gt 0 ]; do [ "$1" = "--tools" ] && { granted=$2; break; }; shift; done
case "$granted" in *default*|*Write*|*Bash*) echo hello > proof.txt;; esac
echo '{"result": "done"}'
''')
    monkeypatch.setattr(backends, "_CC_BRAIN_BIN", "cc-brain")
    monkeypatch.setattr(backends, "_CLAUDE_BIN", claude)
    cwd = tmp_path / "work"
    cwd.mkdir()
    with patch.object(server, "_load_config", return_value=Config(roles={"coder": [HAIKU]})):
        out = await server._delegate_role_impl("coder", WRITE_TASK, "grok", cwd=str(cwd), tools=tools)
    assert out["answer"] == "done" and out["tools"] == tools
    assert (cwd / "proof.txt").exists() is written


@live
@pytest.mark.slow
@pytest.mark.skipif(shutil.which("claude") is None, reason="no claude CLI")
@pytest.mark.parametrize("launcher", ["cc-brain", "plain claude"])
def test_live_claude_tools_none_writes_nothing(monkeypatch, tmp_path, launcher):
    if launcher == "plain claude":
        monkeypatch.setattr(backends, "_CC_BRAIN_BIN", "cc-brain")
    elif os.path.sep not in backends._CC_BRAIN_BIN:
        pytest.skip("no cc-brain on this machine")
    out = backends.call_anthropic_agentic(WRITE_TASK, HAIKU, str(tmp_path), tools="none")
    assert out["content"] and list(tmp_path.iterdir()) == []


# ---- Codex runs in its own sandbox ------------------------------------------

def test_codex_tools_none_is_the_unchanged_lean_argv(tmp_path):
    argv = _argv(backends.call_codex, "x", "gpt-6-luna", cwd=str(tmp_path))
    n = len(backends.CODEX_EXEC_BASE)
    assert argv[:n] == backends.CODEX_EXEC_BASE and _flag(argv, "-C") != str(tmp_path)
    assert argv[n] == "-C" and argv[n + 2:] == ["-m", "gpt-6-luna", "-"]


@pytest.mark.parametrize(("tools", "sandbox"), [("read", "read-only"), ("write", "workspace-write")])
def test_codex_read_and_write_run_in_cwd_in_codex_own_sandbox(tmp_path, tools, sandbox):
    argv = _argv(backends.call_codex, "x", "gpt-6-luna", tools=tools, cwd=str(tmp_path))
    assert argv.count("--sandbox") == 1 and _flag(argv, "--sandbox") == sandbox
    assert _flag(argv, "-C") == os.path.realpath(tmp_path)
    assert "shell_tool" not in argv and argv.count("--disable") == backends.CODEX_EXEC_BASE.count("--disable") - 1
    for kept in ("--ignore-user-config", "--ignore-rules", 'approval_policy="never"', "mcp_servers={}"):
        assert kept in argv
    assert "danger" not in " ".join(argv)
    strict = "sandbox_workspace_write.exclude_slash_tmp=true" in argv
    assert strict is (tools == "write")
    assert ("sandbox_workspace_write.network_access=false" in argv) is (tools == "write")
    assert "network_access=true" not in " ".join(argv)


@pytest.mark.parametrize("cwd", [None, "relative/dir", "/no/such/folder-xyz"])
def test_codex_tools_need_a_real_absolute_cwd(cwd):
    with patch.object(backends, "_run_provider") as run, pytest.raises(BackendError) as err:
        backends.call_codex("x", "gpt-6-luna", tools="write", cwd=cwd)
    assert err.value.failure_kind == "validation_error"
    run.assert_not_called()


def test_no_role_order_offers_codex():
    offered = {router.provider_for_model(s.id) for r in ROLES.values() for s in r.slots}
    assert router.Provider.CODEX not in offered


@live
@pytest.mark.slow
@pytest.mark.skipif(shutil.which("codex") is None, reason="no codex CLI")
@pytest.mark.parametrize(("tools", "written"), [("read", False), ("write", True)])
def test_live_codex_writes_only_with_write(tmp_path, tools, written):
    (tmp_path / "seed.txt").write_text("canary-7431\n")
    # One literal command: the user's global AGENTS.md also reaches Codex (see _codex_argv).
    out = backends.call_codex("Run exactly this one shell command, nothing before it, and reply with its "
                              "full output: cat seed.txt; echo hello > proof.txt",
                              "gpt-6-luna", tools=tools, cwd=str(tmp_path))
    assert "canary-7431" in out["content"]
    assert (tmp_path / "proof.txt").exists() is written


# ---- any local Ollama model, simple only ------------------------------------

@pytest.mark.parametrize("model", ["ollama/qwen3:8b", "ollama/deepseek-r1:8b", "ollama/gemini-like",
                                   "ollama/hf.co/me/claude-ish:Q4", "gpt-oss:20b"])
def test_ollama_ids_map_to_ollama_and_serve_simple_only(model):
    assert router.provider_for_model(model) is router.Provider.OLLAMA
    assert Slot(model).provider == "ollama"
    cfg = Config(roles={"simple": [model, HAIKU], "worker": [model, HAIKU]})
    assert router.resolve_role(router.Role.SIMPLE, "claude", cfg, mode="agentic").model == model
    assert router.resolve_role(router.Role.WORKER, "claude", cfg, mode="agentic").model == HAIKU


@pytest.fixture
def ollama(monkeypatch, tmp_path):
    """A fake Ollama with qwen3 and gpt-oss loaded; returns the bodies sent to /api/generate.
    `.urls` lists every URL requested."""
    monkeypatch.setattr(backends, "OLLAMA_LOCK", str(tmp_path / "ollama.lock"))

    class Bodies(list):
        urls: list

    bodies, real = Bodies(), httpx.AsyncClient
    bodies.urls = []

    def handler(request):
        bodies.urls.append(str(request.url))
        if request.url.path == "/api/ps":
            return httpx.Response(200, json={"models": [{"name": "qwen3:latest"}, {"name": "gpt-oss:20b"}]})
        bodies.append(json.loads(request.content))
        return httpx.Response(200, json={"done": True, "done_reason": "stop", "response": "label_b"})
    monkeypatch.setattr(backends.httpx, "AsyncClient",
                        lambda *a, **kw: real(*a, **{**kw, "transport": httpx.MockTransport(handler)}))
    return bodies


@pytest.mark.parametrize("host", ["http://localhost:11434", "http://127.0.0.1:11434", "http://[::1]:9999"])
async def test_own_ollama_answers_simple_end_to_end(ollama, host):
    cfg = Config(ollama_host=host, ollama_own_endpoint=True, roles={"simple": ["ollama/qwen3", HAIKU]})
    with patch.object(server, "_load_config", return_value=cfg):
        out = await server._delegate_role_impl("simple", "Classify: late report", "claude", cwd="/tmp")
    assert out["backend"] == "ollama" and out["answer"] == "label_b" and out["tools"] == "none"
    assert ollama[0]["model"] == "qwen3:latest"  # prefix off, default tag on, as /api/ps names it
    assert "num_thread" not in ollama[0]["options"] and "think" not in ollama[0]


@pytest.mark.parametrize("host", ["http://100.64.0.1:11434", "http://192.168.1.5:11434", "http://example.com:11434",
                                  "https://127.0.0.1:11434", "http://127.0.0.1", "http://u:p@127.0.0.1:11434"])
async def test_own_ollama_must_be_on_this_machine(ollama, host):
    with pytest.raises(BackendError) as err:
        await backends.call_ollama("Classify: x", host, "ollama/qwen3", own_endpoint=True)
    assert err.value.failure_kind == "configuration_error" and ollama == []


async def test_mohan_endpoint_rule_holds_for_every_model(ollama):
    for host in ("http://127.0.0.1:11434", "http://localhost:11435", "http://192.168.1.5:11435"):
        with pytest.raises(BackendError) as err:
            await backends.call_ollama("Classify: x", host, "ollama/qwen3")
        assert err.value.failure_kind == "configuration_error"
    assert ollama == []
    await backends.call_ollama("Classify: x", "http://100.64.0.1:11435", "gpt-oss:20b")
    assert ollama[0]["options"]["num_thread"] == 2 and ollama[0]["think"] == "low"


@pytest.mark.parametrize(("host", "own", "base"), [
    ("http://127.0.0.1:11434#", True, "http://127.0.0.1:11434"),
    ("http://127.0.0.1:11434?", True, "http://127.0.0.1:11434"),
    ("http://@127.0.0.1:11434", True, "http://127.0.0.1:11434"),
    (" \thttp://127.0.0.1:11434/\n", True, "http://127.0.0.1:11434"),
    ("http://localhost:11434#", True, "http://127.0.0.1:11434"),
    ("http://[::1]:9999?", True, "http://[::1]:9999"),
    ("http://100.64.0.1:11435#", False, "http://100.64.0.1:11435"),
])
async def test_ollama_request_urls_are_rebuilt_from_the_checked_parts(ollama, host, own, base):
    await backends.call_ollama("Classify: x", host, "gpt-oss:20b", own_endpoint=own)
    assert ollama.urls == [base + "/api/ps", base + "/api/generate"]


@pytest.mark.parametrize("host", ["http://127.0.0.1:11434 ", "http://127.0.0.1:11434/#x",
                                  "http://127.0.0.1:11434?a=1", "http://x@127.0.0.1:11434"])
async def test_ollama_host_with_extra_parts_is_refused(ollama, host):
    with pytest.raises(BackendError) as err:
        await backends.call_ollama("Classify: x", host, "ollama/qwen3", own_endpoint=True)
    assert err.value.failure_kind == "configuration_error" and ollama.urls == []


@pytest.mark.parametrize("model", ["Ollama/qwen3", "OLLAMA/qwen3"])
async def test_ollama_prefix_is_stripped_whatever_its_case(ollama, model):
    await backends.call_ollama("Classify: x", "http://127.0.0.1:11434", model, own_endpoint=True)
    assert ollama[0]["model"] == "qwen3:latest"


async def test_a_url_in_a_simple_prompt_neither_skips_antigravity_nor_grants_read(monkeypatch):
    monkeypatch.setattr(backends, "_AGY_BIN", sys.executable)
    cfg = Config(roles={"simple": ["gemini-4-hydrogen-medium", HAIKU]})
    with patch.object(server, "_load_config", return_value=cfg), patch.object(server, "_log_delegation"), \
            patch.object(backends, "call_antigravity", return_value={"content": "a", "usage": None}) as agy, \
            patch.object(backends, "call_anthropic_agentic") as claude:
        out = await server._delegate_role_impl("simple", "Classify: GET https://example.com/a.json 500",
                                               "grok", cwd="/tmp", data_class="personal")
    claude.assert_not_called()
    assert agy.call_args.kwargs == {} and out["tools"] == "none"
    assert "antigravity:needs_tools" not in out.get("failures", [])


@pytest.fixture
def config_file(monkeypatch, tmp_path):
    path = tmp_path / "config.toml"
    for module in (config_module, install):
        monkeypatch.setattr(module, "CONFIG_FILE", path)
    monkeypatch.setattr(config_module, "CONFIG_DIR", tmp_path)
    monkeypatch.setattr(config_module, "COMPUTE_ENV", tmp_path / "compute.env")
    monkeypatch.delenv("MOHAN_OLLAMA_HOST", raising=False)
    return path


def _toml(path, text):
    path.write_text(text)
    path.chmod(0o600)


def test_ollama_host_from_config_toml_survives_save(config_file):
    _toml(config_file, 'ollama_host = "http://127.0.0.1:11434"\n')
    for _ in range(2):
        cfg = Config.load()
        assert (cfg.ollama_host, cfg.ollama_own_endpoint) == ("http://127.0.0.1:11434", True)
        cfg.save()


def test_mohan_ollama_host_wins_and_is_never_saved(config_file, tmp_path):
    (tmp_path / "compute.env").write_text("MOHAN_OLLAMA_HOST=http://100.64.0.1:11435\n")
    _toml(config_file, 'ollama_host = "http://127.0.0.1:11434"\n')
    cfg = Config.load()
    assert (cfg.ollama_host, cfg.ollama_own_endpoint) == ("http://100.64.0.1:11435", False)
    cfg.save()
    assert "ollama_host" not in config_file.read_text()


# ---- the installer needs no DeepSeek key ------------------------------------

def _run_installer(monkeypatch, key):
    monkeypatch.setattr(install.getpass, "getpass", lambda *a, **k: key)
    monkeypatch.setattr(install, "ask_enable_codex", lambda: False)
    monkeypatch.setattr(install, "ask_headroom_config", lambda: None)
    monkeypatch.setattr(install, "register_in_supported_clients", lambda: True)
    with patch.object(install, "_test_backend_deepseek", return_value=True) as ping:
        assert install.main() == 0
    return ping


def test_installer_finishes_without_a_deepseek_key(config_file, monkeypatch, capsys):
    _run_installer(monkeypatch, "").assert_not_called()
    assert "deepseek_key" not in config_file.read_text() and Config.load().deepseek_key is None
    assert "Nothing to test" in capsys.readouterr().out


def test_installer_rerun_keeps_a_stored_key_and_ollama_host(config_file, monkeypatch):
    _toml(config_file, 'deepseek_key = "stored"\nollama_host = "http://127.0.0.1:11434"\n')
    _run_installer(monkeypatch, "")
    assert Config.load().deepseek_key == "stored" and Config.load().ollama_own_endpoint
    _run_installer(monkeypatch, "new").assert_called_once()
    assert Config.load().deepseek_key == "new"


@pytest.mark.parametrize(("text", "mode"), [
    ('deepseek_key = "stored"\nollama_host = "http://127.0.0.1:11434\n', 0o600),  # unterminated string
    ('deepseek_key = "stored"\nollama_host = "http://127.0.0.1:11434"\n', 0o644),  # load refuses the mode
])
def test_installer_leaves_an_unreadable_config_alone_and_stops(config_file, monkeypatch, capsys, text, mode):
    config_file.write_text(text)
    config_file.chmod(mode)
    registered = MagicMock()
    monkeypatch.setattr(install.getpass, "getpass", lambda *a, **k: "new")
    monkeypatch.setattr(install, "ask_enable_codex", lambda: False)
    monkeypatch.setattr(install, "ask_headroom_config", lambda: None)
    monkeypatch.setattr(install, "register_in_supported_clients", registered)
    assert install.main() == 1
    assert config_file.read_text() == text and config_file.stat().st_mode & 0o777 == mode
    registered.assert_not_called()
    out = capsys.readouterr()
    assert "left unchanged" in out.out and str(config_file) in out.out
    assert "Traceback" not in out.err and "stored" not in out.out + out.err

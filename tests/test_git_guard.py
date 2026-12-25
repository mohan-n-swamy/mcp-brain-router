"""`git reset --hard` is blocked for Brain Router jobs by a PATH-first git shim.

Offline: only temp git repos; no model call. The `reset --hard` forms below run through
the shim inside a temp repo to prove they are stopped.
"""
from __future__ import annotations

import os
import subprocess
from pathlib import Path

import pytest

from mcp_brain_router import backends, guard

MESSAGE = "git reset --hard is blocked in Brain Router jobs (Mohan, 6 Dec 2026)"
REAL_GIT = guard.find_real_git()
pytestmark = pytest.mark.skipif(REAL_GIT is None, reason="git not installed")

_ISOLATED = {"GIT_CONFIG_GLOBAL": "/dev/null", "GIT_CONFIG_SYSTEM": "/dev/null"}


def _git(repo, *args):
    return subprocess.run([REAL_GIT, "-C", str(repo), *args], capture_output=True, text=True,
                          check=True, env={**os.environ, **_ISOLATED}).stdout.strip()


@pytest.fixture
def shim(tmp_path, monkeypatch):
    monkeypatch.setenv("BRAIN_ROUTER_STATE_DIR", str(tmp_path / "state"))
    return Path(guard.guard_dir()) / "git"


@pytest.fixture
def repo(tmp_path):
    r = tmp_path / "repo"
    r.mkdir()
    for cmd in (["init", "-q"], ["config", "user.email", "t@example.com"], ["config", "user.name", "t"]):
        _git(r, *cmd)
    (r / "a.txt").write_text("one\n")
    _git(r, "add", "a.txt")
    _git(r, "commit", "-q", "-m", "first")
    (r / "a.txt").write_text("two\n")
    _git(r, "commit", "-q", "-am", "second")
    (r / "a.txt").write_text("uncommitted\n")
    return r


def _run(shim, repo, *args, job=True):
    env = {**os.environ, **_ISOLATED}
    env.pop("BRAIN_ROUTER_JOB", None)
    if job:
        env["BRAIN_ROUTER_JOB"] = "1"
    return subprocess.run([str(shim), *args], cwd=repo, capture_output=True, text=True, env=env)


def _assert_untouched(repo, head):
    assert (repo / "a.txt").read_text() == "uncommitted\n"
    assert _git(repo, "rev-parse", "HEAD") == head


@pytest.mark.parametrize("args", [
    ["reset", "--hard"],
    ["reset", "--hard", "HEAD~1"],
    ["reset", "--hard=HEAD~1"],
    ["reset", "-q", "--hard", "HEAD~1"],
    ["reset", "HEAD~1", "--hard"],
    ["reset", "--ha"],          # git accepts unique prefixes
    ["reset", "--har", "HEAD~1"],
    ["-c", "k=v", "reset", "--hard"],
    ["-C", "{repo}", "reset", "--hard", "HEAD~1"],
    ["-C", "{repo}", "-c", "k=v", "--no-pager", "reset", "--hard"],
    ["--git-dir", "{repo}/.git", "reset", "--hard"],
    ["--work-tree={repo}", "--git-dir={repo}/.git", "reset", "--hard"],
])
def test_reset_hard_is_denied(shim, repo, args):
    head = _git(repo, "rev-parse", "HEAD")
    r = _run(shim, repo, *[a.format(repo=repo) for a in args])
    assert r.returncode != 0
    assert MESSAGE in r.stderr
    _assert_untouched(repo, head)


def test_reset_hard_via_alias_is_denied(shim, repo):
    head = _git(repo, "rev-parse", "HEAD")
    _git(repo, "config", "alias.nuke", "reset --hard")
    _git(repo, "config", "alias.sh", "!git reset --hard HEAD~1")
    for args in (["nuke"], ["nuke", "HEAD~1"], ["sh"], ["-c", "alias.zap=reset --hard", "zap"]):
        r = _run(shim, repo, *args)
        assert r.returncode != 0 and MESSAGE in r.stderr, args
        _assert_untouched(repo, head)


def test_alias_loop_fails_closed(shim, repo):
    _git(repo, "config", "alias.a", "b")
    _git(repo, "config", "alias.b", "a")
    r = _run(shim, repo, "a")
    assert r.returncode != 0 and MESSAGE in r.stderr


def test_allowed_forms_work(shim, repo):
    head = _git(repo, "rev-parse", "HEAD")
    first = _git(repo, "rev-parse", "HEAD~1")
    for args in (["status", "--short"], ["log", "--oneline"], ["reset", "--", "a.txt"],
                 ["reset", "-q", "HEAD", "a.txt"], ["reset"],
                 ["-C", str(repo), "-c", "a.b=v", "status"]):
        r = _run(shim, repo, *args)
        assert r.returncode == 0, (args, r.stderr)
    assert (repo / "a.txt").read_text() == "uncommitted\n"  # none of the above touched the tree
    _git(repo, "config", "alias.st", "status")
    assert _run(shim, repo, "st").returncode == 0
    assert _run(shim, repo, "reset", "--soft", "HEAD~1").returncode == 0
    assert _git(repo, "rev-parse", "HEAD") == first
    assert _run(shim, repo, "reset", "--mixed", head).returncode == 0
    assert _git(repo, "rev-parse", "HEAD") == head
    assert (repo / "a.txt").read_text() == "uncommitted\n"
    assert _run(shim, repo, "commit", "-q", "-am", "third").returncode == 0
    assert _git(repo, "rev-parse", "HEAD") != head


def test_path_after_dashdash_is_not_a_flag(shim, repo):
    (repo / "--hard").write_text("x")
    r = _run(shim, repo, "reset", "--", "--hard")
    assert r.returncode == 0, r.stderr


def test_shim_inert_without_job_env(shim, repo):
    """Without BRAIN_ROUTER_JOB the shim is a pass-through (temp repo only): the env gates it."""
    head = _git(repo, "rev-parse", "HEAD")
    r = _run(shim, repo, "reset", "--hard", "HEAD~1", job=False)
    assert r.returncode == 0
    assert _git(repo, "rev-parse", "HEAD") != head


def test_shim_bakes_absolute_real_git(shim):
    text = shim.read_text()
    assert "@REAL_GIT@" not in text and f"REAL_GIT = {REAL_GIT!r}" in text
    assert os.access(shim, os.X_OK)


@pytest.mark.parametrize("builder", ["_codex_env", "_grok_env", "_grok_lean_env",
                                     "_agentic_cli_env", "_agy_env"])
def test_job_env_has_shim_first_and_job_flag(builder, tmp_path, monkeypatch):
    monkeypatch.setenv("BRAIN_ROUTER_STATE_DIR", str(tmp_path / "state"))
    monkeypatch.setenv("BRAIN_ROUTER_JOB", "0")  # a parent value must not leak through
    if builder == "_grok_lean_env":
        monkeypatch.setattr(backends, "_ensure_grok_lean_home", lambda: str(tmp_path / "gh"))
    env = getattr(backends, builder)()
    assert env["BRAIN_ROUTER_JOB"] == "1"
    parts = env["PATH"].split(os.pathsep)
    assert parts[0] == str(tmp_path / "state" / "guard-bin")
    assert os.access(os.path.join(parts[0], "git"), os.X_OK)
    assert parts.count(parts[0]) == 1


def test_provider_dirs_cannot_precede_shim(tmp_path, monkeypatch):
    monkeypatch.setenv("BRAIN_ROUTER_STATE_DIR", str(tmp_path / "state"))
    monkeypatch.setattr(backends, "_GROK_BIN", "/opt/fake/bin/grok")
    parts = backends._grok_env()["PATH"].split(os.pathsep)
    assert parts[0] == str(tmp_path / "state" / "guard-bin")
    assert "/opt/fake/bin" in parts


def test_existing_shim_is_kept_when_rewrite_is_denied(tmp_path, monkeypatch):
    """A correct shim must stand even if the temp write raises (seatbelt)."""
    dest = tmp_path / "guard-bin"
    installed = guard.install_shim(dest, REAL_GIT)

    def boom(self, *args, **kwargs):
        raise OSError("seatbelt denied")

    monkeypatch.setattr(Path, "write_text", boom)
    again = guard.install_shim(dest, REAL_GIT)
    assert again == installed
    assert f"REAL_GIT = {REAL_GIT!r}" in again.read_text()
    assert not list(dest.glob(".git.*"))


def test_find_real_git_skips_our_shim(tmp_path, monkeypatch):
    dest = tmp_path / "guard-bin"
    guard.install_shim(dest, REAL_GIT)
    monkeypatch.setenv("PATH", str(dest))
    assert guard.find_real_git() == REAL_GIT


def test_which_git_in_job_env_is_the_shim(tmp_path, monkeypatch):
    import shutil
    monkeypatch.setenv("BRAIN_ROUTER_STATE_DIR", str(tmp_path / "state"))
    env = backends._agentic_cli_env()
    assert shutil.which("git", path=env["PATH"]) == str(tmp_path / "state" / "guard-bin" / "git")


def test_claude_worker_gets_deny_rules(tmp_path, monkeypatch):
    monkeypatch.setenv("BRAIN_ROUTER_STATE_DIR", str(tmp_path / "state"))
    seen = {}

    def fake_run(argv, **kw):
        seen["argv"], seen["env"] = list(argv), kw["env"]
        return subprocess.CompletedProcess(argv, 0, '{"result": "ok", "usage": {}}', "")

    monkeypatch.setattr(backends, "_run_provider", fake_run)
    try:
        backends.call_anthropic_agentic("p", "claude-sonnet-5", cwd=str(tmp_path), tools="write")
    except Exception:
        pass  # only the spawn matters here
    argv = seen["argv"]
    assert argv[argv.index("--disallowedTools") + 1] == backends.CLAUDE_DENY_RESET_HARD
    assert "Bash(git reset --hard*)" in backends.CLAUDE_DENY_RESET_HARD
    assert seen["env"]["BRAIN_ROUTER_JOB"] == "1"
    assert seen["env"]["PATH"].startswith(str(tmp_path / "state" / "guard-bin"))

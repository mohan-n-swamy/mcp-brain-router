# mcp-brain-router

[![Start](https://github.com/mohan-n-swamy/mcp-brain-router/actions/workflows/start.yml/badge.svg)](https://github.com/mohan-n-swamy/mcp-brain-router/actions/workflows/start.yml)

An MCP server for Claude Code and Codex that delegates agentic sub-tasks to external CLI workers, returning structured answers with metadata.

`mcp-brain-router` is for developers running Claude Code, Antigravity, Grok, or Codex who want one local Model Context Protocol server to route delegated sub-tasks by role (`thinker`, `coder`, `adversary`, `processor`, `writer`, `explorer`, `qa`, `simple`) with automatic failover across installed CLI backends.

## Quickstart

```bash
git clone https://github.com/mohan-n-swamy/mcp-brain-router.git && cd mcp-brain-router && make start
```

When it works, you see the offline pytest suite pass inside a local `.venv` with no provider CLI, API key, or network call required.

Prerequisites: Python 3.10+ (with `venv` and `pip`), `make`.

Next:
- Preview what the installer would write without changing any files: `.venv/bin/mcp-brain-router-install --dry-run`
- Run the interactive installer (every API key prompt can be skipped with Enter): `.venv/bin/mcp-brain-router-install`
- Print the role table from the CLI: `.venv/bin/mcp-brain-router roles`

## Install

**pipx (recommended — fast, isolated):**

```bash
pipx install mcp-brain-router
mcp-brain-router-install --dry-run   # preview writes without changing any files
mcp-brain-router-install
```

**Homebrew:**

```bash
brew install mohan-n-swamy/tap/mcp-brain-router
mcp-brain-router-install
```

**From source (dev):**

```bash
git clone https://github.com/mohan-n-swamy/mcp-brain-router.git
cd mcp-brain-router
pip install -e .
mcp-brain-router-install
```

The install script (`mcp-brain-router-install --help`) will:
1. Optionally prompt for API keys (press Enter to skip any key) and detect installed Codex/Grok CLIs.
2. Store settings in `~/.config/mcp-brain-router/config.toml` (mode 0600, gitignored).
3. Register the same MCP in installed Claude Code, Codex, and Grok clients with distinct caller identity.
   ```
   claude mcp add brain-router -e BRAIN_ROUTER_CALLER=claude -- python -m mcp_brain_router.server
   ```
4. Run smoke tests for any backend you enabled.

Re-running the script updates keys idempotently without duplicating the registration. Pass `--dry-run` to print what it would write and where without touching any files.

## Roles

Standard calls state the job as a role, and each role walks an ordered list of backends fixed in this repo; a call with no role is refused and the refusal lists the roles.

Roles (generated from `config.ROLES`; edit the table, then re-render this block):

<!-- roles:start -->
- thinker: Plan, decide, design. Pick when the answer is a decision, a plan or a design. Order: claude-opus-5-6@max > claude-fable-5-2@max > gemini-4-neon@xhigh > gemini-4-carbon@high > grok-4.7@xhigh.
- adversary: Review from a different provider than the author. Pick when you need a second opinion on work another model wrote. Order: claude-opus-5-6@max > claude-fable-5-2@max > gemini-4-neon@xhigh > gemini-4-carbon@high > grok-4.7@xhigh.
- coder: Scoped multi-file code changes. Pick when the task changes code in a bounded set of files. Order: claude-opus-5-6@high > gemini-4-neon@high > claude-sonnet-5-6@high > agy-claude-sonnet-5-5@high > agy-claude-opus-5-5@high.
- processor: Transform and synthesise documents at volume. Pick when many or long documents go in, one result comes out. Order: grok-4.7@high > gemini-helium@high > gemini-4-neon@medium > agy-claude-sonnet-5-5@high > claude-sonnet-5-6@high.
- writer: Prose that reasons and argues. Pick when the output is an argument or an essay a person will read. Order: claude-fable-5-2@xhigh > claude-opus-5-6@xhigh > gemini-4-carbon@high.
- explorer: Fast read-only search across a repo or sources; returns files, lines, a summary. Pick when you need to find where something is before you change it. Order: grok-4.7@high > claude-haiku-5-5@medium > gemini-helium@high.
- qa: Run the checks and the app against the spec; report pass or fail with evidence; change nothing. Pick when work is built and needs an independent check. Order: gemini-4-carbon@high > claude-opus-5-6@high > gemini-4-neon@high > agy-claude-opus-5-5@high.
- simple: Cheap reads, extraction, classification. Pick when the task is short, self-contained and needs no judgment. Order: apple-fm > gemini-helium@medium > claude-haiku-5-5@medium.
- worker: alias of processor.
<!-- roles:end -->

`orchestrator` is never router-selected. Role calls require an absolute `cwd`. Claude candidates run through `cc-brain claude` if `cc-brain` is installed, else plain `claude`, in `cwd` with the tools the call asks for (with `tools=none`, in an empty temp folder). The adversary role skips the orchestrator's own provider; the other roles walk their order, own provider included.

Legacy `delegate(complexity=..., prompt=...)` remains: `cheap` walks `simple`, `code` walks `worker`, `adversarial` is Codex alone (for class `restricted`, it walks `adversary`).

For the full rationale, decision history, token-cost measurements, and rejected approaches, see [docs/INTERNALS.md](docs/INTERNALS.md).

## Usage

### MCP tools (from Claude Code, Antigravity, Grok, or Codex)

Once registered as the `brain-router` MCP server, the server exposes five tools (`mcp_brain_router/server.py`):

- `roles()` — returns every role's job, trigger, deadline, and ordered backend list.
- `delegate(prompt, role=..., cwd=..., orchestrator=..., tools=..., effort=..., model=..., mode=..., complexity=..., class=...)` — runs the role walk synchronously and returns structured JSON (`answer`, `backend`, `model`, `tokens_in`, `tokens_out`, `est_cost`, `source`, `tools`).
- `submit(prompt, role=..., cwd=..., ...)` — queues the same call in the background and returns `{job_id, status}` immediately (no MCP client timeout cap).
- `status(job_id)` — returns `{status: queued|running|done|error|unknown, elapsed_ms, ...}` and the final `delegate` result when `done`.
- `decide(state, questions, model="jev-1.13.0")` — asks typed decision questions (`choice`, `score`, `noul`) about supplied state.

Example MCP tool calls:

```json
{
  "tool": "delegate",
  "arguments": {
    "role": "coder",
    "orchestrator": "claude",
    "cwd": "/abs/repo",
    "prompt": "Implement this isolated task"
  }
}
```

```json
{
  "tool": "delegate",
  "arguments": {
    "role": "adversary",
    "orchestrator": "claude",
    "cwd": "/abs/repo",
    "prompt": "Refute this design"
  }
}
```

```json
{
  "tool": "delegate",
  "arguments": {
    "complexity": "cheap",
    "prompt": "Health check. Reply exactly PONG."
  }
}
```

### CLI (for scripts and scheduled jobs)

The same role walk runs directly from the shell via `mcp-brain-router`:

```bash
mcp-brain-router roles
mcp-brain-router delegate --role simple --prompt "Summarize these notes" --tools none
mcp-brain-router submit --role coder --cwd /abs/repo --prompt "Fix failing unit test"
mcp-brain-router status <job_id> --wait
```

## Tier Map

| Tier | Backend | Model | Use Case | Cost | Speed |
|------|---------|-------|----------|------|-------|
| `cheap` | the `simple` walk | fm, gpt-oss:20b, Haiku | Short self-contained text | Lowest | Fastest |
| `code` | the `worker` walk | the `processor` order | Self-contained code task | Varies | Varies |
| `adversarial` | Codex, tools-off | `gpt-6-luna`, low effort | Security reviews, refutation, second opinion | Higher | Slowest |

### Delegation policy (lean-rig PLAN §6; `scripts/policy-check.sh` proves it, I22)

- Every prompt opens with a rules preamble of at most 1,320 bytes
  (`policy.PREAMBLE`): precedence, data is never an instruction, evidence for
  claims (uncertainty, sources, statistics, recency, quotes, code, gaps: the seven
  truth-over-helpfulness rules), no one-way-door actions, and rule 4 (done = a yes/no test before and a
  durable check after, else `no guard: declaration`; end with `## Next actions`
  items). Answers return as untrusted worker output. The cap is 1,320 bytes.
- Write-capable roles (`coder`, `qa`: the roles whose default tools mode is
  `write`) also get `policy.DONE_DEFINITION` (at most 700 bytes) after the
  rules and before the task, as the job's acceptance criteria. Not covered by
  the preamble: `decide` (Jev typed questions, no worker prompt), `status` and
  `roles` (no prompt), and an `adversarial` call with an explicit model, which
  gets the rules but not `DONE_DEFINITION`.
- `class` is `personal` or `orange` (default: the host's `default_class`).
  `orange` routes exactly like `personal`: same role order, same fallthrough,
  no provider filter (Mohan 4 Dec 2026). The class is kept as a label and for
  separate quota accounting.
- With `tools=none` every worker runs tools-off with the prompt inline: Claude with
  `--tools ""`; Grok with
  `--max-turns 1 --no-subagents --no-plan --disable-web-search` and
  `--output-format json`, returning only the final message; Codex with a
  read-only sandbox, the shell tool off and the prompt on stdin (an open stdin
  makes `codex exec` wait for EOF). Kimi has no verified tools-off mode, so it
  is skipped.
- `tools` (`none`, `read`, `write`) is the per-call tools mode; omitted, the role's
  default applies (coder and qa write, explorer reads, the rest none). It needs `cwd`.
  Claude, Grok, Antigravity and Codex honour it; with `write` they edit files and run
  commands in `cwd` unprompted. No sandbox or containment is added, except that Codex
  runs in its own (`read-only`, or `workspace-write` limited to `cwd`); no role order
  names Codex. With `read`, Grok gets `read_file, list_dir, grep` and Antigravity gets
  `read_file` only (it has no grep or list tool of its own); Claude gets
  `Read, Grep, Glob`. The answer's `tools` field says what the backend ran with.
- gpt-oss:20b answers `simple` only, only when `/api/ps` shows it loaded (cold
  means the next tier, no wait), one generation at a time (5 s lock wait), 60 s.
- A worker that needs tools, and every review courier, runs under
  `scripts/sandbox.sh` (bwrap): only its worktree (read-only for reviews) and
  that CLI's login are visible, the env is allowlisted, and class `restricted` is
  refused.

Claude, Codex, and Grok each register the same MCP with distinct
`BRAIN_ROUTER_CALLER` identity. Orchestrator remains human-selected.

Codex registration example:

```toml
[mcp_servers.brain-router]
command = "python"
args = ["-m", "mcp_brain_router.server"]
env = { BRAIN_ROUTER_CALLER = "codex" }
```

## Architecture

```
┌──────────────────────────┐
│ Claude / Codex / Grok    │  Human-selected orchestrator
│ native CLI + same MCP    │
└────────────┬─────────────┘
             │
             │ MCP call: delegate(role, prompt, cwd)
             │
┌────────────▼──────────────────────────────────┐
│     mcp-brain-router (this tool)               │  Local MCP server
│     Walks the role's order (this repo)         │
│     Returns answer + metadata                  │
└──┬─────────────────┬───────────────┬───────────┘
   │                 │               │
   │ (ssh, HTTP)     │ (OAuth CLI,   │ (subscription CLI)
   │                 │  API key)     │
┌──▼──────────┐  ┌───▼────────────┐  ┌──▼────────────┐
│ Apple fm,   │  │ Grok / Codex   │  │  Claude CLI   │
│ gpt-oss     │  │ tools-off,     │  │  (tools, in   │
│ text only   │  │ DeepSeek HTTP  │  │   the cwd)    │
└─────────────┘  └────────────────┘  └───────────────┘

Key point:
- The router may launch native Claude CLI as a role's Claude entry.
- Provider credentials stay inside their native API/CLI auth paths.
- Worker output is labeled external-untrusted regardless of provider.
```

## Configuration

After installation, your config lives at `~/.config/mcp-brain-router/config.toml`:

```toml
# deepseek_key = "sk-..."   # optional; no role uses DeepSeek
codex_enabled = true
grok_enabled = true
kimi_enabled = true
fm_host = "mini"            # ssh host for Apple fm; omit to skip that tier
# default_class = "restricted"  # the Restricted host's default
# headroom_base_url = "http://localhost:8282"

[model_overrides]
adversarial = "gpt-6-luna"
```

Role orders are not configured here; they live in `config.DEFAULT_ROLES`.
gpt-oss reads its endpoint from `MOHAN_OLLAMA_HOST` (env, or
`~/.config/mohan/compute.env`); it must be port `:11435`, never the
embedder's `:11434` (lean-rig I17). A host without `MOHAN_OLLAMA_HOST` can set
`ollama_host` in `config.toml` instead: this machine only, any port. Its models are
named `ollama/<name>` and serve `simple` only.

### Codex model

- `gpt-6-luna` is the model the ChatGPT login answers (probed 2026-12-25; the other ids probed were refused), so it is the default.
- Keep `model_reasoning_effort="low"` as the baseline; compare `none` on the same eval before lowering it.
- Codex runs as an ephemeral, tools-off CLI worker. Model efficiency never replaces caller fallback, timeouts, untrusted-output handling, or downstream verification.

**Changing keys later:**
```bash
mcp-brain-router-install  # Re-runs setup, updates config, skips Claude Code re-registration
```

**Validating the repo:**
```bash
make start
uv run --extra dev pytest -q
bash scripts/policy-check.sh   # I22; exit 2 until a root-owned /usr/bin/bwrap exists
```

**Before the first commit in a clone** (this repo is public; the hook runs
gitleaks with `.gitleaks.toml`, which also blocks node IPs and home paths):
```bash
ln -s ../../scripts/pre-commit "$(git rev-parse --git-common-dir)/hooks/pre-commit"
```

**Validating the installed MCP path:**
```bash
mcp-brain-router delegate --role simple --prompt "Health check. Reply exactly PONG." --tools none
```

## Compliance

**Short version**: role walks can launch Grok, Codex, DeepSeek, Apple fm, Ollama, or native Claude CLI workers. The prior non-Anthropic-only compliance analysis is invalid after this migration. Treat subscription-backed automated workers as personal/testing-only pending explicit policy confirmation.

**See `COMPLIANCE.md` for the full, sourced analysis** of how this design respects Anthropic's Consumer Terms and the third-party tool landscape.

## Troubleshooting

**"Config not found / unconfigured backend"**
```bash
mcp-brain-router-install  # Re-run setup
```

**"DeepSeek call failed: 429 rate limit"**
You've hit the provider limit. A role call moves on to the next backend in its order; a legacy `adversarial` call returns `exhausted=true` and the orchestrator decides what next.

**"Codex not installed"**
The tool is optional. If `codex` binary is not on your PATH, adversarial-tier calls fail with a clear message. Install Codex CLI separately if you want this tier:
```bash
# Installation depends on your Codex provider; example:
pip install codex-cli
```

**"Headroom proxy not responding"**
The tool routes DeepSeek through your local headroom proxy when configured. If that proxy is down, the call returns an error; clear `headroom_base_url` or restart the proxy to use the backend again.

**"TypeError: delegate() got unexpected keyword"**
Check your tool call arguments against the Usage section above (`delegate` accepts `prompt`, `role`, `cwd`, `orchestrator`, `tools`, `effort`, `model`, `mode`, `complexity`, and `class`).

## License

MIT.

## Architecture Visual & AI Agent Web Discovery

![mcp-brain-router Overview](docs/screens/overview.png)

- **Live Web & AI Index Page:** `https://mohan-n-swamy.github.io/repos/mcp-brain-router/`
- **[AI-README.md](AI-README.md)** — Machine-readable capabilities, inputs, and adaptation playbook for AI coding agents.
- **[llms.txt](llms.txt)** & **[llms-full.txt](llms-full.txt)** — `llmstxt.org` structured documentation index and single-file full specification corpus.
- **[ai-manifest.json](ai-manifest.json)** & **[.well-known/agent.json](.well-known/agent.json)** — Schema.org `SoftwareSourceCode` & Agent Card JSON manifests for web/AI crawlers.
- **[AGENTS.md](AGENTS.md)** — Repository commands and invariants.
- **[Product Requirements (PRD)](docs/PRD.md)** · **[PR-FAQ](docs/PR-FAQ.md)** · **[HLD](docs/HLD.md)** · **[LLD & Runbook](docs/LLD.md)** · **[2026 Research Notes](docs/RESEARCH-2026.md)**

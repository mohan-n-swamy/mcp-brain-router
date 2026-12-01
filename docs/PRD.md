# Product Requirements Document — mcp-brain-router — Role-Based Multi-Provider MCP Router

A local Model Context Protocol (MCP) server for Claude Code, Antigravity, Grok, and Codex that delegates self-contained tasks across 8 specialized roles (`thinker`, `adversary`, `coder`, `processor`, `writer`, `explorer`, `qa`, `simple`) with 300-second ping-cached quota failover and cross-provider adversarial enforcement.

## 1. Problem

Single-provider coding sessions hit subscription rate limits mid-build, burn frontier tokens on trivial extraction tasks, and suffer from single-family sycophancy when reviewing their own designs. `mcp-brain-router` separates orchestration from worker selection so every sub-task routes to the best available model family automatically.

## 2. Users and Jobs-to-be-Done

| Persona | Job-to-be-Done |
|---|---|
| Claude Code / Antigravity / Grok Power User | Delegate sub-tasks across subscriptions and local models (`apple-fm`, Ollama) without manual switching. |
| Engineering Rig Maintainer | Enforce cross-provider `adversary` design and code reviews automatically. |

## 3. Core Capabilities

- Eight fixed, auditable role cascades in `config.ROLES` (`thinker`, `adversary`, `coder`, `processor`, `writer`, `explorer`, `qa`, `simple`).
- Cross-provider `adversary` filter that automatically skips the caller's own model provider.
- 300-second model health/quota ping cache (`~/.local/state/brain-router-ping.json`) preventing repeated timeout stalls.
- Isolated `agy` one-shot execution cutting input overhead from ~25,640 tokens to ~10,060 tokens via scoped plugin exclusion and deny-all tool hooks.

## 4. Configurable Inputs

Adopters configure the system for their own organization without editing core application logic:

| Variable | Default / Example | Purpose |
|---|---|---|
| `BRAIN_ROUTER_CALLER` | `claude` | Identifies the calling orchestrator (`claude`, `antigravity`, `grok`, `codex`) |
| `CONFIG_TOML` | `~/.config/mcp-brain-router/config.toml` | Mode-0600 file holding optional provider API keys |

## 5. Phasing and Stability Exit Criteria

1. **Phase 1 (Local Synthetic Run):** Clone the repository, copy `.env.example` to `.env`, and run the quickstart commands against synthetic seed data. Exit criterion: smoke checks pass with zero external credentials.
2. **Phase 2 (Read-Only Shadow Wiring):** Connect read-only credentials or webhook listeners in shadow/dry-run mode. Exit criterion: 100 consecutive events or queries reconcile cleanly against source records.
3. **Phase 3 (Production Cutover):** Enable live writes, alerts, or routing behind bounded retry and idempotency guards.

## 6. Non-Goals

- Shipping organization-specific business rules hardcoded in application source.
- Storing credentials, personal customer records, or tenant URLs inside version control.
- Replacing deterministic validation or arithmetic with unconstrained model prompts.

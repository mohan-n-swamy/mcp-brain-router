# AGENTS.md — mcp-brain-router — Role-Based Multi-Provider MCP Router

Read this file first before modifying `mcp-brain-router`.

## Purpose

A local Model Context Protocol (MCP) server for Claude Code, Antigravity, Grok, and Codex that delegates self-contained tasks across 8 specialized roles (`thinker`, `adversary`, `coder`, `processor`, `writer`, `explorer`, `qa`, `simple`) with 300-second ping-cached quota failover and cross-provider adversarial enforcement.

## Commands

```bash
pipx install mcp-brain-router && mcp-brain-router-install
mcp-brain-router roles
pytest -q
```

## Module Map

  - `mcp_brain_router/server.py`: MCP server exposing `roles`, `decide`, and `delegate` tools
  - `mcp_brain_router/config.py`: Canonical 8-role cascade definitions and per-role timeouts
  - `bin/`: Deck builders, routing-mode gates, and benchmark utilities

## Invariants

1. Keep all organization names, credentials, domains, and thresholds in `.env` or external config files. Never hardcode company names, host IPs, or secrets in source files.
2. Deterministic business logic belongs in code and lookup tables, not inside LLM prompts.
3. Update `docs/HLD.md`, `docs/LLD.md`, and `.env.example` in the same commit whenever an interface or environment variable changes.
4. Run the repository smoke check and secret scan before opening a pull request.

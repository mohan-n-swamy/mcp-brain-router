# Low-Level Design (LLD) & Operations Runbook — mcp-brain-router — Role-Based Multi-Provider MCP Router

This document defines the module responsibilities, environment contract, and operational procedures for `mcp-brain-router`.

## 1. Module and File Inventory

| Path | Responsibility |
|---|---|
| `mcp_brain_router/server.py` | MCP server exposing `roles`, `decide`, and `delegate` tools |
| `mcp_brain_router/config.py` | Canonical 8-role cascade definitions and per-role timeouts |
| `bin/` | Deck builders, routing-mode gates, and benchmark utilities |

## 2. Environment Variable Contract

| Variable | Default / Example | Required | Description |
|---|---|---|---|
| `BRAIN_ROUTER_CALLER` | `claude` | Yes | Identifies the calling orchestrator (`claude`, `antigravity`, `grok`, `codex`) |
| `CONFIG_TOML` | `~/.config/mcp-brain-router/config.toml` | Yes | Mode-0600 file holding optional provider API keys |

## 3. Extension Recipe

1. Run `mcp-brain-router-install` to register the MCP server in Claude Code, Grok, and Codex.
2. Call `delegate(role='adversary', ...)` before shipping non-trivial architectural changes.

### Time limits (2026-12-04)

| Entry | Role deadline | Per-model cap |
|---|---|---|
| `delegate` via MCP | min(role deadline, 540 s) | 360 s CLI default |
| `delegate` via shell | role deadline (15 or 30 min) | half the deadline when it is 30 min, else 360 s |
| `submit` job | none (24 h stand-in) | none (24 h stand-in) |

## 4. Operations Runbook

### 1. Inspect live role cascades

```bash
mcp-brain-router roles
```

### 2. Re-register across installed harnesses

```bash
mcp-brain-router-install
```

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

### 3. Dry-run the quota pacing and run its guard

```bash
mcp-brain-router pace --role explorer --role thinker      # today's lanes, pace and each role's order; no model call
mcp-brain-router pace --check                             # sync the quota file, write the heartbeat; exit 1 when red
```

`quota.pace_order` (pure) applies the rule after `quota.reorder`: `pace = days_left / period_days * 100`; `pct_left < pace` moves the lane last (the one furthest over pace at the very end); `pct_left < BRAIN_ROUTER_QUOTA_FLOOR_PCT` drops it, unless no eligible slot would remain (then it stays, is logged as a warning and recorded in the delegation log as `pacing.only_lane`). Status-line caches (`quota.read`) fill claude, agy, gemini and grok when their reading is newer than the file's entry; the file is the home for any lane without a poller. An entry keeps routing until its `resets_at` passes (a past reset or a malformed entry is missing data); `quota.check` goes red when an entry is older than `BRAIN_ROUTER_QUOTA_STALE_H`, or when a lane under the floor was still used since it first read under it (`skip_since`, carried across status-line overwrites; an outside writer should keep that key; delegation log), and writes `brain-router-quota.json` to `BRAIN_ROUTER_HEARTBEAT_DIR`.


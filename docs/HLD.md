# High-Level Design (HLD) — mcp-brain-router — Role-Based Multi-Provider MCP Router

A local Model Context Protocol (MCP) server for Claude Code, Antigravity, Grok, and Codex that delegates self-contained tasks across 8 specialized roles (`thinker`, `adversary`, `coder`, `processor`, `writer`, `explorer`, `qa`, `simple`) with 300-second ping-cached quota failover and cross-provider adversarial enforcement.

## 1. System Topology

```mermaid
flowchart LR
    Orch["Claude / Antigravity / Grok"] -->|"delegate(role=...)"| Router["mcp-brain-router"]
    Router --> Ping["300s Ping & Quota Cache"]
    Ping --> Local["apple-fm / Ollama ($0)"]
    Ping --> Cloud["Claude · Gemini · Grok CLIs"]
```

## 2. Architectural Decisions and Rejected Alternatives

| Decision | Why It Holds | Rejected Alternative |
|---|---|---|
| Role-owned cascades in repo code (`config.ROLES`) | Keeps routing deterministic and inspectable rather than hidden in per-host config drift. | Ad-hoc model names hardcoded in every skill |
| Cross-provider `adversary` skip | Guarantees a design authored by Claude is critiqued by Gemini or Grok (and vice versa). | Self-review by the same model family |

## 3. Data Flow and Failure Boundaries

1. **Configuration Boundary:** Startup validates `.env` variables and declarative config schemas before accepting traffic or running scheduled jobs.
2. **Adapter Boundary:** External services (databases, chat channels, HRMS, warehouses, or LLM providers) sit behind explicit adapter modules so failures stay isolated and testable with local mocks.
3. **Quota pacing:** each provider lane (claude, gemini, agy, grok, local) carries `pct_left`, `resets_at` and `period_days` in one quota file. A lane burning faster than the days left allow (`pct_left` below `days_left / period_days * 100`) goes to the end of every role's order; under the 15% floor it is skipped unless it is the only eligible lane. A lane with no usable entry (missing, malformed, past its reset) keeps its place and is logged; an old but valid entry keeps routing and turns the guard red after 24 h. `mcp-brain-router pace --check` is the guard that feed-sla watches.
4. **Observability and Audit:** State transitions and job executions emit structured logs and deterministic status records rather than mutating state silently.

## 4. Scaling Notes

- **1x to 10x load:** Single-node Docker Compose or process supervisor handles standard team workloads with indexed database queries and bounded worker concurrency.
- **First bottleneck at 10x+:** High-frequency webhook or batch ingestion queues; mitigate by separating the stateless HTTP receiver from background worker processes sharing Redis or PostgreSQL locks.

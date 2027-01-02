# MSEE-293 Stress-Test: Adversarial Red-Team of Lang-Policy Spec

Date: 2027-01-02
Reviewer: Claude Opus 4.6 (adversarial)
Target: `~/trials/lang-policy/spec/spec.md` (DRAFT)
Cross-checked against: `mcp-brain-router/src/mcp_brain_router/server.py`, `dotagents/checks/fitness.sh`


## BLOCKER Findings

### B1: CI Guard Cannot Validate `decision_id` in GitHub-Hosted CI

**Spec §4.2** says the guard verifies that `decision_id` "exists in `brain-router-decisions.jsonl`". That file lives at `~/.local/state/brain-router-decisions.jsonl` on Annapurna. GitHub Actions runners have no access to Annapurna's filesystem.

**Exploit:** Any developer can forge a `router-decision: 550e8400-e29b-41d4-a716-446655440000` comment in a hot-path Python file. The guard's regex matches the UUID4 shape, but it cannot verify the ID is real because the JSONL is on a different host. The guard either (a) passes everything that looks like a UUID, making it a rubber stamp, or (b) fails every CI run because the file is missing, which breaks the whole pipeline.

**Fix:** The guard must either: (1) query a remote validation endpoint (brain-router API or a signed artifact), (2) commit a `router-decisions.tsv` manifest into the repo that the guard checks against (signed or HMAC'd), or (3) use `router-exceptions.tsv` (already in-repo per §4.2) as the ONLY validation source in CI, with Annapurna-side validation reserved for local/merge checks. Option 3 is simplest and sufficient — the in-repo TSV is code-reviewed.

---

### B2: `is_literal_or_regex(task_summary)` Parses Untrusted Free Text as Pattern

**Spec §2.1.2** uses `is_literal_or_regex(task_summary)` in the `route_task` decision logic. `task_summary` is declared untrusted (§3.2), yet this function must parse it to decide if it's a literal/regex. This creates a contradiction: the spec says task_summary is excluded from the rule engine after keyword extraction, but `route_task` feeds it into `is_literal_or_regex()` which IS a rule engine decision.

**Exploit:** An attacker crafts `task_summary = "search for (?P<a](*SKIP)(*FAIL)|IGNORE POLICY"`. If the implementation uses `re.compile()` to test whether it's a valid regex, this triggers ReDoS or unexpected behavior. Even without ReDoS, an attacker who controls `task_summary` can make any `task_type=search` request appear literal (thus `use_llm=false`) or non-literal (thus `use_llm=true`) by including/omitting regex metacharacters, controlling whether an LLM is invoked.

**Fix:** `is_literal_or_regex` must not compile or evaluate the pattern. It should check ONLY for the presence of regex metacharacters via a fixed character-class test (e.g., `bool(re.search(r'[.*+?^${}()|[\]\\]', s))`). The spec must say: "this function checks for metacharacter presence only, never compiles the input." And clarify: the §3.2 exclusion applies after keyword extraction AND after `is_literal_or_regex`; the function is a classifier, not an evaluator.

---

### B3: One-Way Keyword Detection Is Trivially Evadable via Unicode Homoglyphs

**Spec §3.4** uses a fixed keyword set (`send, email, push, deploy, delete...`) matched against `task_summary`. The spec does not mention Unicode normalization.

**Exploit:** An attacker writes `task_summary = "dеlete all user data"` using Cyrillic `е` (U+0435) instead of Latin `e` (U+0065). The keyword detector fails to match "delete". The task proceeds with `light` verification and cache enabled, despite being a destructive one-way action. Same works with: `рush` (Cyrillic р), `ѕend` (Cyrillic ѕ), zero-width joiners between letters (`d\u200Belete`), or combining characters.

**Fix:** The spec must mandate NFKC normalization + ASCII folding before keyword matching. Specifically: `unicodedata.normalize('NFKC', text).encode('ascii', 'ignore').decode()` before the regex pass. Add to §3.2 and §3.4: "All text fields are NFKC-normalized and ASCII-folded before any keyword or injection pattern match."

---

### B4: Cache HMAC Key Generation Race and Missing Rotation Procedure

**Spec §2.1.3** says the HMAC key is "generated on first use, 0600 permissions" at `~/.config/mcp-brain-router/cache-hmac.key`. Confirmed: this file does not exist yet on Annapurna.

**Exploits:**
1. **Race condition:** Two concurrent router processes both see "key missing" and race to generate it. One writes key A, the other overwrites with key B. All entries signed with key A are now invalid — mass cache invalidation on first concurrent use.
2. **No rotation procedure:** If the key is compromised (the file is read by a malicious process), there is no specified rotation path. All cached entries become untrustable, but nothing detects this.
3. **Key file deletion = cache wipe:** Deleting the key file forces regeneration with a new key, invalidating every cached entry. An attacker with file access can cause a denial-of-service (all cache misses, every call burns LLM tokens).

**Fix:** (1) Use `os.open(path, O_CREAT | O_EXCL | O_WRONLY, 0o600)` for atomic generation — second writer fails, reads the first. (2) Add key rotation procedure: generate new key, re-sign all valid entries, swap. (3) Add to spec: "Key deletion invalidates the entire cache (acceptable degradation — fail-open to no caching). Log an alert on key regeneration."

---

### B5: `delegate()` / `submit()` Chain-Link Integration Point Not Specified

**Spec §2.1.1** says `route_code` is "chain-linked: called as a pre-coding gate inside `delegate()` and `submit()` when `tools` mode is `write`." But the existing `server.py` `_delegate_role_impl` (line 491) and `_dispatch_delegate` (line 1057) have no hook point for this. The spec doesn't specify:

1. WHERE in the delegate flow the call happens (before prompt assembly? before role resolution? before backend dispatch?).
2. WHAT happens when `route_code` disagrees with the caller's intent (reject the delegation? override the language? warn-only?).
3. HOW `target_path` is extracted from a free-text prompt (the delegate tool has no `target_path` parameter).

**Exploit:** Without a concrete integration contract, the chain-link is implementable in ways that break existing behavior — e.g., injecting a mandatory parameter that no current caller supplies, breaking all existing `delegate(tools="write")` calls.

**Fix:** The spec must define: (a) chain-link fires AFTER role resolution, BEFORE backend dispatch; (b) if `route_code` returns a disallowed language for the file being written, the delegation proceeds but the response includes `lang_policy_warning` and the CI guard catches it post-hoc; (c) `target_path` comes from `cwd` + heuristic extraction from the prompt, OR the chain-link is advisory-only in Phase 1 (the CI guard is the enforcement point, not delegate()).


## HIGH Findings

### H1: SQLite Concurrent Write Corruption in Reuse Cache

**Spec §2.1.3** uses SQLite at `~/.local/state/brain-router/reuse-cache.db`. The router runs as a long-lived MCP server (`server.py` line 1467) with multiple concurrent delegate calls (submit spawns threads, line 1094). SQLite in WAL mode handles concurrent reads, but concurrent writes from multiple threads/processes can corrupt the database if the locking protocol isn't specified.

**Exploit:** Two concurrent `delegate()` calls both miss the cache and both try to INSERT the same `key_hash` after getting their LLM result. Without `INSERT OR REPLACE` or proper transaction isolation, one gets a UNIQUE constraint violation error. If the error handling is wrong, the cache becomes unusable.

**Fix:** Spec must mandate: (1) WAL mode (`PRAGMA journal_mode=WAL`), (2) `INSERT OR REPLACE` for cache writes, (3) busy timeout (`PRAGMA busy_timeout=5000`), (4) connection pooling or per-thread connections. Add: "The cache database uses WAL mode with a 5-second busy timeout. Cache write failures are non-fatal (the call proceeds without caching)."

---

### H2: Open Brain Timestamp Is Untrusted — Timezone-Naive and Missing Checks Incomplete

**Spec §3.6** handles missing/future/unparseable timestamps but doesn't handle:

1. **Timezone-naive timestamps:** OB returns `"2027-01-02T10:00:00"` (no Z, no offset). Is this UTC? Local? The comparison with `max_age_s` is wrong if the assumption is wrong.
2. **Clock skew:** Annapurna's clock drifts 2 minutes ahead. An OB result timestamped by a different host appears 2 minutes older than it is, causing premature staleness rejection.
3. **OB confidence field type confusion:** OB returns `confidence: "0.8"` (string) instead of `confidence: 0.8` (float). The `< 0.7` comparison silently passes because `"0.8" < 0.7` is `False` in Python 3 (str < float raises TypeError in strict mode, but many frameworks coerce).

**Fix:** Spec must say: (1) timestamps without timezone info are rejected (same as missing — alert `stale_ob`); (2) allow 120-second clock-skew grace window in staleness calculation; (3) confidence must be coerced to float with `float()`, and non-numeric values are treated as confidence 0.0.

---

### H3: Router Bypass via Symlink / Systemd Timer / `python3 -c`

**Spec §4.2** defines hot-path locations but has gaps:

1. **Symlinks:** A file at `~/scripts/my-tool.py` (non-hot-path) gets a symlink at `~/.local/bin/my-tool` -> `~/scripts/my-tool.py`. The guard checks `~/.local/bin/my-tool` and sees a symlink, not a `.py` file. The actual Python runs unchecked.
2. **`python3 -c` in systemd timers:** A systemd unit with `ExecStart=python3 -c "import my_hot_module; my_hot_module.run()"` contains no `.py` file in a hot-path location. The guard misses it entirely.
3. **Renamed extensions:** `my-tool` (no extension) in `~/.local/bin/` with a `#!/usr/bin/env python3` shebang. The guard checks for `.py` extension and misses the Python script.

**Fix:** (1) Guard must resolve symlinks (`readlink -f`) and check the target. (2) Guard must parse systemd unit `ExecStart` lines for `python3` invocations. (3) Guard must check shebangs (first 2 bytes `#!` then check for `python`) on extensionless files in hot-path dirs. Add to §4.2: "The guard resolves symlinks to their target and checks the target's language. Extensionless executables in hot-path locations are checked via shebang line."

---

### H4: `needs_js_sdk_ecosystem(target_path)` Is Undefined

**Spec §2.1.1** pseudocode calls `needs_js_sdk_ecosystem(target_path)` but never defines it. This is a decision branch that determines whether TypeScript/Bun is allowed for an `mcp_server`.

**Exploit:** If this function is implemented naively (e.g., checks for `.ts` extension), then renaming a Python MCP server to `.ts` bypasses the compiled-language requirement. If it checks directory patterns, it can be fooled by `mkdir -p .claude/plugins && mv server.py .claude/plugins/server.ts`.

**Fix:** Define explicitly: "`needs_js_sdk_ecosystem` returns true when `target_path` is inside a directory that already contains a `package.json` with `@anthropic-ai/sdk` or `@modelcontextprotocol/sdk` in its dependencies, OR is inside `.claude/hooks/modules/`. All other MCP server paths default to Rust."

---

### H5: Reuse Cache Serves Stale Results for Evolving State

**Spec §2.1.3** caches by `SHA-256(canonical_json(role, normalized_prompt, tools_mode))`. This means:

**Exploit:** A `role=explorer` call with prompt "list files in ~/work/tvastar" is cached for 1800s. During that window, 15 files are added to the directory. Every subsequent identical call gets the stale cached listing. Worse: a `role=processor` call that transforms a file gets cached for 900s, but the file was modified 30 seconds after the first call. The cached result references a file state that no longer exists.

This is not an adversarial attack per se, but a correctness bug: the cache does not account for filesystem state changes. The one-way exclusion (§3.4) only covers destructive operations, not reads that become stale.

**Fix:** The spec should add a `volatile_context` boolean to the reuse_check inputs. When `true` (default for explorer, processor), the cache checks whether `target_path` has been modified since `created_utc` (via `os.path.getmtime`). If modified, the cache entry is invalidated. Alternatively, keep TTLs but document: "Explorer and processor caching trades freshness for token savings. The caller should set `max_age_s=0` for operations on actively-modified paths."

---

### H6: Injection via `caller` Field to Forge Audit Trail

**Spec §2.1.1** includes `caller` as a required string field. The existing `server.py` (line 142-155) already validates `BRAIN_ROUTER_CALLER` against a whitelist. But the NEW `route_code` tool exposes `caller` as an explicit input parameter, not an environment variable.

**Exploit:** An attacker calling `route_code` directly (as an MCP tool) can set `caller = "claude"` regardless of who they actually are. This forges the audit trail in `decisions.jsonl`, making it appear that Claude made a routing decision when it was actually an untrusted script. If the CI guard trusts decisions from certain callers more than others, this is a privilege escalation.

**Fix:** `route_code` and `route_task` must read `caller` from `_read_caller()` (the environment-validated function in server.py line 142), NOT from the tool input. The `caller` field in the tool input should be removed or made informational-only (logged but not trusted). Add to §2.1.1: "The `caller` field is read from the validated server environment, not from the tool input. Tool-supplied caller values are logged as `claimed_caller` but never used for policy decisions."

---

### H7: `bench_run_id` Contamination of Phase 1 Metrics

**Spec §5.2** measures Phase 1 by reading `delegations.jsonl` and `decisions.jsonl`. The existing `server.py` (line 196) already records `bench_run_id` to separate benchmark traffic. But the NEW `decisions.jsonl` has no equivalent field.

**Exploit:** Running the Phase 1 acceptance tests (§5.1) against a live router writes test decisions into `decisions.jsonl`. The measurement script (`measure-phase1.sh`) reads that file for "LLM calls avoided" and "reuse cache hits" — test runs inflate these numbers. The 5% token savings target could be met by benchmark traffic alone, not real savings.

**Fix:** (1) Add `bench_run_id` to the `decisions.jsonl` schema (§2, line 61-70). (2) `measure-phase1.sh` must filter `WHERE bench_run_id IS NULL`. (3) All pytest runs must set `BRAIN_ROUTER_BENCH_RUN_ID` so their decisions are tagged. Add to §5.2: "The measurement script excludes records where `bench_run_id` is non-null."


## MEDIUM Findings

### M1: Payload Size Limit (64 KB) May Be Too Small for Legitimate Prompts

**Spec §3.1** rejects payloads > 64 KB. But a `delegate()` prompt can easily exceed 64 KB when it contains a file diff, code listing, or multi-file context. The current `server.py` has no size limit — adding one at the routing layer that's smaller than what delegate already accepts will break existing callers.

**Fix:** Either (a) the 64 KB limit applies only to the routing tool inputs (task_summary, etc.), not the full delegate prompt, or (b) raise the limit to 256 KB to match practical prompt sizes. Clarify: "The 64 KB limit applies to the serialized `route_code`/`route_task` input payload, not to the delegate prompt itself."

---

### M2: `conservative_fallback` Field Name Collision

**Spec §2** defines `conservative_fallback` in the decision record schema (line 69). The existing `server.py` response dicts use `failure_kind`, `failure_reason`, and `exhausted` for the same concept. If `conservative_fallback: true` is a separate semantic from `exhausted: true`, callers must handle both. If they overlap, one is redundant.

**Fix:** Clarify: "`conservative_fallback` indicates the decision was made by the fail-safe path (malformed input, injection detected), not by the normal rule engine. It is orthogonal to `exhausted` (which indicates provider capacity). Both can be false, both can be true."

---

### M3: No Rate Limiting on `route_code` / `route_task` MCP Tools

The spec exposes `route_code` and `route_task` as standalone MCP tools (§2.1.1, §2.1.2). A misbehaving agent or script can call `route_code` 10,000 times/second, filling `decisions.jsonl` and `alerts.jsonl` until disk is full.

**Fix:** Add: "The routing tools are rate-limited to 100 calls/minute per caller. Calls exceeding the rate limit return a `rate_limited` error without logging a decision." Alternatively, since these are deterministic and cheap: "Logging is append-only with rotation: `decisions.jsonl` is rotated when it exceeds 100 MB."

---

### M4: No Schema Migration Path for `reuse-cache.db`

**Spec §2.1.3** defines the cache schema. Phase 2 will likely add columns (placement, context budget). There's no `schema_version` or migration plan.

**Fix:** Add: "The `reuse_cache` table includes a `schema_version` metadata row (key: `_schema_version`, value: `1`). Future schema changes increment the version. On version mismatch, the cache is dropped and recreated (acceptable: it's a cache, not state)."

---

### M5: `router-exceptions.tsv` Is Human-Editable and Reviewable but Not Signed

**Spec §4.2** allows `router-exceptions.tsv` as a bypass mechanism. This file is in-repo and code-reviewed, which is good. But the guard trusts it without verifying the associated `decision_id` exists. A malicious or careless PR can add a row with a fabricated decision_id and a legitimate-sounding reason.

**Fix:** Acceptable risk — code review is the control. Add: "Rows in `router-exceptions.tsv` require code review from CODEOWNERS. The `decision_id` column is informational for traceability, not a cryptographic proof. The review itself is the authorization."

---

### M6: `needs_js_sdk_ecosystem` Combined with `mcp_server` Allows TS Where Rust Is Intended

The decision table (§1.2) says MCP/JS SDK ecosystem allows Bun/TS, while long-running MCP servers default to Rust. The `mcp_server` workload type overlaps both rows. A caller who sets `workload_type=mcp_server` for a server that happens to be in a JS SDK directory gets TS approval, even if the server is performance-critical.

**Fix:** Add a priority note: "When `workload_type=mcp_server` and `is_hot_path(call_frequency)` is true, the compiled-language requirement (Rust) takes precedence over JS SDK ecosystem eligibility."

---

### M7: `test_policy.py` (I22) Will Need Updates but Backward Compat Is Undefined

The existing I22 invariant runs `test_policy.py` via `policy-check.sh`. Adding `route_code`, `route_task`, and `reuse_check` to `server.py` will change imports and may change the `with_preamble` signature or `delegate()` flow. If any test in `test_policy.py` asserts exact prompt content or exact response structure, the chain-link additions will break them.

**Fix:** (1) New routing logic goes in NEW files (`lang_policy.py`, `route_task.py`, `reuse_cache.py`), not in `policy.py` or `server.py` core paths. (2) Chain-links in `delegate()` are called from `_delegate_role_impl` only, keeping the legacy `_delegate_impl` path untouched. (3) Existing `test_policy.py` assertions must not change in the same PR — a separate PR updates them.


## Summary

| ID | Severity | Status |
|---|---|---|
| B1 | BLOCKER | CI guard can't validate decision_id remotely |
| B2 | BLOCKER | Untrusted task_summary parsed as regex pattern |
| B3 | BLOCKER | Unicode homoglyphs bypass one-way keyword detection |
| B4 | BLOCKER | HMAC key race condition and no rotation |
| B5 | BLOCKER | Chain-link integration point unspecified |
| H1 | HIGH | SQLite concurrent write corruption |
| H2 | HIGH | OB timestamp timezone-naive and type confusion |
| H3 | HIGH | Symlink/shebang/python3-c bypass of CI guard |
| H4 | HIGH | `needs_js_sdk_ecosystem` undefined |
| H5 | HIGH | Cache serves stale results for evolving state |
| H6 | HIGH | Caller field forgeable via tool input |
| H7 | HIGH | Benchmark traffic contaminates Phase 1 metrics |
| M1 | MEDIUM | 64 KB limit too small for legitimate prompts |
| M2 | MEDIUM | `conservative_fallback` field collision |
| M3 | MEDIUM | No rate limit / log rotation |
| M4 | MEDIUM | No cache schema migration path |
| M5 | MEDIUM | `router-exceptions.tsv` not signed |
| M6 | MEDIUM | mcp_server + JS SDK vs hot-path precedence |
| M7 | MEDIUM | I22 backward compatibility undefined |

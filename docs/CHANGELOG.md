> **Snapshot:** main `3cab472` on mac_host, linux_worker and workstation_host, read with `git log` on each host on 2026-11-25. The sections below the 2026-11-25 entry, and the other files in `docs/`, are a snapshot of 2026-07-30 and are stale.

# CHANGELOG — mcp-brain-router

## 2026-12-08: quota-aware pacing (branch annapurna/quota-pacing)

Mohan, 8 Dec 2026: the router checks each provider's quota on its own and demotes or skips a model whose provider is burning faster than the days left allow; nothing is removed by hand. `quota.py` gains `pace_order` (pure), `load_pacing` and `check`. Per lane (claude, gemini, agy, grok, local) an entry holds `pct_left`, `resets_at` (ISO with offset), `period_days` and `updated_at`, in `~/.config/brain-router/quota.json` (`BRAIN_ROUTER_QUOTA_FILE`). `pace = days_left / period_days * 100`; `pct_left < pace` moves the lane last in every role (the furthest over pace at the very end); `pct_left < 15` skips it unless it is the only eligible lane left (kept, warned, and recorded as `pacing.only_lane` in the delegation log). A missing, malformed or past-reset entry changes nothing and is logged once per process; an entry older than 24 h still routes until its reset (pct_left only falls inside a period, so an old reading under-demotes at worst) and turns the guard red. The status-line caches fill claude, agy, gemini and grok when newer than the file; local and the API-spend lane `claude-api` (no router model) are written by an outside writer. `mcp-brain-router pace` dry-runs the order with today's numbers; `pace --check` syncs the file and writes the `brain-router-quota` ops heartbeat (red: an entry older than 24 h, or a lane under the floor still used since it first read under it). Proof: `tests/test_pacing.py` (ahead of pace, below the floor, only lane, missing data, the guard, the walk wiring). The existing reorder, the deck gate and `test_quota_order.py` are unchanged; `tests/conftest.py` points the quota file, caches and heartbeat at a temp dir.

## 2026-12-06: Jev `decide()` gets no truth preamble (branch annapurna/jev-truth-preamble)

Checked the systemone contract (https://docs.typesafe.ai/api.md and the served openapi.json, fetched 2026-12-06): `SystemOneRequest` has `model`, `state`, `questions`, `assets`; no system, instructions or preamble field. The only text slots are `state` (the object Jev judges; prefixing it changes what is asked) and each question's `instructions` (part of the question). Jev answers choice/score/noul over supplied state and writes no facts, sources, quotes or code. So the seven rules are not sent and no side-channel is added. Recorded in `jev.py` (comment, `JEV_REQUEST_KEYS`), the `decide` tool description, and `docs/jev-provider.md`. Guard: `tests/test_jev.py::test_evaluate_payload_has_only_state_questions_model_and_state_is_verbatim` (stubbed httpx, no live call) fails if the payload gains a key, `state` is altered, or the preamble appears in it.

## 2026-12-06: seven truth-over-helpfulness rules in the preamble (branch annapurna/truth-over-helpfulness-preamble)

Mohan, 6 Dec 2026: the seven truth-and-accuracy rules apply to every provider, including workers the router dispatches (Apple FM, Ollama/gpt-oss, Claude, Gemini, Grok, Codex), which do not read the shared agent instructions. `policy.PREAMBLE` rule 2 now carries them, merged into the evidence rule rather than pasted beside it: uncertainty (say so, no guess as fact), sources (never invent titles, authors or URLs; "no verified source"), statistics (flag unverified numbers, cite a primary source), recency (flag topics that may predate the data cutoff), quotes (never attribute unless certain), code (never invent functions, APIs or syntax; check current docs), gaps (no assumptions; resolve from context and tools first; ask only if a wrong guess is consequential, which adapts the original "always ask" to the act-don't-ask tenet). Existing rules 1, 3, 4 and the closing line were tightened without dropping a clause. Cap: a faithful summary did not fit in 1,200 bytes after tightening (the preamble is 1,313), so `PREAMBLE_MAX_BYTES` rises to 1,320, the minimum round figure above the text. Still free of paths, file names and URLs (`backends._FM_TOOL_SHAPED` does not match). Guard: `tests/test_policy.py::test_preamble_carries_the_seven_truth_over_helpfulness_rules`, run by `scripts/policy-check.sh`. Not covered: Jev `decide()`, which sends typed questions and never calls `with_preamble`.

## 2026-12-06: role orders restored to D19 (branch annapurna/i22-restore-d19)

`config.py` had drifted from D19 (dotagents `specs/lean-rig/DECISIONS.md`, Mohan 2026-11-25) since `f02a2b51` (4 Dec, live install taken byte-for-byte). Restored: thinker/adversary opus before carbon; processor (and its alias `worker`) hydrogen before neon; writer opus before carbon; explorer grok before hydrogen. `tests/test_policy.py::test_d17_role_order` and the README block were right and are unchanged; lean-rig I22 is green again. Stale "alias of coder" comments now say processor.

## 2026-12-06: preamble rule 4 and DONE_DEFINITION (branch annapurna/mechanism-tenet)

Founding tenets 1 and 2 (mechanism, action; Mohan, 6 Dec 2026) enter every delegate prompt. `policy.PREAMBLE` gains rule 4, "Done = verification before + guard after": a change is done only with a yes/no test run before it ships and a durable check that fires when it breaks again, else `no guard: declaration`; every deliverable ends with `## Next actions` items (owner, ISO due date, proof). The preamble is 1,162 bytes, inside the unchanged `PREAMBLE_MAX_BYTES` of 1,200, so the test, `scripts/policy-check.sh` and the docs keep their number. `policy.DONE_DEFINITION` (574 bytes, cap `DONE_DEFINITION_MAX_BYTES` 700) is appended, between the rules and the task, for the roles in `policy.WRITE_ROLES` (default tools mode `write`: `coder`, `qa`); `with_preamble(prompt, role)` takes the role and `_delegate_role_impl` passes it. Tests in `tests/test_policy.py`: rule 4 present, `DONE_DEFINITION` appended for coder and qa (also through the real role walk), absent for simple and every other role, both texts byte-capped and free of path, file and URL shapes. Not covered: `decide`, `status`, `roles`, and `adversarial` with an explicit model (rules only). 18 tests fail identically on main `1033bb4` and on this branch (cause not investigated here: role-order, failover and README-table checks); none is new.

## 2026-12-04: async jobs have no time limit (branch annapurna/async-jobs-no-timeout)

Standing rule from Mohan, every provider: a `submit` job has no role deadline and no per-model cap (`server.UNBOUNDED_JOB`, 24 h stand-in `ASYNC_JOB_LIMIT_S` where a CLI needs a number). `delegate` through MCP or the shell keeps the role deadline. A timeout keeps `failure_kind: timeout` instead of being relabelled `transient_error`.

## 2026-11-25: roles, failover, tools, quota (PRs 23 to 27)

The state now. The one definition of a role is `config.ROLES`; the README block and the tool description are generated from it.

| PR | What is true after it |
|---|---|
| 23 | Three ids moved to their successors: `grok-4.7`, `claude-fable-5-2`, `claude-sonnet-5-5` |
| 24 | Eight roles in one table: thinker, adversary, coder, processor, writer, explorer, qa, simple. Each slot is a model and a thinking level. `worker` is an alias of `processor`. A call with no role is refused with the table; a `roles` tool returns it. Any failure marks the model, not its provider; after a quota or timeout failure a sibling is pinged first, result kept 5 minutes (`ping.py`). Local entries are capped at 15 s and each entry leaves a reserve for the ones after it. Thinker, adversary, writer and qa have a 30-minute deadline and a 15-minute call |
| 25 | The walk reads the status line's quota files (`quota.py`): a provider at 90% or more goes last in every role; in coder, processor, explorer and simple a provider ahead of its weekly pace gives up first place; a missing or stale reading changes nothing. `scores.tsv` holds dated, sourced scores; `python -m mcp_brain_router.propose` ranks each role from them and prints where that differs from the table. It only prints |
| 26 | `tools` is `none`, `read` or `write`; coder and qa default to write, explorer to read, the rest to none. Grok and Antigravity honour it on the same terms as Claude. Write mode has no containment on any provider. Antigravity read mode reads named files and cannot search or list. The response reports the tools mode that ran |
| 27 | `mcp-brain-router delegate --role <role>` and `mcp-brain-router roles` from the shell, for scripts and scheduled jobs. Exit 0 on an answer, 1 otherwise |

Suite on the branch of PR 27: 571 passed, 2 failed, 2 skipped on mac_host (macOS). The failures predate these PRs: `test_deck_and_router_provider_names_agree_on_every_live_card` and `test_sandbox_refusals` (Linux only). `test_real_agy_one_shot_is_lean_with_the_rig_plugin_installed` is a live token-count test that fails on some runs.

Known and open:

- A tools-off Grok call on a 16 KB review prompt timed out twice (360 s, then 570 s). The earlier failure, ending with no final message, has a unit test; no live call has shown Grok answer that prompt.
- Every Claude worker call runs with edit and shell tools, in every role. A `none` call answered by Claude reports `write`.
- The weekly model check does not yet call `propose`. No scheduled job calls the router yet.
- 38 of the 46 score rows are search quotes, marked `quote` in the table.
- Decision record: dotagents `specs/lean-rig/DECISIONS.md`, D19.

## Version 0.1.1 (package)

Shipped 2026-07-15: `--version`/`--help`, sdist allowlist, PyPI + brew + public GitHub.

## Git trail (newest first, this run)

| SHA | Summary |
|-----|---------|
| `e5524eb` | feat: yank GLM from default role cascades |
| `517f41e` | status: kimi shard promotion parked |
| `2fb4e2c` | feat: promote kimi (K3) into default role shards |
| `601ce28` | feat: add kimi as provider |
| `b6de59a` | docs: pipx + brew install (PyPI 0.1.1) |
| `2b9b906` | build: explicit sdist allowlist |
| `3691a26` | chore: bump to 0.1.1 |
| `8376057` | feat: --version / --help CLI flags |
| `86930e6` | chore: gitignore local publish runbook |
| `24469cd` | chore: pre-publish scrub |
| `33848a5` | status: both §9.6 bugs fixed+merged |
| `9b45191` | fix(security): validate BRAIN_ROUTER_CALLER (#15) |
| `536f7f9` | fix: transient error advances role cascade (#14) |
| `9f81c41` | status: park — crash-on-transient noted |
| `16fc2b8` | feat: role-owned provider shard + grok worker (#13) |
| `fd7d1a8` | Merge PR #12 agentic-worker reliability |
| `c947b80` | fix(agentic): AGENTIC_SYSTEM directive |
| `803796b` | fix(agentic): stdin-prompt, sandbox, nested-Codex |
| `18fd1a6` | fix(agentic): PATH-fix env for cc-glm + cc-brain (#11) |
| `f6e0d8c` | fix(agentic): fail loud on missing/invalid cwd (#10) |

## Uncommitted at snapshot (working tree)

- **Budget-optimized DEFAULT_ROLES** (2026-07-26): thinker fable-first, adversary opus-first, worker kimi→grok→sonnet→terra, simple kimi→haiku→luna.
- **Universal skip-self** in `resolve_role` (was adversary-only on HEAD).
- README / STATUS / tests aligned to the above.
- **Not pushed.** MCP restart required for live process.

## Knowledge rebase (2026-07-30)

- First `docs/` surface: PR-FAQ, EXPLAINER, HANDOVER, CHANGELOG, CAPABILITIES, `.rebase-snapshot.json`.
- Quarantined root dep tarballs → `.rebase-quarantine/2026-07-30/`.
- Wiki + index restamped; VPS ops_host checked (not deployed).

## Component index

| Path | Job |
|------|-----|
| `server.py` | MCP entry, `delegate`, audit, cascade loop |
| `router.py` | Roles, routing, skip-self |
| `backends.py` | Provider clients |
| `config.py` | Config load/save, defaults |
| `install.py` | Installer + client registration |

## External service index

| Service | Endpoint / binary | Auth |
|---------|-------------------|------|
| DeepSeek | api.deepseek.com anthropic messages | config key |
| GLM | api.z.ai anthropic messages | config key |
| Headroom | configurable base URL | passthrough keys |
| Codex | `codex` CLI | CLI auth |
| Grok | `grok` CLI | OAuth login |
| Kimi | `kimi` CLI | OAuth login |
| Anthropic CLI | `cc-brain claude` | Claude CLI creds |
| GLM agentic | `cc-glm` | GLM via CC wrapper |

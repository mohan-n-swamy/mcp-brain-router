#!/usr/bin/env python3
"""run-bench.py — C07, the benchmark harness (specs/001-agent-capability-routing).

Runs real jobs against real routing and records MEASURED cost and SCORED quality.
Owns bench/baseline.json and bench/results.json. Writes neither deck.json nor
cards.json -- C07's boundary: the benchmark feeds ranking, it must not perform it,
or the measurement and the thing measured become one artifact.

--baseline is the reason this exists and the reason it runs first. It measures the
8 frozen fixtures on TODAY's routing. prd.md R6 makes the headline result a delta,
and a delta needs a before; today's routing stops existing the moment C04 ships,
so this number is unrecoverable if skipped (execution-plan.md slice 0b).

Governed by specs/001-agent-capability-routing/.rigor.md. The must-not rows are
mechanised here, not merely intended:
  #1 no estimated cost      -> cost_basis has no default; unmeasurable writes "unmeasured"
  #3 no partial as whole    -> meta.planned set before the first call, meta.complete last
  #4 no rotating in a delta -> --baseline filters rotating and takes no job list
  #5 no similarity at B4/B5 -> refused at LOAD, before any spend
  #8 no log pollution       -> BRAIN_ROUTER_BENCH_RUN_ID stamps every record
 #11 no unapproved spend    -> --dry-run and --baseline are separate invocations

--seed-round is R26's week-0 bootstrap. "Top 3 per band by measured cost" needs
the ranking it is supposed to produce, so week 0 measures a CONTENDER set --
per band, the cards clearing the floor with the leftmost list price plus every
card within 2x of it -- each routed to its EXACT card, never to a role. List
price selects who gets measured; it never ranks anything. Writes rows keyed by
(card, band, size_class) into bench/results.json, merged, never dropping rows
from other runs.
"""
from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import os
import re
import statistics
import subprocess
import sys
import pathlib
import shutil
import tempfile
import time
import uuid
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
SPEC = Path(os.environ.get("CODE_WORKSHOP") or Path.home() / "work" / "code-workshop") / "specs" / "001-agent-capability-routing"
JOBS = SPEC / "bench" / "jobs"
ROUTING = SPEC / "bench" / "routing-today.json"
RESULTS = SPEC / "bench" / "results.json"
CARDS = Path.home() / ".local" / "state" / "brain-router" / "cards.json"
# Which (provider, model) ids the subscription CLIs actually expose. cards.json
# lists every model a creator publishes; a ChatGPT-account codex, the grok CLI
# and the zai claude-code proxy each accept a short list of them. The first
# seed (2026-09-05) spent three of five B1 contenders on ids the CLIs refuse.
REACH = SPEC / "bench" / "reachability.json"
HEADROOM = Path.home() / ".local" / "state" / "headroom.json"
DELEG_LOG = Path.home() / ".local" / "state" / "brain-router-delegations.jsonl"
TRIALS = 3  # R30: median of 3. One run lets a 534s hang or a lucky 48s call decide a band.

# The providers that can run a benchmark trial AT ALL. backends.py has no
# call_deepseek_agentic, so a deepseek card cannot execute in agentic mode --
# it is excluded from contention here, and the exclusion is PRINTED, never
# silent, because a missing provider looks identical to a broken one otherwise.
# Deck namespace (cards.json/headroom.json names), not router enum names.
AGENTIC_PROVIDERS = {"zhipu", "openai", "xai", "moonshot", "anthropic"}

# A hyphen between two digit groups is a decimal point in the router's naming:
# the AA slug `grok-4-5` is the router's `grok-4.5`. COPIED from
# build-deck.py (which explains why this derivation is name-shape, not a
# verified provider id) rather than imported -- bin/ is not an importable
# package and duplicating three lines beats an importlib shim for a script.
_VERSION_HYPHEN = re.compile(r"(?<=\d)-(?=\d)")


def router_model_for(slug: str) -> str:
    return _VERSION_HYPHEN.sub(".", slug)


def card_effort(card: dict) -> str | None:
    """cards.json effort -> the router's effort argument. "base" is the CLI
    default; "non-reasoning" is the C06 low setting (thinking disabled on the
    HTTP adapters, --effort low on the CLIs)."""
    e = card.get("effort") or "base"
    if e == "base":
        return None
    if e == "non-reasoning":
        return "low"
    return e

sys.path.insert(0, str(REPO / "src"))


_JUDGE_SPEND: list[dict] = []  # scoring calls: real spend, never folded into job cost


class Refused(Exception):
    """A STOP condition from C07. Raised at load, before anything is spent."""


# ---------------------------------------------------------------- load + refuse

def load_fixtures(frozen_only: bool) -> list[dict]:
    fx = [json.loads(p.read_text()) for p in sorted(JOBS.glob("*.json"))]
    if not fx:
        raise Refused(f"no fixtures under {JOBS}")
    for f in fx:
        # C07 STOP: the runner must REFUSE a B4/B5 job scored by similarity. At those
        # bands the reference is an answer Opus produced, so similarity measures
        # Opus-likeness and marks a different-but-valid finding set wrong (R29).
        if f["band"] in ("B4", "B5") and f["scoring"] not in ("rubric",):
            raise Refused(
                f"{f['id']}: band {f['band']} scored by {f['scoring']!r}. "
                "B4/B5 score on rubric only (R29) -- refusing before any spend."
            )
        # C07 STOP: a job with no reference answer measures nothing and cannot be scored.
        if f["scoring"] == "reference" and not f.get("reference", {}).get("answer"):
            raise Refused(f"{f['id']}: scoring=reference but no reference answer.")
        if not any(a.get("p0") for a in f.get("acceptance", [])):
            raise Refused(f"{f['id']}: no P0 acceptance item (R28).")
    if frozen_only:
        fx = [f for f in fx if not f["rotating"]]
    return fx


def load_routing(fixtures: list[dict]) -> dict:
    """The 'before' routing table. Must-not #2: a job is never silently re-routed,
    so the table is a reviewed file, not a heuristic buried in this script."""
    if not ROUTING.exists():
        raise Refused(f"missing {ROUTING} -- the baseline cannot guess today's routing.")
    r = json.loads(ROUTING.read_text())
    missing = [f["id"] for f in fixtures if f["id"] not in r["jobs"]]
    if missing:
        raise Refused(f"routing-today.json has no row for: {missing}")
    return r


def fixture_set_hash(fixtures: list[dict]) -> str:
    """A changed prompt invalidates the series (bench/README.md). The hash makes
    that detectable rather than a thing someone has to remember."""
    blob = json.dumps([{"id": f["id"], "prompt": f["input"]["prompt"]} for f in fixtures],
                      sort_keys=True).encode()
    return hashlib.sha256(blob).hexdigest()[:16]


def read_headroom() -> dict:
    try:
        return json.loads(HEADROOM.read_text())
    except Exception as e:
        return {"error": str(e)}


def git_head() -> str:
    try:
        return subprocess.run(["git", "-C", str(REPO), "rev-parse", "--short", "HEAD"],
                              capture_output=True, text=True, timeout=10).stdout.strip()
    except Exception:
        return "unknown"


# ------------------------------------------------------------- seed round (R26)

def reach_key(card: dict) -> str:
    return f"{card['provider']}/{router_model_for(card.get('model') or card['slug'])}"


def load_reachability() -> dict:
    if not REACH.exists():
        return {}
    return json.loads(REACH.read_text()).get("models") or {}


def save_reachability(models: dict) -> None:
    REACH.parent.mkdir(parents=True, exist_ok=True)
    REACH.write_text(json.dumps({"updated_at": datetime.now(timezone.utc).isoformat(),
                                 "models": models}, indent=2, sort_keys=True) + "\n")


def contender_sets(require_probed: bool = True) -> list[dict]:
    """R26 week 0: per band, the cards clearing the floor (deck.py BAND_FLOORS)
    with price_blended > 0 on an agentic provider whose model id the CLI is
    known to accept, then the leftmost by list price plus every card within 2x
    of it. List price picks who gets MEASURED; it never ranks a live card --
    that separation is the whole content of R26.

    require_probed: a contender whose (provider, model) has never been probed
    refuses the seed. Spending three trials to learn "unknown model id" is
    what --probe-cards exists to prevent."""
    from mcp_brain_router.deck import BANDS, BAND_FLOORS
    if not CARDS.exists():
        raise Refused(f"missing {CARDS} -- the seed round selects from cards.json (C01).")
    cards = json.loads(CARDS.read_text())["cards"]
    reach = load_reachability()
    out = []
    for band in BANDS:
        floor = BAND_FLOORS[band]
        # price_blended > 0: a zero price is a fetch artefact, not a free card.
        eligible = [c for c in cards
                    if c.get("capability") is not None and c["capability"] >= floor
                    and isinstance(c.get("price_blended"), (int, float))
                    and c["price_blended"] > 0]
        excluded = Counter(c["provider"] for c in eligible
                           if c["provider"] not in AGENTIC_PROVIDERS)
        pool = [c for c in eligible if c["provider"] in AGENTIC_PROVIDERS]
        unreachable = [c["slug"] for c in pool
                       if (reach.get(reach_key(c)) or {}).get("ok") is False]
        pool = [c for c in pool if c["slug"] not in unreachable]
        if not pool:
            raise Refused(f"band {band}: every card clearing floor {floor} is excluded "
                          f"({dict(excluded)}) or unreachable ({unreachable}) "
                          f"-- nothing to seed it with.")
        cheapest = min(c["price_blended"] for c in pool)
        contenders = sorted((c for c in pool if c["price_blended"] <= 2 * cheapest),
                            key=lambda c: (c["price_blended"], -c["capability"]))
        unprobed = sorted({reach_key(c) for c in contenders if reach_key(c) not in reach})
        if unprobed and require_probed:
            raise Refused(f"band {band}: contender model ids never probed: {unprobed}. "
                          f"Run --probe-cards first (one tiny call per id).")
        out.append({"band": band, "floor": floor, "contenders": contenders,
                    "excluded": excluded, "unreachable": unreachable,
                    "unprobed": unprobed})
    return out


# ---------------------------------------------------------------- execution

def _attachment_text(fixture: dict, scratch: str) -> str:
    """Attachments are paths, resolved against the vault. Keep them as paths in the
    prompt where the executor has a cwd -- it Reads them itself."""
    # COPY each attachment into the trial's scratch dir and reference the COPY.
    # A scratch cwd alone does not contain these jobs: passing an absolute vault
    # path invites the worker to write back to it, and that is exactly what
    # happened -- b4-security-review was asked to REVIEW bin/fetch-provider-table.py
    # and instead rewrote it in place, 76 insertions into a production file, while
    # b3-write-test added a test to the repo. Both runs did it. The job stays real
    # because the content is identical; only the path it can reach changes.
    vault = pathlib.Path(os.environ.get("CODE_WORKSHOP") or pathlib.Path.home() / "work" / "code-workshop")
    box = pathlib.Path(scratch)
    out = []
    for a in fixture["input"].get("attachments", []):
        q = pathlib.Path(a)
        # Same bases as validate-fixtures.py, or a fixture the validator accepts can
        # fail here: f3's attachment is a memory-dir file, and vault-relative
        # resolution alone refused all three of its trials on the first full run.
        MEMORY = pathlib.Path.home() / ".claude/projects/-Users-mohan-n-swamy-code-workshop/memory"
        src = q if q.is_absolute() else next(
            (b / q for b in (vault, SPEC, MEMORY, MEMORY.parent) if (b / q).exists()), vault / q)
        dst = box / src.name
        if src.is_dir():
            shutil.copytree(src, dst, dirs_exist_ok=True)
        elif src.is_file():
            shutil.copy2(src, dst)
        else:
            # A job whose source document is absent measures nothing, and it will
            # still score: b2-read-doc-answer pointed at a path that does not exist
            # and returned a P0 PASS in two consecutive runs, answering from the
            # model rather than from the document it was supposed to read.
            raise Refused(f"{fixture['id']}: attachment not found: {src}")
        out.append(f"- {dst}")
    return "\n".join(out)


def scratch_cwd(run_id: str) -> str:
    """Where a trial is allowed to WRITE. The jobs are agentic and they do write:
    b3-write-test put a real pytest file into the router repo, and both b4 reviews
    wrote their findings to disk instead of returning them. With the vault as cwd a
    trial can overwrite real work, and a benchmark that mutates what it measures is
    not a measurement. Reads still reach the vault -- attachments go in as absolute
    paths -- so the job stays real while its side effects stay contained."""
    d = pathlib.Path(tempfile.gettempdir()) / f"bench-{run_id}"
    d.mkdir(parents=True, exist_ok=True)
    return str(d)


def build_prompt(fixture: dict, scratch: str) -> str:
    body = fixture["input"]["prompt"]
    att = _attachment_text(fixture, scratch)
    return f"{body}\n\nFiles:\n{att}" if att else body


async def run_role(fixture: dict, role: str, cwd: str) -> dict:
    """One trial through the router, today's shards, unmodified."""
    from mcp_brain_router.server import _delegate_role_impl
    t0 = time.perf_counter()
    r = await _delegate_role_impl(
        role=role, prompt=build_prompt(fixture, cwd),
        orchestrator="claude", mode="agentic", cwd=cwd,
    )
    answer = (r.get("answer") or "").strip()
    # memory rig_brain_router_simple_lane_dead_on_glm: the lane returned rc 0 with
    # answer=null after 190s. An empty answer is a FAILED trial, never a cheap success.
    ok = bool(answer) and not r.get("error") and not r.get("exhausted")
    return {
        "ok": ok, "answer": answer, "backend": r.get("backend"), "model": r.get("model"),
        "tokens_in": r.get("tokens_in"), "tokens_out": r.get("tokens_out"),
        "cache_read_input_tokens": r.get("cache_read_input_tokens"),
        "usage_source": r.get("usage_source"), "cost_usd": r.get("cost_usd"),
        "elapsed_ms": r.get("elapsed_ms") or round((time.perf_counter() - t0) * 1000),
        "failure_kind": r.get("failure_kind"), "fell_back": bool(r.get("fell_back")),
    }


def run_native(fixture: dict, cwd: str) -> dict:
    """A job the rig does NOT route today. Measured the same way, through the
    Claude CLI's own JSON envelope, which carries total_cost_usd directly (C16).
    Recording this as a role would flatter the after-number (must-not #2)."""
    t0 = time.perf_counter()
    try:
        prompt = build_prompt(fixture, cwd)   # may raise Refused: that is a STOP, see below
        from mcp_brain_router.procgroup import run as run_provider
        p = run_provider(
            ["claude", "-p", prompt, "--output-format", "json"],
            capture_output=True, text=True, cwd=cwd, timeout=900,
        )
        d = json.loads(p.stdout) if p.returncode == 0 else {}
    except Refused:
        raise   # a missing attachment stops the run; it must never become a scored-null row
    except Exception as e:
        return {"ok": False, "answer": "", "backend": "native", "model": None,
                "cost_usd": None, "usage_source": None, "tokens_in": None,
                "tokens_out": None, "cache_read_input_tokens": None,
                "elapsed_ms": round((time.perf_counter() - t0) * 1000),
                "failure_kind": type(e).__name__, "fell_back": False}
    u = d.get("usage") or {}
    answer = (d.get("result") or "").strip()
    return {
        "ok": bool(answer), "answer": answer, "backend": "native",
        "model": d.get("model") or "claude-cli",
        "tokens_in": u.get("input_tokens"), "tokens_out": u.get("output_tokens"),
        "cache_read_input_tokens": u.get("cache_read_input_tokens"),
        "usage_source": "cli-json" if u else None,
        "cost_usd": d.get("total_cost_usd"),
        "elapsed_ms": d.get("duration_ms") or round((time.perf_counter() - t0) * 1000),
        "failure_kind": None, "fell_back": False,
    }


def card_dispatch(card: dict) -> tuple[str, str]:
    """How a card reaches its EXACT model in agentic mode.

    route() only lands on a backend the caller can name through a complexity
    tier: zhipu -> glm via CODE, openai -> codex via ADVERSARIAL. Every other
    agentic provider (xai, moonshot, anthropic) has no tier of its own, so the
    call goes to router._route_agentic directly with the backend the tier map
    can never produce. NEVER route these by role: while routing_mode is legacy
    a role resolves through [roles] and would test today's shard, not the card.
    """
    p = card["provider"]
    if p == "zhipu":
        return ("route:code->glm", "zhipu")
    if p == "openai":
        return ("route:adversarial->codex", "openai")
    return {"xai": ("direct:grok", "xai"),
            "moonshot": ("direct:kimi", "moonshot"),
            "anthropic": ("direct:anthropic-cli", "anthropic")}[p]


async def dispatch_card(card: dict, prompt: str, cwd: str):
    """Send one prompt to the EXACT card. A card is (model, effort), not a model
    id: gpt-6-1-sol-xhigh is the gpt-6.1-sol model at effort xhigh. The
    2026-09-05 seed passed the SLUG as the model name and every effort-variant
    card died in 4s with "model is not supported". Base effort is the CLI
    default (None)."""
    from mcp_brain_router import router
    from mcp_brain_router.config import Config
    model = router_model_for(card.get("model") or card["slug"])
    effort = card_effort(card)
    route_desc, _ = card_dispatch(card)
    cfg = Config.load()
    if route_desc == "route:code->glm":
        return await router.route(router.Complexity.CODE, prompt, model_override=model,
                                  config=cfg, mode="agentic", cwd=cwd, effort=effort)
    if route_desc == "route:adversarial->codex":
        return await router.route(router.Complexity.ADVERSARIAL, prompt,
                                  model_override=model, config=cfg, mode="agentic",
                                  cwd=cwd, effort=effort)
    if route_desc == "direct:grok":
        return await router._route_agentic("grok", prompt, model, cfg, cwd, effort=effort)
    if route_desc == "direct:kimi":
        return await router._route_agentic("kimi", prompt, model, cfg, cwd, effort=effort)
    return await router._route_agentic("anthropic-cli", prompt, model, cfg, cwd,
                                       effort=effort)


PROBE_PROMPT = "Reply with the single word PONG and nothing else."


async def probe_card(card: dict, cwd: str) -> dict:
    """One tiny call: does this provider's CLI accept this model id at all?
    Records the verdict only; never a measurement (a PONG says nothing about
    capability or cost)."""
    t0 = time.perf_counter()
    try:
        r = await dispatch_card(card, PROBE_PROMPT, cwd)
        ok = bool((r.content or "").strip()) and not r.exhausted
        err = None if ok else (r.failure_kind or "empty answer")
    except Exception as e:
        ok, err = False, f"{type(e).__name__}: {str(e)[:300]}"
    return {"ok": ok, "error": err, "probed_with": card["slug"],
            "probed_at": datetime.now(timezone.utc).isoformat(),
            "elapsed_ms": round((time.perf_counter() - t0) * 1000)}


async def run_card_trial(card: dict, fixture: dict, cwd: str) -> dict:
    """One trial against the EXACT card. Same result shape as run_role so the
    scoring and aggregation below cannot tell the two apart."""
    model = router_model_for(card.get("model") or card["slug"])
    effort = card_effort(card)
    prompt = build_prompt(fixture, cwd)
    t0 = time.perf_counter()
    try:
        r = await dispatch_card(card, prompt, cwd)
    except Exception as e:
        # Credential/availability errors and harness crashes are FAILED trials,
        # never cheap successes -- same rule as an empty answer in run_role.
        # The message is kept: three cards failed 0/3 in the first seed and the
        # cause had to be reproduced by hand because only the type was stored.
        return {"ok": False, "answer": "", "backend": None, "model": model,
                "effort": effort,
                "tokens_in": None, "tokens_out": None,
                "cache_read_input_tokens": None, "usage_source": None,
                "cost_usd": None,
                "elapsed_ms": round((time.perf_counter() - t0) * 1000),
                "failure_kind": type(e).__name__, "error": str(e)[:300],
                "fell_back": False}
    answer = (r.content or "").strip()
    ok = bool(answer) and not r.exhausted
    u = r.usage or {}
    return {
        "ok": ok, "answer": answer, "backend": r.backend, "model": r.model,
        "tokens_in": u.get("input_tokens"), "tokens_out": u.get("output_tokens"),
        "cache_read_input_tokens": u.get("cache_read_input_tokens"),
        "usage_source": u.get("source", "api") if u else None,
        "cost_usd": u.get("cost_usd"),
        "elapsed_ms": round((time.perf_counter() - t0) * 1000),
        "failure_kind": r.failure_kind, "fell_back": False,
    }


# ---------------------------------------------------------------- scoring

def mechanically_scorable(fixture: dict) -> bool:
    """Mechanical scoring is legal ONLY where the reference is a list of strings and
    the acceptance items are set relations. b1 is that shape. The other reference
    fixtures carry PROSE checks -- "answers NO", "names the RTK proxy as the cause",
    "does not name a caller as the definition" -- which a subset test cannot evaluate.
    Scoring those mechanically would produce a number with nothing behind it, which is
    the thing must-not #9 exists to prevent, so they go to the judge instead."""
    return (fixture["scoring"] == "reference"
            and isinstance(fixture.get("reference", {}).get("answer"), list))


def score_reference(fixture: dict, answer: str) -> list[dict]:
    """Set comparison. Guarded by mechanically_scorable() -- never called otherwise."""
    ref = fixture["reference"]["answer"]
    want = [str(x).strip().lower() for x in (ref if isinstance(ref, list) else [ref])]
    got = [l.strip().lower() for l in answer.splitlines() if l.strip()]
    got_set, want_set = set(got), set(want)
    out = []
    for item in fixture["acceptance"]:
        cid = item["id"]
        if cid == "a1":
            passed = want_set.issubset(got_set)
        elif cid == "a2":
            passed = not (got_set - want_set)
        else:
            passed = got == sorted(set(got)) and len(got) == len(set(got))
        out.append({"id": cid, "p0": bool(item["p0"]), "check": item["check"],
                    "passed": bool(passed), "scored_by": "mechanical"})
    return out


async def score_rubric(fixture: dict, answer: str, cwd: str) -> list[dict]:
    """B3-B5: judged against the acceptance items, never against the reference text.
    A separate call, so its cost is never mixed into the job's cost."""
    from mcp_brain_router.server import _delegate_role_impl
    items = [{"id": a["id"], "check": a["check"]} for a in fixture["acceptance"]]
    prompt = (
        "Score an answer against binary acceptance items. Judge ONLY against the items.\n"
        "Do not reward resemblance to any particular style or author.\n\n"
        f"TASK GIVEN:\n{fixture['input']['prompt']}\n\n"
        f"ANSWER TO SCORE:\n{answer}\n\n"
        f"ACCEPTANCE ITEMS:\n{json.dumps(items, indent=2)}\n\n"
        'Reply with JSON only: {"results":[{"id":"a1","passed":true,"why":"..."}]}'
    )
    r = await _delegate_role_impl(role="adversary", prompt=prompt,
                                 orchestrator="claude", mode="agentic", cwd=cwd)
    raw = (r.get("answer") or "").strip()
    _JUDGE_SPEND.append({"backend": r.get("backend"), "cost_usd": r.get("cost_usd"),
                         "tokens_in": r.get("tokens_in")})
    verdicts = {}
    try:
        start, end = raw.find("{"), raw.rfind("}")
        for v in json.loads(raw[start:end + 1])["results"]:
            verdicts[v["id"]] = v
    except Exception:
        verdicts = {}
    out = []
    for item in fixture["acceptance"]:
        v = verdicts.get(item["id"])
        out.append({"id": item["id"], "p0": bool(item["p0"]), "check": item["check"],
                    # An unparseable judge is NOT a pass. It is an unscored item, and
                    # SC15 makes an unscored run unrankable rather than optimistic.
                    "passed": (None if v is None else bool(v.get("passed"))),
                    "why": (v or {}).get("why"),
                    "scored_by": f"judge:{r.get('backend')}"})
    return out


# ---------------------------------------------------------------- plan + run

def plan(fixtures: list[dict], routing: dict) -> dict:
    rows = []
    job_calls = judge_calls = 0
    for f in fixtures:
        route = routing["jobs"][f["id"]]["route"]
        jc = TRIALS
        kc = 0 if mechanically_scorable(f) else TRIALS
        job_calls += jc
        judge_calls += kc
        rows.append({"id": f["id"], "band": f["band"], "size_class": f["size_class"],
                     "scoring": f["scoring"],
                     "scored_by": "mechanical" if mechanically_scorable(f) else "judge",
                     "route": route,
                     "job_calls": jc, "judge_calls": kc,
                     "why": routing["jobs"][f["id"]]["why"]})
    return {"rows": rows, "job_calls": job_calls, "judge_calls": judge_calls,
            "total_calls": job_calls + judge_calls}


# The router and the deck name the same providers differently: the router's Provider
# enum says kimi/codex, while cards.json and headroom.json say moonshot/openai. C03 is
# unaffected (it looks up Card.provider against headroom, and both say moonshot), but
# anything crossing the two namespaces must translate or it silently reads nothing --
# which is how kimi at 68% first displayed here as "n/a". C04 owns the real fix.
ROUTER_TO_DECK = {"kimi": "moonshot", "codex": "openai"}


def first_candidate_load(p: dict) -> dict[str, int]:
    """Which provider absorbs each planned call, per the router's OWN resolution.
    resolve_role touches no backend, so this is free. Falls back to naming the role
    rather than guessing a provider if the config cannot be read."""
    from mcp_brain_router.config import Config
    from mcp_brain_router.router import Role, resolve_role
    try:
        cfg = Config.load()
    except Exception:
        cfg = None
    load: dict[str, int] = {}

    def first(role_name: str) -> str:
        if cfg is None:
            return f"?{role_name}"
        try:
            a = resolve_role(Role(role_name), "claude", cfg, mode="agentic")
            v = getattr(a.provider, "value", str(a.provider))
            return ROUTER_TO_DECK.get(v, v)
        except Exception:
            return f"?{role_name}"

    for r in p["rows"]:
        if r["job_calls"]:
            key = "native (claude -p)" if r["route"] == "native" else first(r["route"])
            load[key] = load.get(key, 0) + r["job_calls"]
        if r["judge_calls"]:
            key = first("adversary")
            load[key] = load.get(key, 0) + r["judge_calls"]
    return load


def print_plan(p: dict, fixtures: list[dict], routing: dict) -> None:
    print("\nPLANNED RUN — nothing has been spent.\n")
    print(f"{'job':24} {'band':5} {'size':6} {'scoring':9} {'scored by':10} {'route':7} {'calls':>5}")
    print("-" * 77)
    for r in p["rows"]:
        print(f"{r['id']:24} {r['band']:5} {r['size_class']:6} {r['scoring']:9} "
              f"{r['scored_by']:10} {r['route']:7} {r['job_calls'] + r['judge_calls']:>5}")
    print("-" * 77)
    print(f"{'job calls (n=3 each)':<52}{p['job_calls']:>6}")
    print(f"{'judge calls (every non-mechanical job, n=3 each)':<52}{p['judge_calls']:>6}")
    print(f"{'TOTAL PROVIDER CALLS':<52}{p['total_calls']:>6}\n")
    print("Routing today — must-not #2, review this against ~/.agents/skills/delegate/SKILL.md:")
    for r in p["rows"]:
        print(f"  {r['id']:24} -> {r['route']:7}  {r['why']}")
    # must-not #10: an exhaustion mid-run changes which shard answers, so the "before"
    # stops being today's routing. Printing headroom does not surface that -- what
    # matters is WHICH provider absorbs the calls, resolved by the router's own
    # skip-self logic (resolve_role calls no backend, so this spends nothing).
    h = read_headroom()
    load = first_candidate_load(p)
    print("\nWhere these calls actually land, and the quota they land on:")
    provs = h.get("providers") or {}
    for prov, n in sorted(load.items(), key=lambda kv: -kv[1]):
        uw = (provs.get(prov) or {}).get("used_week")
        shown = "n/a" if uw is None else f"{uw:.0%}"
        warn = "  <-- HIGH" if isinstance(uw, (int, float)) and uw >= 0.60 else ""
        print(f"  {prov:10} first-candidate for {n:>3} of {p['total_calls']} calls"
              f"   used_week={shown}{warn}")
    print("\nFull headroom:")
    for prov, v in provs.items():
        uw = v.get("used_week")
        print(f"  {prov:10} used_week={'n/a' if uw is None else f'{uw:.0%}'}")
    print(f"\nfixture-set hash: {fixture_set_hash(fixtures)}")
    print(f"reviewed_by: {routing.get('reviewed_by')!r}")
    print("\nNothing was spent. To run for real: python3 bin/run-bench.py --baseline\n")


REMEASURE = False  # --remeasure: ignore measured cells (monthly full re-measure)


def measured_cells(fixtures: list[dict]) -> set[tuple]:
    """Cells in results.json already holding 3 ok trials for THIS fixture set.
    A seed re-run (after a harness fix, or with a widened contender set) skips
    them; rows from another fixture set never count. --remeasure ignores them
    so a scheduled run catches drift instead of confirming last month."""
    if REMEASURE or not RESULTS.exists():
        return set()
    try:
        doc = json.loads(RESULTS.read_text())
    except Exception:
        return set()
    if doc.get("meta", {}).get("fixture_set_hash") != fixture_set_hash(fixtures):
        return set()
    return {_seed_row_key(r) for r in doc.get("results") or []
            if "card" in r and "id" in r and (r.get("trials_ok") or 0) >= TRIALS}


def plan_seed(fixtures: list[dict], sets: list[dict]) -> dict:
    """Call plan for the week-0 seed: every (card, band) runs that band's frozen
    fixtures × TRIALS, with a judge call for every non-mechanical fixture.
    Cells already measured (3 ok trials in results.json) are listed with zero
    calls so the plan shows what it skips."""
    by_band: dict[str, list[dict]] = {}
    for f in fixtures:
        by_band.setdefault(f["band"], []).append(f)
    done = measured_cells(fixtures)
    rows = []
    job_calls = judge_calls = skipped = 0
    for s in sets:
        band_fx = by_band.get(s["band"], [])
        for c in s["contenders"]:
            for f in band_fx:
                cell_done = (c["slug"], f["band"], f["size_class"], f["id"]) in done
                skipped += cell_done
                jc = 0 if cell_done else TRIALS
                kc = 0 if (cell_done or mechanically_scorable(f)) else TRIALS
                job_calls += jc
                judge_calls += kc
                route_desc, prov = card_dispatch(c)
                rows.append({
                    "card": c["slug"], "provider": prov, "band": f["band"],
                    "id": f["id"], "size_class": f["size_class"],
                    "scoring": f["scoring"],
                    "scored_by": "mechanical" if mechanically_scorable(f) else "judge",
                    "route": route_desc, "price_blended": c["price_blended"],
                    "capability": c["capability"],
                    "job_calls": jc, "judge_calls": kc, "skip": cell_done,
                })
    return {"rows": rows, "job_calls": job_calls, "judge_calls": judge_calls,
            "total_calls": job_calls + judge_calls, "skipped_cells": skipped}


def seed_plan_hash(fixtures: list[dict], sets: list[dict]) -> str:
    """Approval is of an exact plan. Must-not #11: --dry-run and the spend are
    separate invocations, and the spend must not start on a plan the human did
    not see. A run of --seed-round with no --approve, or with a hash from a
    previous plan, refuses. Found the hard way: the first version had no gate at
    all and a test launch was live for three seconds before it was killed."""
    blob = json.dumps({
        # The WHOLE fixture, not id+prompt: an acceptance-item edit changes what a
        # trial is scored against, and approval is of the exact plan (refuter #1).
        "fixtures": hashlib.sha256(json.dumps(fixtures, sort_keys=True).encode()).hexdigest(),
        "contenders": [[st["band"], sorted(c["slug"] for c in st["contenders"])] for st in sets],
        "trials": TRIALS,
        # A re-measure spends on every cell, a plain run only on unmeasured ones:
        # two different spends, two different hashes.
        "remeasure": REMEASURE,
    }, sort_keys=True).encode()
    return hashlib.sha256(blob).hexdigest()[:12]


def seed_provider_load(p: dict) -> dict[str, int]:
    """Exact-card job calls land on the card's own provider; judge calls still go
    through the adversary role's first candidate (same as baseline)."""
    from mcp_brain_router.config import Config
    from mcp_brain_router.router import Role, resolve_role
    try:
        cfg = Config.load()
    except Exception:
        cfg = None
    load: dict[str, int] = {}

    def adversary_first() -> str:
        if cfg is None:
            return "?adversary"
        try:
            a = resolve_role(Role("adversary"), "claude", cfg, mode="agentic")
            v = getattr(a.provider, "value", str(a.provider))
            return ROUTER_TO_DECK.get(v, v)
        except Exception:
            return "?adversary"

    for r in p["rows"]:
        if r["job_calls"]:
            load[r["provider"]] = load.get(r["provider"], 0) + r["job_calls"]
        if r["judge_calls"]:
            key = adversary_first()
            load[key] = load.get(key, 0) + r["judge_calls"]
    return load


def print_seed_plan(p: dict, sets: list[dict], fixtures: list[dict]) -> None:
    print("\nSEED ROUND (R26 week 0) — nothing has been spent.\n")
    print("Contender set per band (leftmost by price_blended + within 2x):\n")
    for s in sets:
        print(f"  {s['band']}  floor={s['floor']}  contenders={len(s['contenders'])}")
        print(f"    {'card':40} {'provider':10} {'price':>8} {'capability':>10}")
        for c in s["contenders"]:
            print(f"    {c['slug']:40} {c['provider']:10} "
                  f"{c['price_blended']:8.4f} {c['capability']:10.2f}")
        # Exclusions printed, never silent — a missing provider and a broken one
        # look identical otherwise (R15 / AGENTIC_PROVIDERS).
        if s["excluded"]:
            bits = ", ".join(f"{prov}={n}" for prov, n in sorted(s["excluded"].items()))
            print(f"    excluded (no agentic adapter): {bits}")
        else:
            print("    excluded (no agentic adapter): (none)")
        print(f"    unreachable (CLI refuses the model id): "
              f"{', '.join(s.get('unreachable') or []) or '(none)'}")
        print()
    # Aggregate exclusion counts across bands for the one-line summary.
    all_excl: Counter = Counter()
    for s in sets:
        all_excl.update(s["excluded"])
    if all_excl:
        print("Excluded providers (eligible-by-floor but not in AGENTIC_PROVIDERS), "
              "summed across bands:")
        for prov, n in sorted(all_excl.items(), key=lambda kv: -kv[1]):
            print(f"  {prov}: {n}")
        print()

    print("Exact call plan (each row = one fixture × n=3 on one exact card):")
    print(f"{'card':40} {'band':5} {'job':24} {'route':28} {'calls':>5}")
    print("-" * 110)
    for r in p["rows"]:
        print(f"{r['card']:40} {r['band']:5} {r['id']:24} {r['route']:28} "
              f"{r['job_calls'] + r['judge_calls']:>5}"
              f"{'  (measured, skipped)' if r.get('skip') else ''}")
    print("-" * 110)
    print(f"{'cells already measured in results.json (skipped)':<72}"
          f"{p.get('skipped_cells', 0):>6}")
    print(f"{'job calls (sum over (card,band) of fixtures_in_band × 3)':<72}"
          f"{p['job_calls']:>6}")
    print(f"{'judge calls (non-mechanical fixtures × 3 per (card,band))':<72}"
          f"{p['judge_calls']:>6}")
    print(f"{'TOTAL PROVIDER CALLS':<72}{p['total_calls']:>6}\n")

    h = read_headroom()
    load = seed_provider_load(p)
    print("Where these calls actually land, and the quota they land on:")
    provs = h.get("providers") or {}
    for prov, n in sorted(load.items(), key=lambda kv: -kv[1]):
        uw = (provs.get(prov) or {}).get("used_week")
        shown = "n/a" if uw is None else f"{uw:.0%}"
        warn = "  <-- HIGH" if isinstance(uw, (int, float)) and uw >= 0.60 else ""
        print(f"  {prov:10} first-candidate for {n:>3} of {p['total_calls']} calls"
              f"   used_week={shown}{warn}")
    print("\nFull headroom:")
    for prov, v in provs.items():
        uw = v.get("used_week")
        print(f"  {prov:10} used_week={'n/a' if uw is None else f'{uw:.0%}'}")
    print(f"\nfixture-set hash: {fixture_set_hash(fixtures)}")
    print("\nNothing was spent.")


def _seed_row_key(row: dict) -> tuple:
    """Merge identity for results.json. R30's cell is (card, band, size_class);
    a band can hold more than one fixture of the same size_class, so fixture id
    is part of the key or a re-run would silently drop a sibling fixture's row."""
    return (row["card"], row["band"], row["size_class"], row["id"])


def _score_trials(fixture: dict, trials: list[dict]) -> dict:
    """Same aggregation execute() uses — shared so seed and baseline cannot drift."""
    costs = [t["cost_usd"] for t in trials if t["ok"] and isinstance(t["cost_usd"], (int, float))]
    secs = [t["elapsed_ms"] for t in trials if isinstance(t["elapsed_ms"], (int, float))]
    scored = [t["acceptance"] for t in trials if t["acceptance"]]
    p0 = None
    if scored:
        p0 = all(a["passed"] is True for tr in scored for a in tr if a["p0"])
    return {
        "backend": next((t["backend"] for t in trials if t["ok"]), None),
        "backends_all": sorted({t["backend"] for t in trials if t["ok"]}),
        "mixed_backends": len({t["backend"] for t in trials if t["ok"]}) > 1,
        "model": next((t["model"] for t in trials if t["ok"]), None),
        "total_cost_usd": statistics.median(costs) if costs else None,
        "cost_basis": "measured" if costs else "unmeasured",
        "cost_spread_usd": (max(costs) - min(costs)) if len(costs) > 1 else None,
        "wall_clock_seconds": round(statistics.median(secs) / 1000, 1) if secs else None,
        "trials": trials, "trials_ok": sum(1 for t in trials if t["ok"]),
        "acceptance": ([{"id": a["id"], "p0": a["p0"], "check": a["check"],
                         "passed_trials": sum(1 for tr in scored for b in tr
                                              if b["id"] == a["id"] and b["passed"] is True),
                         "of_trials": len(scored),
                         "scored_by": a["scored_by"]}
                        for a in scored[0]] if scored else None),
        "p0_pass": p0,
    }


async def execute_seed(fixtures: list[dict], sets: list[dict], p: dict,
                       run_id: str) -> int:
    """Measure every contender on every frozen fixture in its band; merge into
    results.json keyed by (card, band, size_class, id). Flush after each
    (card, band) so a mid-run crash keeps money already spent (must-not #3)."""
    by_band: dict[str, list[dict]] = {}
    for f in fixtures:
        by_band.setdefault(f["band"], []).append(f)

    prior: list[dict] = []
    if RESULTS.exists():
        try:
            prior = list(json.loads(RESULTS.read_text()).get("results") or [])
        except Exception as e:
            raise Refused(f"results.json unreadable ({e}); refusing to clobber it.")

    # Planned cells = one row per (card, fixture) this run will write; cells
    # already holding 3 ok trials for this fixture set are kept, not re-run.
    done = measured_cells(fixtures)
    planned = sum(1 for s in sets for c in s["contenders"] for f in by_band.get(s["band"], [])
                  if (c["slug"], f["band"], f["size_class"], f["id"]) not in done)
    meta = {
        "mode": "seed-round", "run_id": run_id,
        "started_at": datetime.now(timezone.utc).isoformat(),
        "router_head": git_head(), "fixture_set_hash": fixture_set_hash(fixtures),
        "trials_per_cell": TRIALS, "planned": planned,
        "scratch_cwd": scratch_cwd(run_id),
        "planned_calls": p["total_calls"], "skipped_cells": len(done),
        "headroom_at_start": read_headroom(),
        "complete": False,
    }
    this_run: list[dict] = []

    def flush(complete: bool) -> None:
        meta["complete"] = complete
        # complete says every planned row is present; it says nothing about scoring.
        # SC15's assertion is acceptance==null count 0 -- surface that count so a
        # finished run with unscored rows cannot read as clean (refuter #4).
        meta["judge_calls_spend"] = {
            "calls": len(_JUDGE_SPEND),
            "measured_usd": sum(x["cost_usd"] for x in _JUDGE_SPEND
                                if isinstance(x["cost_usd"], (int, float))),
            "unmeasured_calls": sum(1 for x in _JUDGE_SPEND if x["cost_usd"] is None),
            "note": "scoring spend, never folded into any job's cost",
        }
        meta["finished_at"] = datetime.now(timezone.utc).isoformat()
        meta["headroom_at_end"] = read_headroom()
        by_key = {_seed_row_key(r): r for r in prior if "card" in r and "id" in r}
        # Prior rows lacking card/id (should not exist in results.json) keep their
        # place under a synthetic key so a merge never drops them silently.
        kept = [r for r in prior if "card" not in r or "id" not in r]
        for r in this_run:
            by_key[_seed_row_key(r)] = r
        merged = kept + list(by_key.values())
        meta["unscored_rows"] = sum(1 for r in merged if r.get("acceptance") is None)
        RESULTS.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=str(RESULTS.parent), prefix=".bench.")
        with os.fdopen(fd, "w") as fh:
            json.dump({"meta": meta, "results": merged}, fh, indent=2)
            fh.write("\n")
        os.replace(tmp, RESULTS)

    for s in sets:
        band_fx = by_band.get(s["band"], [])
        for c in s["contenders"]:
            route_desc, _ = card_dispatch(c)
            for f in band_fx:
                if (c["slug"], f["band"], f["size_class"], f["id"]) in done:
                    print(f"  {c['slug']} {f['id']} already measured, skipped", flush=True)
                    continue
                trials = []
                for i in range(TRIALS):
                    print(f"  {c['slug']} {f['id']} trial {i + 1}/{TRIALS} "
                          f"via {route_desc} ...", flush=True)
                    box = scratch_cwd(run_id)
                    t = await run_card_trial(c, f, box)
                    if t["ok"]:
                        t["acceptance"] = (score_reference(f, t["answer"])
                                           if mechanically_scorable(f)
                                           else await score_rubric(f, t["answer"], box))
                    else:
                        t["acceptance"] = None
                    t.pop("answer", None)
                    trials.append(t)
                agg = _score_trials(f, trials)
                this_run.append({
                    "id": f["id"], "card": c["slug"], "band": f["band"],
                    "size_class": f["size_class"], "scoring": f["scoring"],
                    "rotating": f["rotating"], "route": route_desc,
                    **agg,
                })
            # Flush after every (card, band): complete is derived from this-run count.
            flush(complete=len(this_run) == meta["planned"])

    print(f"\nwrote {RESULTS}  complete={meta['complete']}  "
          f"rows_this_run={len(this_run)}  rows_total="
          f"{len(json.loads(RESULTS.read_text()).get('results') or [])}")
    return 0 if meta["complete"] else 1


async def execute(fixtures: list[dict], routing: dict, p: dict, cwd: str,
                  out_path: Path, run_id: str, prior: dict | None = None) -> int:
    # --resume: a run killed mid-way (the harness reclaimed memory at fixture 9 of
    # 12 on 2026-09-05) keeps its id and its flushed rows; only fixtures without
    # three ok trials run again. The fixture-set hash must match, because rows
    # from two fixture sets are not one baseline.
    done: dict[str, dict] = {}
    if prior:
        if prior["meta"].get("fixture_set_hash") != fixture_set_hash(fixtures):
            raise Refused("--resume: fixture set changed since the run started; not the same baseline")
        done = {r["id"]: r for r in prior["results"] if r.get("trials_ok") == 3}
        run_id = prior["meta"]["run_id"]
        print(f"resuming {run_id}: {len(done)} fixtures already flushed, {len(fixtures) - len(done)} to run")
    meta = {
        "mode": "baseline", "run_id": run_id,
        "started_at": datetime.now(timezone.utc).isoformat(),
        "router_head": git_head(), "fixture_set_hash": fixture_set_hash(fixtures),
        "trials_per_cell": TRIALS, "planned": len(fixtures),
        # `claude -p` has a smaller context and no conversation history, so a native
        # row is the honest measurable stand-in for in-session work -- not its cost.
        # Named here so nobody later reads these rows as the live session's spend.
        "native_proxy": "claude -p --output-format json",
        # Measured, not assumed: kimi is first candidate for worker AND simple but is
        # failing fast (process_error) as of this run, so calls advance to glm. That IS
        # today's routing and is recorded as such, not corrected for.
        "shard_note": "kimi first-candidate; failing process_error at run time",
        "scratch_cwd": scratch_cwd(run_id),
        "planned_calls": p["total_calls"],
        "headroom_at_start": read_headroom(),
        "routing_reviewed_by": routing.get("reviewed_by"),
        "resumed": bool(prior),
        "complete": False,
    }
    def flush(rows: list, complete: bool) -> None:
        """Persist after every fixture. Money already spent must survive a crash on the
        next row -- and a partial file that SAYS it is partial is exactly what must-not
        #3 asks for. Same atomic temp+replace; a reader never sees a half-written file."""
        meta["complete"] = complete
        # complete says every planned row is present; it says nothing about scoring.
        # SC15's assertion is acceptance==null count 0 -- surface that count so a
        # finished run with unscored rows cannot read as clean (refuter #4).
        meta["unscored_rows"] = sum(1 for r in rows if r.get("acceptance") is None)
        meta["judge_calls_spend"] = {
            "calls": len(_JUDGE_SPEND),
            "measured_usd": sum(x["cost_usd"] for x in _JUDGE_SPEND
                                if isinstance(x["cost_usd"], (int, float))),
            "unmeasured_calls": sum(1 for x in _JUDGE_SPEND if x["cost_usd"] is None),
            "note": "scoring spend, never folded into any job's cost",
        }
        meta["finished_at"] = datetime.now(timezone.utc).isoformat()
        meta["headroom_at_end"] = read_headroom()
        out_path.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=str(out_path.parent), prefix=".bench.")
        with os.fdopen(fd, "w") as fh:
            json.dump({"meta": meta, "results": rows}, fh, indent=2)
            fh.write("\n")
        os.replace(tmp, out_path)

    results = [done[f["id"]] for f in fixtures if f["id"] in done]
    for f in fixtures:
        if f["id"] in done:
            continue
        route = routing["jobs"][f["id"]]["route"]
        trials = []
        for i in range(TRIALS):
            print(f"  {f['id']} trial {i + 1}/{TRIALS} via {route} ...", flush=True)
            box = scratch_cwd(run_id)
            t = run_native(f, box) if route == "native" else await run_role(f, route, box)
            if t["ok"]:
                t["acceptance"] = (score_reference(f, t["answer"])
                                   if mechanically_scorable(f)
                                   else await score_rubric(f, t["answer"], box))
            else:
                t["acceptance"] = None
            t.pop("answer", None)  # keep the file about cost and score, not transcripts
            trials.append(t)

        costs = [t["cost_usd"] for t in trials if t["ok"] and isinstance(t["cost_usd"], (int, float))]
        secs = [t["elapsed_ms"] for t in trials if isinstance(t["elapsed_ms"], (int, float))]
        scored = [t["acceptance"] for t in trials if t["acceptance"]]
        p0 = None
        if scored:
            # A card that misses any P0 item is unrankable in that band regardless of
            # cost (R28). An unscored item is not a pass.
            p0 = all(a["passed"] is True for tr in scored for a in tr if a["p0"])
        results.append({
            "id": f["id"], "band": f["band"], "size_class": f["size_class"],
            "scoring": f["scoring"], "rotating": f["rotating"], "route": route,
            "backend": next((t["backend"] for t in trials if t["ok"]), None),
            # The median blends three trials. If the shard advances mid-row -- kimi is
            # currently failing fast, so a recovery would send some trials to kimi and
            # some to glm -- the median stops describing one provider. Recording every
            # backend touched makes that visible instead of hiding it behind the first.
            "backends_all": sorted({t["backend"] for t in trials if t["ok"]}),
            "mixed_backends": len({t["backend"] for t in trials if t["ok"]}) > 1,
            "model": next((t["model"] for t in trials if t["ok"]), None),
            # must-not #1: no estimate, ever. Unmeasurable is a state, not a gap to fill.
            "total_cost_usd": statistics.median(costs) if costs else None,
            "cost_basis": "measured" if costs else "unmeasured",
            "cost_spread_usd": (max(costs) - min(costs)) if len(costs) > 1 else None,
            "wall_clock_seconds": round(statistics.median(secs) / 1000, 1) if secs else None,
            "trials": trials, "trials_ok": sum(1 for t in trials if t["ok"]),
            # Per-item pass COUNT across trials, not trial 1's verdict. Storing the
            # first trial made the row contradict itself: b1 showed every item passed
            # beside p0_pass=False, because trial 2 had failed and only the median
            # verdict knew. A summary that disagrees with its own verdict is worse
            # than no summary.
            "acceptance": ([{"id": a["id"], "p0": a["p0"], "check": a["check"],
                             "passed_trials": sum(1 for tr in scored for b in tr
                                                  if b["id"] == a["id"] and b["passed"] is True),
                             "of_trials": len(scored),
                             "scored_by": a["scored_by"]}
                            for a in scored[0]] if scored else None),
            "p0_pass": p0,
        })
        # must-not #3: complete is derived from the data, never set by hand.
        flush(results, complete=len(results) == meta["planned"])

    print(f"\nwrote {out_path}  complete={meta['complete']}  rows={len(results)}")
    return 0 if meta["complete"] else 1


async def probe(by_id: dict, routing: dict, cwd: str, run_id: str) -> int:
    """One role call and one native call, scored the way the real run scores them."""
    picks = [("b1-list-wikilinks", "role"), ("b2-find-symbol", "native")]
    ok_all = True
    for jid, kind in picks:
        f = by_id[jid]
        route = routing["jobs"][jid]["route"]
        print(f"\n=== {jid}  route={route}  ({kind} path)")
        box = scratch_cwd(run_id)
        t = run_native(f, box) if route == "native" else await run_role(f, route, box)
        print(f"  ok={t['ok']} backend={t['backend']} model={t['model']}")
        print(f"  tokens_in={t['tokens_in']} tokens_out={t['tokens_out']} "
              f"cache_read={t['cache_read_input_tokens']}")
        print(f"  usage_source={t['usage_source']} cost_usd={t['cost_usd']} "
              f"elapsed_ms={t['elapsed_ms']}")
        if not t["ok"]:
            print(f"  FAILED: failure_kind={t['failure_kind']}")
            ok_all = False
            continue
        print(f"  answer[:200]: {t['answer'][:200]!r}")
        acc = (score_reference(f, t["answer"]) if mechanically_scorable(f)
               else await score_rubric(f, t["answer"], box))
        for a in acc:
            print(f"    {a['id']} p0={a['p0']} passed={a['passed']} "
                  f"via={a['scored_by']}  ({a['check']})")
        if any(a["passed"] is None for a in acc):
            print("  NOTE: an item came back unscored — the judge did not parse.")
            ok_all = False
        if t["cost_usd"] is None:
            print("  NOTE: no cost measured on this path.")
            ok_all = False
    print(f"\nprobe {run_id}: {'all paths returned measurable, scored results'
                              if ok_all else 'SOMETHING DID NOT WORK — see NOTE/FAILED above'}")
    print("Nothing was written. baseline.json untouched.")
    return 0 if ok_all else 1


def main() -> int:
    global REMEASURE, TRIALS
    ap = argparse.ArgumentParser(description="C07 benchmark harness")
    # --dry-run is a modifier: alone it prints the baseline plan (unchanged);
    # combined with --seed-round it prints the seed plan. --baseline/--probe
    # behaviour is otherwise untouched.
    ap.add_argument("--dry-run", action="store_true",
                    help="print the plan, spend nothing (alone = baseline plan; "
                         "with --seed-round = seed plan)")
    g = ap.add_mutually_exclusive_group(required=False)
    g.add_argument("--baseline", action="store_true",
                   help="run the frozen fixtures on TODAY's routing")
    g.add_argument("--probe", action="store_true",
                   help="2 calls: one role trial, one native trial. Writes nothing.")
    ap.add_argument("--resume", action="store_true",
                    help="--baseline only: keep the run in bench/baseline.json, skip fixtures "
                         "already flushed with 3 ok trials, run the rest.")
    ap.add_argument("--approve", default=None, metavar="PLAN_HASH",
                    help="required to SPEND on --seed-round: the plan hash printed by "
                         "--seed-round --dry-run. Any other value refuses.")
    g.add_argument("--seed-round", action="store_true",
                   help="R26 week-0: measure the contender set on exact cards, "
                        "merge into bench/results.json")
    g.add_argument("--probe-cards", action="store_true",
                   help="one PONG call per unprobed contender model id; records "
                        "bench/reachability.json. --dry-run lists them; spend needs "
                        "--approve <hash>.")
    ap.add_argument("--remeasure", action="store_true",
                    help="--seed-round: re-run cells already measured (drift check)")
    ap.add_argument("--trials", type=int, default=TRIALS,
                    help=f"trials per cell (R30 default {TRIALS}; Mohan 2026-09-05: week 0 "
                         "may run fewer to cap spend, the plan hash carries the number)")
    ap.add_argument("--cwd", default=os.environ.get("CODE_WORKSHOP") or str(Path.home() / "work" / "code-workshop"))
    args = ap.parse_args()
    REMEASURE = bool(args.remeasure)
    if args.trials < 1:
        ap.error("--trials must be >= 1")
    TRIALS = args.trials
    if not (args.dry_run or args.baseline or args.probe or args.seed_round or args.probe_cards):
        ap.error("one of --dry-run, --baseline, --probe, --seed-round is required")
    if args.probe and args.dry_run:
        ap.error("--probe already writes nothing; do not combine it with --dry-run")
    if args.baseline and args.dry_run:
        # Baseline dry-run is what bare --dry-run already does; refuse the combo
        # so the two invocations stay distinct (must-not #11).
        ap.error("use bare --dry-run for the baseline plan (not --baseline --dry-run)")

    try:
        # Frozen fixtures only: rotating jobs are not part of any delta or seed
        # series (must-not #4). Guards (B4/B5 similarity, missing reference, no
        # P0) fire here, before anything is spent.
        fixtures = load_fixtures(frozen_only=True)
    except Refused as e:
        print(f"REFUSED: {e}", file=sys.stderr)
        return 2

    if args.probe_cards:
        try:
            sets = contender_sets(require_probed=False)
        except Refused as e:
            print(f"REFUSED: {e}", file=sys.stderr)
            return 2
        todo = {}
        for st in sets:
            for c in st["contenders"]:
                if reach_key(c) in st["unprobed"]:
                    todo.setdefault(reach_key(c), c)
        h = "probe-" + hashlib.sha256(json.dumps(sorted(todo)).encode()).hexdigest()[:12]
        print(f"unprobed contender model ids: {len(todo)}")
        for k, c in sorted(todo.items()):
            print(f"  {k:40} via {card_dispatch(c)[0]}  (card {c['slug']})")
        if not todo:
            print("nothing to probe; contender set is fully probed.")
            return 0
        if args.dry_run:
            print(f"plan hash: {h}")
            print(f"To spend {len(todo)} tiny calls: python3 bin/run-bench.py --probe-cards --approve {h}")
            return 0
        if args.approve != h:
            print(f"REFUSED: --probe-cards spends {len(todo)} calls and needs --approve {h}. "
                  f"Got {args.approve!r}.", file=sys.stderr)
            return 2
        run_id = f"probe-{datetime.now(timezone.utc):%Y%m%dT%H%M%SZ}-{uuid.uuid4().hex[:6]}"
        os.environ["BRAIN_ROUTER_BENCH_RUN_ID"] = run_id  # must-not #8
        box = scratch_cwd(run_id)

        async def _probe_all():
            reach = load_reachability()
            for k, c in sorted(todo.items()):
                v = await probe_card(c, box)
                reach[k] = v
                save_reachability(reach)  # flush per id: a kill keeps what was learned
                print(f"  {k:40} {'ok' if v['ok'] else 'DEAD'}  {v['elapsed_ms']}ms  {v['error'] or ''}")
            return reach

        asyncio.run(_probe_all())
        # Excluding dead ids can widen the 2x window and pull in ids never probed.
        after = contender_sets(require_probed=False)
        left = sorted({k for st in after for k in st["unprobed"]})
        if left:
            print(f"\nwidened contender set has {len(left)} unprobed id(s): {left}\n"
                  f"run --probe-cards --dry-run again for the next approval.")
            return 1
        print(f"\nwrote {REACH}; contender set fully probed.")
        return 0

    if args.seed_round:
        try:
            sets = contender_sets()
        except Refused as e:
            print(f"REFUSED: {e}", file=sys.stderr)
            return 2
        p = plan_seed(fixtures, sets)
        h = seed_plan_hash(fixtures, sets)
        if args.dry_run:
            print_seed_plan(p, sets, fixtures)
            print(f"plan hash: {h}")
            print(f"To spend on EXACTLY this plan: python3 bin/run-bench.py --seed-round --approve {h}\n")
            return 0
        if args.approve != h:
            # must-not #11, mechanised: the spend cannot start on a plan nobody saw.
            print(f"REFUSED: --seed-round spends {p['total_calls']} provider calls and needs "
                  f"--approve {h} (the hash printed by --seed-round --dry-run). "
                  f"Got {args.approve!r}.", file=sys.stderr)
            return 2
        run_id = f"seed-{datetime.now(timezone.utc):%Y%m%dT%H%M%SZ}-{uuid.uuid4().hex[:6]}"
        os.environ["BRAIN_ROUTER_BENCH_RUN_ID"] = run_id  # must-not #8
        print(f"seed-round run {run_id} — {p['total_calls']} planned calls")
        return asyncio.run(execute_seed(fixtures, sets, p, run_id))

    # Baseline / probe / bare --dry-run need today's routing table.
    try:
        routing = load_routing(fixtures)
    except Refused as e:
        print(f"REFUSED: {e}", file=sys.stderr)
        return 2

    if args.probe:
        # The guards all exit at load, so run_role / run_native / score_* have never
        # executed. Two calls through the REAL functions, before committing 45 to a
        # path nobody has seen work. C16's own lesson: probe before wiring.
        run_id = f"probe-{datetime.now(timezone.utc):%Y%m%dT%H%M%SZ}"
        os.environ["BRAIN_ROUTER_BENCH_RUN_ID"] = run_id
        by_id = {f["id"]: f for f in fixtures}
        return asyncio.run(probe(by_id, routing, args.cwd, run_id))

    p = plan(fixtures, routing)
    if args.dry_run:
        print_plan(p, fixtures, routing)
        return 0

    if not routing.get("reviewed_by"):
        print("REFUSED: routing-today.json is unreviewed (reviewed_by is null).\n"
              "         Must-not #2 is HUMAN: no command settles whether these routes\n"
              "         are what the rig actually does today. Run --dry-run, review the\n"
              "         table, then set reviewed_by/reviewed_at.", file=sys.stderr)
        return 2

    out = SPEC / "bench" / "baseline.json"
    prior = None
    if args.resume:
        try:
            prior = json.loads(out.read_text())
        except Exception as e:
            print(f"REFUSED: --resume but no readable {out}: {e}", file=sys.stderr); return 2
        run_id = prior["meta"]["run_id"]
    else:
        run_id = f"bench-{datetime.now(timezone.utc):%Y%m%dT%H%M%SZ}-{uuid.uuid4().hex[:6]}"
    os.environ["BRAIN_ROUTER_BENCH_RUN_ID"] = run_id  # must-not #8
    print(f"baseline run {run_id} — {p['total_calls']} planned calls")
    try:
        return asyncio.run(execute(fixtures, routing, p, args.cwd, out, run_id, prior=prior))
    except Refused as e:
        print(f"REFUSED: {e}", file=sys.stderr); return 2


if __name__ == "__main__":
    from mcp_brain_router.procgroup import install_signal_cleanup
    install_signal_cleanup()
    sys.exit(main())

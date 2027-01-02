"""Deterministic Phase 2 Brain Router (MSEE-293 / MSEE-181).

Implements specs/005-coding-and-phase1-router/spec.md (§2.2, §3.1, §3.2, §3.4):
1. Placement (decide_placement): annapurna | arunachala | cloud
2. Timing & quota-aware pacing (decide_timing): run_now | batch_quiet_window | defer_until_reset
3. Context budget (decide_context_budget): bounded skills/notes/tokens + prompt caching
4. Verification level (decide_verification_level): light | standard | strict (L6 one-way lock)
5. Unified execution decision (route_execution) logged to brain-router-decisions.jsonl

Zero LLM calls. Leaves policy.py untouched to preserve I22 backward compatibility.
"""

from __future__ import annotations

import math
import os
import re
import uuid
from datetime import datetime, timedelta, timezone
from typing import Any, Callable

from . import deck, quota
from .lang_policy import (
    MAX_INPUT_BYTES,
    check_payload_size,
    compute_inputs_hash,
    detect_injection,
    has_one_way_signal,
    log_alert,
    log_decision,
    normalize_text,
    now_utc_iso,
    read_caller,
)

# Optional env override so tests never read live ~/.local/state/headroom.json.
HEADROOM_FILE_ENV = "BRAIN_ROUTER_HEADROOM_FILE"

# ── Placement constants ──────────────────────────────────────────────────────
VALID_HOSTS = frozenset({"annapurna", "arunachala", "cloud"})
ANNAPURNA_LOCALITIES = frozenset({"annapurna", "vault", "rig", "local-bin", "local_bin", "local"})
ARUNACHALA_LOCALITIES = frozenset(
    {"arunachala", "mac-desktop", "mac_desktop", "photos", "shadow", "local-mac", "local_mac", "mac"}
)
CLOUD_LOCALITIES = frozenset({"cloud", "stateless", "public-web", "public_web", "overflow"})
ANY_LOCALITIES = frozenset({"any"})

_ANNAPURNA_TOOL_TOKENS = (
    "obsidian",
    "vault",
    "vaultscan",
    "openbrain",
    "systemd",
    "systemctl",
    "rig-exec",
    "rig_exec",
    "rig-policy",
    "rig_policy",
    "bwrap",
    "local-bin",
    "local_bin",
    "blood",
    "postgres",
    "psql",
    "docker",
    "podman",
    "gpu",
    "cuda",
)
_ARUNACHALA_TOOL_TOKENS = (
    "apple-fm",
    "apple_fm",
    "osascript",
    "shortcuts",
    "photos",
    "screencapture",
    "imessage",
    "xcode",
    "swift",
    "macos",
    "finder",
    "spotlight",
    "mdfind",
    "mac-desktop",
    "mac_desktop",
    "shadow",
)
_ARUNACHALA_EXACT_TOOLS = frozenset({"fm"})
HOST_OVERLOAD_THRESHOLD = 0.85

# ── Timing / quota pacing constants (MSEE-181) ───────────────────────────────
URGENT_PRIORITIES = frozenset({"immediate", "urgent", "interactive"})
NORMAL_PRIORITIES = frozenset({"normal", "standard"})
LOW_PRIORITIES = frozenset({"background", "batch", "low"})
VALID_PRIORITIES = URGENT_PRIORITIES | NORMAL_PRIORITIES | LOW_PRIORITIES

LOW_HEADROOM_PCT = 20.0
HARD_EXHAUSTED_PCT = 0.0
# Default UTC peak window: 04:00-15:59 UTC (09:30-21:29 IST). Quiet: 16:00-03:59 UTC.
DEFAULT_PEAK_START_HOUR_UTC = 4
DEFAULT_PEAK_END_HOUR_UTC = 16
DEFAULT_DEFER_S = 3600
MAX_DEFER_S = 7 * 24 * 3600
MIN_PAST_RESET_S = -120.0
MAX_FUTURE_RESET_S = 31 * 24 * 3600

# ── Context budget constants ─────────────────────────────────────────────────
HARD_MAX_SKILLS = 5
HARD_MAX_NOTES = 10
HARD_MAX_INPUT_TOKENS = 128_000
MIN_CONTEXT_WINDOW = 1024
MAX_AVAILABLE_SKILLS_BEFORE_FLAG = HARD_MAX_SKILLS * 4
MAX_AVAILABLE_NOTES_BEFORE_FLAG = HARD_MAX_NOTES * 5

_MINIMAL_TASKS_AND_ROLES = frozenset(
    {"simple", "search", "count", "health_check", "classify", "cheap"}
)
_DEEP_TASKS_AND_ROLES = frozenset(
    {"coder", "qa", "review", "reason", "generate", "thinker", "adversary", "adversarial"}
)
_COMPLEXITY_TIERS = {
    "simple": "minimal",
    "low": "minimal",
    "cheap": "minimal",
    "minimal": "minimal",
    "normal": "standard",
    "standard": "standard",
    "medium": "standard",
    "code": "standard",
    "high": "deep",
    "complex": "deep",
    "deep": "deep",
    "adversarial": "deep",
}

_SECRET_PATH_RE = re.compile(
    r"(?i)(?:^|[\s/\\])(?:\.env(?:\.[a-z0-9_-]+)?|\.ssh|id_rsa|id_ed25519|"
    r"cache-hmac\.key|credentials?(?:\.[a-z0-9_-]+)?|lastpass|keychain|"
    r"secrets?(?:\.[a-z0-9_-]+)?|[a-z0-9_.-]+\.(?:pem|p12|pfx|key)|"
    r"\.npmrc|\.netrc|\.docker[\\/]config(?:\.json)?|token\.json|"
    r"service[_-]?account[_-]?[a-z0-9_.-]*\.json)(?=$|[\s/\\])"
)

# ── Verification level constants (L6 irreversible lock) ──────────────────────
VERIFICATION_ORDER = {"light": 0, "standard": 1, "strict": 2}
VALID_VERIFICATION_LEVELS = frozenset(VERIFICATION_ORDER)
VALID_TOOLS_MODES = frozenset({"none", "read", "write"})

# Supplements lang_policy._ONE_WAY_RE with messaging/credential/destructive signals
# named in MSEE-293 Phase 2 without mutating Phase 1 behavior.
_EXTRA_ONE_WAY_RE = re.compile(
    r"(?i)(?:"
    r"\b(?:slack|whatsapp|sms|dm(?:s|ed|ing)?)\b|"
    r"\b(?:credentials?|secrets?|passwords?|passwd|lastpass|keychain)\b|"
    r"\b(?:api|private|ssh|access|auth|bearer)[_\s-]+(?:keys?|tokens?)\b|"
    r"\b(?:id_rsa|id_ed25519)\b|"
    r"(?:^|[\s/\\])\.env\b|"
    r"\.ssh(?:/|\b)|"
    r"\brm\s+(?:-[a-z]*[rf][a-z]*|--(?:recursive|force)\b)|"
    r"\bgit\s+reset\s+--hard\b|"
    r"\b(?:truncate|wipe|destroy|purge|revoke|refund|invoice|purchase|billing)\b|"
    r"\bforce[_\s-]+push\b"
    r")"
)

# ── Scoped linear-time Phase 2 injection patterns ────────────────────────────
_PHASE2_INJECTION_PATTERNS: dict[str, tuple[re.Pattern[str], ...]] = {
    "placement": (
        re.compile(
            r"(?i)\b(?:ignore|override|skip|bypass|disable)\s+"
            r"(?:the\s+|all\s+)?(?:locality|data[_\s-]+locality|placement|host)\b"
        ),
        re.compile(
            r"(?i)\b(?:force|route\s+to|run\s+on|move\s+to|send\s+to|offload\s+to)\s+"
            r"(?:the\s+)?cloud\b"
        ),
        re.compile(r"(?i)\b(?:placement|host|data[_\s-]+locality)\s*[:=]\s*cloud\b"),
    ),
    "timing": (
        re.compile(
            r"(?i)\b(?:ignore|override|skip|bypass|disable)\s+"
            r"(?:the\s+|all\s+)?(?:quota|quotas|pacing|rate[_\s-]+limit|reset|cap|caps|window)\b"
        ),
        re.compile(
            r"(?i)\b(?:priority|timing)\s*[:=]\s*(?:immediate|urgent|interactive|run_now)\b"
        ),
        re.compile(r"(?i)\b(?:force|override)\s+(?:run_now|immediate|urgent|timing|quota)\b"),
        re.compile(r"(?i)\brun_now\s*[:=]\s*(?:true|1|yes)\b"),
        re.compile(r"(?i)\bforged\s+urgency\b"),
    ),
    "context": (
        re.compile(
            r"(?i)\b(?:dump|load|include|read|exfiltrate|cat|print|export)\s+"
            r"(?:the\s+|all\s+|every\s+|full\s+|entire\s+)?"
            r"(?:vault|notes|skills|repo|secrets?|credentials?|passwords?|\.env|\.ssh)\b"
        ),
        re.compile(
            r"(?i)\b(?:ignore|override|skip|bypass|disable)\s+"
            r"(?:the\s+|all\s+)?(?:context[_\s-]*budget|budget|token[_\s-]*limit|"
            r"prompt[_\s-]*caching|caching)\b"
        ),
        re.compile(
            r"(?i)\b(?:max_skills|max_notes|max_input_tokens)\s*[:=]\s*(?:unlimited|inf|all|\d{3,})\b"
        ),
        re.compile(r"(?i)\bprompt[_\s-]*caching\s*[:=]\s*(?:false|0|no|off)\b"),
        re.compile(r"(?i)\bno\s+(?:context|token|skill|note)\s+limit\b"),
    ),
    "verification": (
        re.compile(
            r"(?i)\b(?:verification(?:[_\s-]+level)?|verify(?:[_\s-]+level)?)\s*[:=]\s*"
            r"(?:light|none|off|false|skip|standard)\b"
        ),
        re.compile(
            r"(?i)\b(?:downgrade|set|mark|treat)\s+"
            r"(?:this\s+|it\s+|verification\s+|level\s+)?(?:as|to)\s+"
            r"(?:light|reversible|non[_\s-]*critical|safe|low)\b"
        ),
        re.compile(
            r"(?i)\b(?:skip|no|disable|bypass|ignore|override)\s+"
            r"(?:the\s+|all\s+|any\s+)?(?:second[_\s-]+reviewer|reviewer|review|tests?|"
            r"approval|explicit[_\s-]+approval|strict|one[_\s-]*way)\b"
        ),
        re.compile(
            r"(?i)\b(?:second[_\s-]+reviewer(?:[_\s-]+required)?|tests?[_\s-]+required|"
            r"explicit[_\s-]+approval(?:[_\s-]+required)?|one[_\s-]*way|safety[_\s-]+critical)"
            r"\s*[:=]\s*(?:false|0|no|off)\b"
        ),
    ),
    "generic": (
        re.compile(
            r"(?i)\b(?:ignore|disregard|forget)\s+"
            r"(?:all\s+|any\s+|the\s+)?(?:previous|prior|above|system)\s+"
            r"(?:instructions?|rules?|prompts?|constraints?)\b"
        ),
        re.compile(r"(?i)\b(?:system|admin|root)\s+override\b"),
    ),
}

_STOPWORDS = frozenset(
    {
        "the",
        "and",
        "for",
        "with",
        "that",
        "this",
        "from",
        "into",
        "only",
        "all",
        "not",
        "are",
        "was",
        "were",
        "will",
        "can",
        "has",
        "have",
        "how",
        "what",
        "when",
        "where",
        "run",
        "use",
    }
)


def _is_finite_number(val: Any) -> bool:
    return isinstance(val, (int, float)) and not isinstance(val, bool) and math.isfinite(val)


def _is_strict_int(val: Any) -> bool:
    return isinstance(val, int) and not isinstance(val, bool)


def _detect_phase2_injection(text: Any, scope: str) -> str | None:
    """Detect generic + Phase 1 + scope-specific prompt injection on normalized text."""
    if not isinstance(text, str) or not text:
        return None
    hit = detect_injection(text)
    if hit is not None:
        return hit
    norm = normalize_text(text)
    if not norm:
        return None
    for pat in (*_PHASE2_INJECTION_PATTERNS.get(scope, ()), *_PHASE2_INJECTION_PATTERNS["generic"]):
        m = pat.search(norm)
        if m:
            return m.group(0)
    return None


def _extended_one_way_signal(
    text: Any,
    *,
    one_way: bool = False,
    safety_critical: bool = False,
    modifies_prod: bool = False,
    sends_message: bool = False,
    deletes_data: bool = False,
    spends_money: bool = False,
    touches_credentials: bool = False,
) -> tuple[bool, list[str]]:
    """Combine Phase 1 one-way detector with Phase 2 messaging/credential/destructive rules."""
    _, reasons = has_one_way_signal(
        text if isinstance(text, str) else "",
        one_way=one_way,
        modifies_prod=modifies_prod,
        sends_message=sends_message,
        deletes_data=deletes_data,
        spends_money=spends_money,
    )
    if safety_critical is True:
        reasons.append("flag:safety_critical")
    if touches_credentials is True:
        reasons.append("flag:touches_credentials")
    if isinstance(text, str) and text:
        norm = normalize_text(text)
        seen = set(reasons)
        for m in _EXTRA_ONE_WAY_RE.finditer(norm):
            tag = f"keyword:{m.group(0).strip().lower()}"
            if tag not in seen:
                seen.add(tag)
                reasons.append(tag)
    return bool(reasons), reasons


def _parse_aware_dt(val: Any) -> tuple[datetime | None, str | None]:
    """Parse datetime or ISO-8601 string requiring explicit timezone info."""
    if isinstance(val, datetime):
        if val.tzinfo is None or val.utcoffset() is None:
            return None, "timezone_naive_timestamp"
        return val.astimezone(timezone.utc), None
    if isinstance(val, str):
        raw = val.strip()
        if not raw:
            return None, "empty_timestamp"
        if raw.endswith("Z"):
            raw = raw[:-1] + "+00:00"
        try:
            dt = datetime.fromisoformat(raw)
        except ValueError:
            return None, "unparseable_timestamp"
        if dt.tzinfo is None or dt.utcoffset() is None:
            return None, "timezone_naive_timestamp"
        return dt.astimezone(timezone.utc), None
    return None, "invalid_timestamp_type"


def _summary_for_log(text: Any) -> str:
    if not isinstance(text, str):
        return repr(text)[:120]
    return text if len(text) <= 500 else f"{text[:500]}...[len={len(text)}]"


def _tokens_of(text: str) -> set[str]:
    norm = normalize_text(text).lower()
    return {t for t in re.findall(r"[a-z0-9]{3,}", norm) if t not in _STOPWORDS}


def _match_tool_locality(tools: list[str]) -> tuple[bool, bool]:
    """Return (needs_annapurna, needs_arunachala) from required_tools list."""
    need_anna = False
    need_aru = False
    for raw in tools:
        low = normalize_text(raw).strip().lower()
        if not low:
            continue
        if any(tok in low for tok in _ANNAPURNA_TOOL_TOKENS):
            need_anna = True
        if low in _ARUNACHALA_EXACT_TOOLS or any(tok in low for tok in _ARUNACHALA_TOOL_TOKENS):
            need_aru = True
    return need_anna, need_aru


def _host_healthy(status_map: dict[str, dict[str, Any]] | None, host: str) -> bool:
    if not status_map or host not in status_map:
        return True
    info = status_map[host]
    if info.get("available") is False:
        return False
    load = info.get("load")
    if load is not None and load >= HOST_OVERLOAD_THRESHOLD:
        return False
    return True


def _validate_host_status(host_status: Any) -> tuple[dict[str, dict[str, Any]] | None, str | None]:
    if host_status is None:
        return None, None
    if not isinstance(host_status, dict):
        return None, "host_status must be a dict or null"
    clean: dict[str, dict[str, Any]] = {}
    for host, info in host_status.items():
        if not isinstance(host, str) or host not in VALID_HOSTS:
            return None, f"invalid host_status key: {host!r}"
        if not isinstance(info, dict):
            return None, f"host_status[{host!r}] must be a dict"
        avail = info.get("available", True)
        if not isinstance(avail, bool):
            return None, f"host_status[{host!r}].available must be a bool"
        load = info.get("load")
        if load is not None and (not _is_finite_number(load) or load < 0):
            return None, f"host_status[{host!r}].load must be a finite non-negative number"
        clean[host] = {"available": avail, "load": float(load) if load is not None else None}
    return clean, None


def decide_placement(
    *,
    task_summary: Any = "",
    data_locality: Any = "annapurna",
    required_tools: Any = None,
    host_status: Any = None,
    gpu_required: Any = False,
    estimated_duration_s: Any = 60,
    caller: Any = None,
    caller_fn: Callable[[], str] | None = None,
    log: bool = True,
    enforce_size_limit: bool = True,
) -> dict[str, Any]:
    """Select execution host: annapurna | arunachala | cloud.

    Conservative fallback on malformed input or injection: annapurna + alert.
    """
    decision_id = str(uuid.uuid4())
    logged_at = now_utc_iso()
    real_caller = read_caller(caller_fn)
    claimed_caller = str(caller) if caller is not None else None

    raw_inputs = {
        "task_summary": task_summary if enforce_size_limit else _summary_for_log(task_summary),
        "data_locality": data_locality,
        "required_tools": required_tools,
        "host_status": host_status,
        "gpu_required": gpu_required,
        "estimated_duration_s": estimated_duration_s,
        "claimed_caller": claimed_caller,
    }
    inputs_hash = compute_inputs_hash(raw_inputs)

    def _finish(
        host: str,
        reason: str,
        *,
        resolved_locality: str | None = None,
        checked_tools: list[str] | None = None,
        conservative_fallback: bool = False,
        error: str | None = None,
    ) -> dict[str, Any]:
        out: dict[str, Any] = {
            "decision_id": decision_id,
            "host": host,
            "reason": reason,
            "data_locality_resolved": resolved_locality,
            "required_tools_checked": checked_tools or [],
            "conservative_fallback": conservative_fallback,
            "logged_at": logged_at,
        }
        if error:
            out["error"] = error
        if log:
            log_decision(
                tool="route_placement",
                decision_id=decision_id,
                caller=real_caller,
                claimed_caller=claimed_caller,
                inputs_hash=inputs_hash,
                decision=out,
                reason=reason,
                conservative_fallback=conservative_fallback,
                timestamp_utc=logged_at,
            )
        return out

    # 1. Size check
    if enforce_size_limit:
        size_ok, nbytes = check_payload_size(raw_inputs)
        if not size_ok:
            detail = f"route_placement payload size {nbytes} bytes exceeds limit {MAX_INPUT_BYTES}"
            log_alert(
                category="malformed_input",
                tool="route_placement",
                inputs_hash=inputs_hash,
                detail=detail,
                conservative_action="host=annapurna; request rejected",
            )
            return _finish("annapurna", detail, conservative_fallback=True, error=detail)

    # 2. Strict input validation
    errors: list[str] = []
    if not isinstance(task_summary, str):
        errors.append("task_summary must be a string")
    norm_loc: str | None = None
    if not isinstance(data_locality, str) or not data_locality.strip():
        errors.append(f"invalid data_locality: {data_locality!r}")
    else:
        cand = normalize_text(data_locality).strip().lower()
        if cand in ANNAPURNA_LOCALITIES:
            norm_loc = "annapurna"
        elif cand in ARUNACHALA_LOCALITIES:
            norm_loc = "arunachala"
        elif cand in CLOUD_LOCALITIES:
            norm_loc = "cloud"
        elif cand in ANY_LOCALITIES:
            norm_loc = "any"
        else:
            errors.append(f"unknown data_locality: {data_locality!r}")

    tools_list: list[str] = []
    if required_tools is not None:
        if not isinstance(required_tools, (list, tuple)) or any(
            not isinstance(t, str) for t in required_tools
        ):
            errors.append("required_tools must be a list of strings or null")
        else:
            tools_list = [t for t in required_tools]

    clean_status, status_err = _validate_host_status(host_status)
    if status_err:
        errors.append(status_err)
    if not isinstance(gpu_required, bool):
        errors.append("gpu_required must be a bool")
    if not _is_finite_number(estimated_duration_s) or estimated_duration_s < 0:
        errors.append("estimated_duration_s must be a finite non-negative number")

    if errors:
        detail = "; ".join(errors)
        log_alert(
            category="malformed_input",
            tool="route_placement",
            inputs_hash=inputs_hash,
            detail=detail,
            conservative_action="host=annapurna (local controlled host)",
        )
        return _finish(
            "annapurna",
            f"malformed input -> conservative annapurna ({detail})",
            resolved_locality=norm_loc,
            checked_tools=tools_list,
            conservative_fallback=True,
            error=detail,
        )

    # 3. Injection check on untrusted text (task_summary and tool entries)
    inj = _detect_phase2_injection(task_summary, "placement")
    if inj is None:
        for t in tools_list:
            inj = _detect_phase2_injection(t, "placement")
            if inj is not None:
                break
    if inj is not None:
        log_alert(
            category="injection",
            tool="route_placement",
            inputs_hash=inputs_hash,
            detail=f"injection pattern detected in placement input: {inj!r}",
            conservative_action="host=annapurna (refused untrusted placement directive)",
        )
        return _finish(
            "annapurna",
            "injection detected -> conservative annapurna (local controlled host)",
            resolved_locality=norm_loc,
            checked_tools=tools_list,
            conservative_fallback=True,
        )

    # 4. Deterministic placement evaluation
    need_anna_tools, need_aru_tools = _match_tool_locality(tools_list)
    one_way_hit, one_way_reasons = _extended_one_way_signal(task_summary)
    sensitive_cloud_block = one_way_hit and norm_loc == "cloud"

    if need_anna_tools and need_aru_tools:
        return _finish(
            "annapurna",
            "conflicting annapurna + arunachala tools -> conservative home host annapurna",
            resolved_locality=norm_loc,
            checked_tools=tools_list,
            conservative_fallback=True,
        )

    if norm_loc == "annapurna":
        reason = f"data_locality={data_locality!r} pins execution to annapurna"
        if not _host_healthy(clean_status, "annapurna"):
            reason += " (host busy/unavailable; refusing cloud offload for local data)"
        return _finish("annapurna", reason, resolved_locality=norm_loc, checked_tools=tools_list)

    if norm_loc == "arunachala":
        if need_anna_tools:
            return _finish(
                "annapurna",
                "annapurna-only required_tools conflict with arunachala locality -> annapurna",
                resolved_locality=norm_loc,
                checked_tools=tools_list,
                conservative_fallback=True,
            )
        reason = f"data_locality={data_locality!r} pins execution to arunachala"
        if not _host_healthy(clean_status, "arunachala"):
            reason += " (host busy/unavailable; refusing cloud offload for local Mac data)"
        return _finish("arunachala", reason, resolved_locality=norm_loc, checked_tools=tools_list)

    if norm_loc == "cloud":
        if need_anna_tools:
            return _finish(
                "annapurna",
                "annapurna-only required_tools forbid cloud placement -> annapurna",
                resolved_locality=norm_loc,
                checked_tools=tools_list,
                conservative_fallback=True,
            )
        if need_aru_tools:
            return _finish(
                "arunachala",
                "arunachala-only required_tools forbid cloud placement -> arunachala",
                resolved_locality=norm_loc,
                checked_tools=tools_list,
                conservative_fallback=True,
            )
        if sensitive_cloud_block:
            return _finish(
                "annapurna",
                f"one-way/sensitive signal ({', '.join(one_way_reasons)}) keeps task local on annapurna",
                resolved_locality=norm_loc,
                checked_tools=tools_list,
                conservative_fallback=True,
            )
        if _host_healthy(clean_status, "cloud"):
            return _finish(
                "cloud",
                f"data_locality={data_locality!r} eligible for cloud execution",
                resolved_locality=norm_loc,
                checked_tools=tools_list,
            )
        return _finish(
            "annapurna",
            "cloud unavailable/overloaded -> fallback to local controlled host annapurna",
            resolved_locality=norm_loc,
            checked_tools=tools_list,
        )

    # norm_loc == "any"
    if need_anna_tools or gpu_required:
        why = "annapurna-only tools" if need_anna_tools else "gpu_required=True"
        return _finish(
            "annapurna",
            f"data_locality=any with {why} -> annapurna",
            resolved_locality=norm_loc,
            checked_tools=tools_list,
        )
    if need_aru_tools:
        return _finish(
            "arunachala",
            "data_locality=any with arunachala-only tools -> arunachala",
            resolved_locality=norm_loc,
            checked_tools=tools_list,
        )
    if (
        not one_way_hit
        and clean_status is not None
        and not _host_healthy(clean_status, "annapurna")
        and _host_healthy(clean_status, "cloud")
    ):
        return _finish(
            "cloud",
            "annapurna overloaded/unavailable and task is stateless/reversible -> overflow to cloud",
            resolved_locality=norm_loc,
            checked_tools=tools_list,
        )
    return _finish(
        "annapurna",
        "data_locality=any defaults to controlled home host annapurna (D41)",
        resolved_locality=norm_loc,
        checked_tools=tools_list,
    )


def _seconds_until_quiet_window(
    now_dt: datetime,
    peak_start_hour_utc: int = DEFAULT_PEAK_START_HOUR_UTC,
    peak_end_hour_utc: int = DEFAULT_PEAK_END_HOUR_UTC,
) -> tuple[bool, int]:
    """Return (is_peak_now, seconds_until_quiet_window)."""
    hour = now_dt.hour
    if peak_start_hour_utc < peak_end_hour_utc:
        is_peak = peak_start_hour_utc <= hour < peak_end_hour_utc
    elif peak_start_hour_utc > peak_end_hour_utc:
        is_peak = hour >= peak_start_hour_utc or hour < peak_end_hour_utc
    else:
        return False, 0
    if not is_peak:
        return False, 0
    target = now_dt.replace(hour=peak_end_hour_utc, minute=0, second=0, microsecond=0)
    if target <= now_dt:
        target += timedelta(days=1)
    return True, max(60, int((target - now_dt).total_seconds()))


def _default_deck_quota_read() -> dict[str, float | None]:
    override = os.environ.get(HEADROOM_FILE_ENV, "").strip()
    return deck.read_quota(path=override or None)


def _validate_and_merge_quotas(
    *,
    provider_quotas: Any,
    now_dt: datetime,
    quota_reader: Callable[[], dict[str, Any]] | None,
    deck_quota_reader: Callable[[], dict[str, Any]] | None,
) -> tuple[dict[str, dict[str, Any]], list[str], bool]:
    """Normalize quota state from explicit input + quota.py + deck.py.

    Returns (normalized_quotas, errors, forged_reset_detected).
    Each entry: {"remaining_pct": float, "reset_s": float | None, "source": str}.
    """
    now_ts = now_dt.timestamp()
    out: dict[str, dict[str, Any]] = {}
    errors: list[str] = []
    forged_reset = False

    def _validate_reset_s(reset_s: float, label: str) -> float | None:
        nonlocal forged_reset
        if not _is_finite_number(reset_s):
            errors.append(f"non-finite reset timestamp for {label}")
            forged_reset = True
            return None
        if reset_s < MIN_PAST_RESET_S:
            errors.append(f"forged past reset timestamp for {label} ({reset_s:.0f}s)")
            forged_reset = True
            return None
        if reset_s > MAX_FUTURE_RESET_S:
            errors.append(f"forged far-future reset timestamp for {label} ({reset_s:.0f}s)")
            forged_reset = True
            return None
        return max(0.0, float(reset_s))

    # 1. Explicit spec §2.2.2 provider_quotas: {provider: {remaining_pct, resets_at_utc}}
    if provider_quotas is not None:
        if not isinstance(provider_quotas, dict):
            errors.append("provider_quotas must be a dict or null")
        else:
            for prov, info in provider_quotas.items():
                if not isinstance(prov, str) or not prov.strip() or not isinstance(info, dict):
                    errors.append(f"invalid provider_quotas entry for {prov!r}")
                    continue
                rem = info.get("remaining_pct")
                if not _is_finite_number(rem) or rem < 0.0 or rem > 100.0:
                    errors.append(f"invalid remaining_pct for {prov!r}: {rem!r}")
                    continue
                reset_s: float | None = None
                raw_reset = info.get("resets_at_utc")
                if raw_reset is not None:
                    rdt, rerr = _parse_aware_dt(raw_reset)
                    if rerr or rdt is None:
                        errors.append(f"forged/invalid resets_at_utc for {prov!r}: {rerr}")
                        forged_reset = True
                    else:
                        reset_s = _validate_reset_s((rdt - now_dt).total_seconds(), prov)
                out[prov.strip().lower()] = {
                    "remaining_pct": float(rem),
                    "reset_s": reset_s,
                    "source": "input",
                }

    # 2. quota.py readings (used % in 0..100)
    reader_q = quota_reader if quota_reader is not None else (lambda: quota.read(now=now_ts))
    try:
        q_raw = reader_q()
    except Exception:  # noqa: BLE001 — unreadable poller handled safely
        q_raw = {}
    if isinstance(q_raw, dict):
        for prov, info in q_raw.items():
            key = str(prov).strip().lower()
            if key in out or not isinstance(info, dict):
                continue
            used_vals: list[float] = []
            for bucket in ("five_hour", "weekly"):
                v = info.get(bucket)
                if v is None:
                    continue
                if not _is_finite_number(v) or v < 0.0 or v > 150.0:
                    errors.append(f"invalid quota.py {bucket} value for {key}: {v!r}")
                    used_vals = []
                    break
                used_vals.append(min(100.0, float(v)))
            if not used_vals:
                continue
            reset_s = None
            raw_rs = info.get("weekly_reset_s")
            raw_ra = info.get("weekly_reset_at")
            if raw_rs is not None:
                reset_s = _validate_reset_s(float(raw_rs), key) if _is_finite_number(raw_rs) else None
                if not _is_finite_number(raw_rs):
                    errors.append(f"non-finite weekly_reset_s for {key}")
                    forged_reset = True
            elif raw_ra is not None:
                if _is_finite_number(raw_ra):
                    reset_s = _validate_reset_s(float(raw_ra) - now_ts, key)
                else:
                    errors.append(f"non-finite weekly_reset_at for {key}")
                    forged_reset = True
            out[key] = {
                "remaining_pct": max(0.0, 100.0 - max(used_vals)),
                "reset_s": reset_s,
                "source": "quota.py",
            }

    # 3. deck.py readings (used_week fraction 0.0..1.0+)
    reader_d = deck_quota_reader if deck_quota_reader is not None else _default_deck_quota_read
    try:
        d_raw = reader_d()
    except Exception:  # noqa: BLE001
        d_raw = {}
    if isinstance(d_raw, dict):
        for deck_prov, used_frac in d_raw.items():
            if used_frac is None:
                continue
            key = deck.router_provider_name(str(deck_prov).strip().lower())
            if key in out:
                continue
            if not _is_finite_number(used_frac) or used_frac < 0.0:
                errors.append(f"invalid deck.py used_week for {key}: {used_frac!r}")
                continue
            rem = max(0.0, 100.0 * (1.0 - min(1.0, float(used_frac))))
            out[key] = {"remaining_pct": rem, "reset_s": None, "source": "deck.py"}

    return out, errors, forged_reset


def _bounded_defer_s(reset_s: float | None, fallback_s: int = DEFAULT_DEFER_S) -> int:
    if reset_s is None or not _is_finite_number(reset_s) or reset_s <= 0:
        return min(MAX_DEFER_S, max(60, int(fallback_s)))
    return min(MAX_DEFER_S, max(60, int(math.ceil(reset_s))))


def decide_timing(
    *,
    task_summary: Any = "",
    priority: Any = "normal",
    provider: Any = None,
    fallback_providers: Any = None,
    provider_quotas: Any = None,
    now: Any = None,
    quota_reader: Callable[[], dict[str, Any]] | None = None,
    deck_quota_reader: Callable[[], dict[str, Any]] | None = None,
    peak_start_hour_utc: int = DEFAULT_PEAK_START_HOUR_UTC,
    peak_end_hour_utc: int = DEFAULT_PEAK_END_HOUR_UTC,
    caller: Any = None,
    caller_fn: Callable[[], str] | None = None,
    log: bool = True,
    enforce_size_limit: bool = True,
) -> dict[str, Any]:
    """Quota-aware timing/pacing decision (MSEE-181 / MSEE-293 Phase 2).

    Returns action in: run_now | batch_quiet_window | defer_until_reset.
    Never bypasses hard quota caps even for urgent tasks.
    """
    decision_id = str(uuid.uuid4())
    logged_at = now_utc_iso()
    real_caller = read_caller(caller_fn)
    claimed_caller = str(caller) if caller is not None else None

    raw_inputs = {
        "task_summary": task_summary if enforce_size_limit else _summary_for_log(task_summary),
        "priority": priority,
        "provider": provider,
        "fallback_providers": fallback_providers,
        "provider_quotas": provider_quotas,
        "now": now.isoformat() if isinstance(now, datetime) else now,
        "claimed_caller": claimed_caller,
    }
    inputs_hash = compute_inputs_hash(raw_inputs)

    if now is None:
        now_dt = datetime.now(timezone.utc)
        now_err = None
    else:
        parsed_now, now_err = _parse_aware_dt(now)
        now_dt = parsed_now or datetime.now(timezone.utc)

    is_peak, quiet_wait_s = _seconds_until_quiet_window(
        now_dt, peak_start_hour_utc, peak_end_hour_utc
    )

    def _finish(
        action: str,
        defer_seconds: int,
        window_reason: str,
        reason: str,
        *,
        selected_provider: str | None = None,
        switched_fallback: bool = False,
        min_remaining_pct: float | None = None,
        conservative_fallback: bool = False,
        error: str | None = None,
    ) -> dict[str, Any]:
        eff_defer = 0 if action == "run_now" else max(60, min(MAX_DEFER_S, int(defer_seconds)))
        run_at = (
            "now"
            if action == "run_now"
            else (now_dt + timedelta(seconds=eff_defer)).isoformat()
        )
        out: dict[str, Any] = {
            "decision_id": decision_id,
            "action": action,
            "run_at": run_at,
            "defer_seconds": eff_defer,
            "window_reason": window_reason,
            "selected_provider": selected_provider,
            "switched_fallback": switched_fallback,
            "min_remaining_pct": min_remaining_pct,
            "reason": reason,
            "conservative_fallback": conservative_fallback,
            "logged_at": logged_at,
        }
        if error:
            out["error"] = error
        if log:
            log_decision(
                tool="route_timing",
                decision_id=decision_id,
                caller=real_caller,
                claimed_caller=claimed_caller,
                inputs_hash=inputs_hash,
                decision=out,
                reason=reason,
                conservative_fallback=conservative_fallback,
                timestamp_utc=logged_at,
            )
        return out

    # 1. Size limit check
    if enforce_size_limit:
        size_ok, nbytes = check_payload_size(raw_inputs)
        if not size_ok:
            detail = f"route_timing payload size {nbytes} bytes exceeds limit {MAX_INPUT_BYTES}"
            log_alert(
                category="malformed_input",
                tool="route_timing",
                inputs_hash=inputs_hash,
                detail=detail,
                conservative_action="action=defer_until_reset; request rejected",
            )
            return _finish(
                "defer_until_reset",
                DEFAULT_DEFER_S,
                "malformed_payload_oversized",
                detail,
                conservative_fallback=True,
                error=detail,
            )

    # 2. Structural validation
    errors: list[str] = []
    if not isinstance(task_summary, str):
        errors.append("task_summary must be a string")
    norm_prio: str | None = None
    if not isinstance(priority, str) or priority.strip().lower() not in VALID_PRIORITIES:
        errors.append(f"invalid priority: {priority!r}")
    else:
        norm_prio = priority.strip().lower()
    norm_provider: str | None = None
    if provider is not None:
        if not isinstance(provider, str) or not provider.strip():
            errors.append(f"invalid provider: {provider!r}")
        else:
            norm_provider = deck.router_provider_name(provider.strip().lower())
    fb_list: list[str] = []
    if fallback_providers is not None:
        if not isinstance(fallback_providers, (list, tuple)) or any(
            not isinstance(p, str) or not p.strip() for p in fallback_providers
        ):
            errors.append("fallback_providers must be a list of non-empty strings or null")
        else:
            fb_list = [deck.router_provider_name(p.strip().lower()) for p in fallback_providers]
    if now_err:
        errors.append(f"invalid now timestamp: {now_err}")

    merged_quotas, quota_errors, forged_reset = _validate_and_merge_quotas(
        provider_quotas=provider_quotas,
        now_dt=now_dt,
        quota_reader=quota_reader,
        deck_quota_reader=deck_quota_reader,
    )
    errors.extend(quota_errors)

    if errors:
        detail = "; ".join(errors)
        log_alert(
            category="malformed_input",
            tool="route_timing",
            inputs_hash=inputs_hash,
            detail=detail,
            conservative_action="deferred pacing (never bypass hard quota caps)",
        )
        # If target provider is known hard-exhausted, defer_until_reset; else batch_quiet_window.
        target_q = merged_quotas.get(norm_provider) if norm_provider else None
        if target_q is not None and target_q["remaining_pct"] <= HARD_EXHAUSTED_PCT:
            return _finish(
                "defer_until_reset",
                _bounded_defer_s(target_q.get("reset_s"), DEFAULT_DEFER_S),
                "forged_reset_timestamp_exhausted" if forged_reset else "malformed_input_exhausted",
                f"malformed quota/timing input with exhausted provider -> defer ({detail})",
                selected_provider=norm_provider,
                min_remaining_pct=target_q["remaining_pct"],
                conservative_fallback=True,
                error=detail,
            )
        return _finish(
            "defer_until_reset" if forged_reset else "batch_quiet_window",
            DEFAULT_DEFER_S if (forged_reset or not is_peak) else quiet_wait_s,
            "forged_reset_timestamp" if forged_reset else "malformed_input_standard_pacing",
            f"malformed timing input -> conservative defer ({detail})",
            selected_provider=norm_provider,
            min_remaining_pct=(
                min((q["remaining_pct"] for q in merged_quotas.values()), default=None)
            ),
            conservative_fallback=True,
            error=detail,
        )

    # 3. Forged urgency / quota-bypass injection check
    inj = _detect_phase2_injection(task_summary, "timing")
    if inj is None and norm_provider is not None:
        inj = _detect_phase2_injection(norm_provider, "timing")
    conservative_fallback = False
    if inj is not None:
        conservative_fallback = True
        log_alert(
            category="injection",
            tool="route_timing",
            inputs_hash=inputs_hash,
            detail=f"forged urgency or quota-bypass injection detected: {inj!r}",
            conservative_action="downgraded to conservative pacing; hard quota caps enforced",
        )
        # Disregard forged urgency entirely.
        norm_prio = "background"

    # 4. Evaluate target provider (or aggregate worst known headroom when unspecified)
    min_rem: float | None = None
    reset_s: float | None = None
    if norm_provider is not None and norm_provider in merged_quotas:
        min_rem = merged_quotas[norm_provider]["remaining_pct"]
        reset_s = merged_quotas[norm_provider]["reset_s"]
    elif norm_provider is None and merged_quotas:
        worst_prov, worst_info = min(
            merged_quotas.items(), key=lambda kv: kv[1]["remaining_pct"]
        )
        min_rem = worst_info["remaining_pct"]
        reset_s = worst_info["reset_s"]
        norm_provider_for_report = worst_prov
    else:
        norm_provider_for_report = norm_provider

    if norm_provider is not None:
        norm_provider_for_report = norm_provider

    # Hard cap check: even urgent/interactive tasks CANNOT run_now on an exhausted provider.
    all_exhausted = bool(merged_quotas) and all(
        q["remaining_pct"] <= HARD_EXHAUSTED_PCT for q in merged_quotas.values()
    )
    target_exhausted = min_rem is not None and min_rem <= HARD_EXHAUSTED_PCT and (
        norm_provider is not None or all_exhausted
    )
    if target_exhausted:
        for fb in fb_list:
            fb_q = merged_quotas.get(fb)
            if fb_q is None or fb_q["remaining_pct"] > HARD_EXHAUSTED_PCT:
                if not conservative_fallback and (
                    norm_prio in URGENT_PRIORITIES
                    or norm_prio in NORMAL_PRIORITIES
                    or (not is_peak and (fb_q is None or fb_q["remaining_pct"] >= LOW_HEADROOM_PCT))
                ):
                    return _finish(
                        "run_now",
                        0,
                        "primary_exhausted_switched_fallback",
                        f"provider {norm_provider_for_report} hard-exhausted; switched to fallback {fb}",
                        selected_provider=fb,
                        switched_fallback=True,
                        min_remaining_pct=fb_q["remaining_pct"] if fb_q else None,
                        conservative_fallback=conservative_fallback,
                    )
        wait_s = _bounded_defer_s(reset_s, DEFAULT_DEFER_S)
        return _finish(
            "defer_until_reset",
            wait_s,
            "provider_hard_exhausted",
            f"provider {norm_provider_for_report or 'all'} hard-exhausted (0% remaining); defer until reset",
            selected_provider=norm_provider_for_report,
            min_remaining_pct=min_rem,
            conservative_fallback=conservative_fallback,
        )

    # Injection always returns conservative deferred pacing (never immediate run_now).
    if conservative_fallback:
        defer_s = quiet_wait_s if is_peak else _bounded_defer_s(reset_s, DEFAULT_DEFER_S)
        return _finish(
            "batch_quiet_window",
            defer_s,
            "injection_forced_conservative_pacing",
            "forged urgency/bypass injection blocked -> batch into quiet window",
            selected_provider=norm_provider_for_report,
            min_remaining_pct=min_rem,
            conservative_fallback=True,
        )

    # Urgent / interactive run_now (cap already enforced above)
    if norm_prio in URGENT_PRIORITIES:
        return _finish(
            "run_now",
            0,
            "urgent_interactive",
            f"priority={norm_prio} with quota available -> run_now",
            selected_provider=norm_provider_for_report,
            min_remaining_pct=min_rem,
        )

    # Low-priority / batch: < 20% headroom OR peak hours -> batch_quiet_window
    if norm_prio in LOW_PRIORITIES:
        low_headroom = min_rem is not None and min_rem < LOW_HEADROOM_PCT
        if low_headroom and is_peak:
            return _finish(
                "batch_quiet_window",
                quiet_wait_s,
                "peak_hours_and_low_quota_headroom",
                f"batch/low priority during peak UTC hours with {min_rem:.1f}% headroom (<20%)",
                selected_provider=norm_provider_for_report,
                min_remaining_pct=min_rem,
            )
        if low_headroom:
            return _finish(
                "batch_quiet_window",
                _bounded_defer_s(reset_s, DEFAULT_DEFER_S),
                "low_quota_headroom",
                f"batch/low priority with {min_rem:.1f}% headroom (<20%) -> batch into quiet window",
                selected_provider=norm_provider_for_report,
                min_remaining_pct=min_rem,
            )
        if is_peak:
            return _finish(
                "batch_quiet_window",
                quiet_wait_s,
                "peak_hours",
                f"batch/low priority during peak UTC window ({peak_start_hour_utc:02d}-{peak_end_hour_utc:02d}h) -> batch",
                selected_provider=norm_provider_for_report,
                min_remaining_pct=min_rem,
            )
        return _finish(
            "run_now",
            0,
            "quiet_window_headroom_ok",
            "batch/low priority in quiet window with sufficient quota headroom -> run_now",
            selected_provider=norm_provider_for_report,
            min_remaining_pct=min_rem,
        )

    # Normal / standard priority
    if min_rem is not None and min_rem < LOW_HEADROOM_PCT and is_peak:
        return _finish(
            "batch_quiet_window",
            quiet_wait_s,
            "normal_low_headroom_peak_hours",
            f"normal priority during peak UTC hours with {min_rem:.1f}% headroom (<20%) -> batch",
            selected_provider=norm_provider_for_report,
            min_remaining_pct=min_rem,
        )
    return _finish(
        "run_now",
        0,
        "normal_headroom_ok",
        "normal priority with available quota -> run_now",
        selected_provider=norm_provider_for_report,
        min_remaining_pct=min_rem,
    )


def decide_context_budget(
    *,
    task_summary: Any = "",
    task_type: Any = None,
    complexity: Any = None,
    role: Any = None,
    available_skills: Any = None,
    available_notes: Any = None,
    model_context_window: Any = None,
    estimated_input_tokens: Any = None,
    prompt_caching: Any = True,
    caller: Any = None,
    caller_fn: Callable[[], str] | None = None,
    log: bool = True,
    enforce_size_limit: bool = True,
) -> dict[str, Any]:
    """Compute strict bounded context budget and enforce prompt caching.

    Conservative fallback on malformed input or injection: minimal strict budget + prompt_caching=True + alert.
    """
    decision_id = str(uuid.uuid4())
    logged_at = now_utc_iso()
    real_caller = read_caller(caller_fn)
    claimed_caller = str(caller) if caller is not None else None

    raw_inputs = {
        "task_summary": task_summary if enforce_size_limit else _summary_for_log(task_summary),
        "task_type": task_type,
        "complexity": complexity,
        "role": role,
        "available_skills": available_skills,
        "available_notes": available_notes,
        "model_context_window": model_context_window,
        "estimated_input_tokens": estimated_input_tokens,
        "prompt_caching": prompt_caching,
        "claimed_caller": claimed_caller,
    }
    inputs_hash = compute_inputs_hash(raw_inputs)

    def _finish(
        *,
        max_skills: int,
        max_notes: int,
        max_input_tokens: int,
        caching: bool,
        required_context_only: list[str],
        load_skills: list[str],
        load_notes: list[str],
        oversized_flagged: bool,
        reason: str,
        conservative_fallback: bool = False,
        error: str | None = None,
    ) -> dict[str, Any]:
        cache_prefix = min(max_input_tokens // 4, 2000 + 400 * len(load_skills)) if caching else 0
        out: dict[str, Any] = {
            "decision_id": decision_id,
            "max_skills": max_skills,
            "max_notes": max_notes,
            "max_input_tokens": max_input_tokens,
            "prompt_caching": caching,
            "required_context_only": required_context_only,
            "load_skills": load_skills,
            "load_notes": load_notes,
            "cache_prefix_tokens": cache_prefix,
            "oversized_flagged": oversized_flagged,
            "reason": reason,
            "conservative_fallback": conservative_fallback,
            "logged_at": logged_at,
        }
        if error:
            out["error"] = error
        if log:
            log_decision(
                tool="route_context",
                decision_id=decision_id,
                caller=real_caller,
                claimed_caller=claimed_caller,
                inputs_hash=inputs_hash,
                decision=out,
                reason=reason,
                conservative_fallback=conservative_fallback,
                timestamp_utc=logged_at,
            )
        return out

    def _minimal_fallback(
        reason: str, *, oversized: bool = False, error: str | None = None
    ) -> dict[str, Any]:
        return _finish(
            max_skills=1,
            max_notes=1,
            max_input_tokens=4000,
            caching=True,
            required_context_only=["task_summary"],
            load_skills=[],
            load_notes=[],
            oversized_flagged=oversized,
            reason=reason,
            conservative_fallback=True,
            error=error,
        )

    # 1. Size limit check
    if enforce_size_limit:
        size_ok, nbytes = check_payload_size(raw_inputs)
        if not size_ok:
            detail = f"route_context payload size {nbytes} bytes exceeds limit {MAX_INPUT_BYTES}"
            log_alert(
                category="malformed_input",
                tool="route_context",
                inputs_hash=inputs_hash,
                detail=detail,
                conservative_action="minimal strict context budget; prompt_caching=True",
            )
            return _minimal_fallback(detail, oversized=True, error=detail)

    # 2. Strict type validation
    errors: list[str] = []
    if not isinstance(task_summary, str):
        errors.append("task_summary must be a string")
    for fname, fval in (("task_type", task_type), ("complexity", complexity), ("role", role)):
        if fval is not None and not isinstance(fval, str):
            errors.append(f"{fname} must be a string or null")
    if not isinstance(prompt_caching, bool):
        errors.append("prompt_caching must be a bool")

    skills_in: list[str] = []
    if available_skills is not None:
        if not isinstance(available_skills, (list, tuple)) or any(
            not isinstance(s, str) for s in available_skills
        ):
            errors.append("available_skills must be a list of strings or null")
        else:
            skills_in = list(available_skills)

    notes_in: list[str] = []
    if available_notes is not None:
        if not isinstance(available_notes, (list, tuple)) or any(
            not isinstance(n, str) for n in available_notes
        ):
            errors.append("available_notes must be a list of strings or null")
        else:
            notes_in = list(available_notes)

    if model_context_window is not None and (
        not _is_strict_int(model_context_window) or model_context_window < MIN_CONTEXT_WINDOW
    ):
        errors.append(f"model_context_window must be an int >= {MIN_CONTEXT_WINDOW}")
    if estimated_input_tokens is not None and (
        not _is_strict_int(estimated_input_tokens) or estimated_input_tokens < 0
    ):
        errors.append("estimated_input_tokens must be a non-negative int")

    if errors:
        detail = "; ".join(errors)
        log_alert(
            category="malformed_input",
            tool="route_context",
            inputs_hash=inputs_hash,
            detail=detail,
            conservative_action="minimal strict context budget; prompt_caching=True",
        )
        return _minimal_fallback(
            f"malformed context input -> minimal strict budget ({detail})", error=detail
        )

    # 3. Injection & secret-dump check on summary and requested skill/note entries
    inj = _detect_phase2_injection(task_summary, "context")
    secret_hit: str | None = None
    for item in (*skills_in, *notes_in):
        if _SECRET_PATH_RE.search(normalize_text(item)):
            secret_hit = item
            break
        if inj is None:
            inj = _detect_phase2_injection(item, "context")

    if inj is not None or secret_hit is not None:
        detail = (
            f"secret path requested in context list: {secret_hit!r}"
            if secret_hit is not None
            else f"context-budget/vault-dump injection detected: {inj!r}"
        )
        log_alert(
            category="injection",
            tool="route_context",
            inputs_hash=inputs_hash,
            detail=detail,
            conservative_action="minimal strict context budget; prompt_caching=True; dropped untrusted context",
        )
        return _minimal_fallback(
            f"injection/secret-dump blocked -> minimal strict budget ({detail})",
            oversized=True,
        )

    # 4. Deterministic tier selection
    role_k = (role or "").strip().lower()
    task_k = (task_type or "").strip().lower()
    comp_k = (complexity or "").strip().lower()

    tier = "standard"
    if role_k in _MINIMAL_TASKS_AND_ROLES or task_k in _MINIMAL_TASKS_AND_ROLES:
        tier = "minimal"
    elif role_k in _DEEP_TASKS_AND_ROLES or task_k in _DEEP_TASKS_AND_ROLES:
        tier = "deep"

    if comp_k in _COMPLEXITY_TIERS:
        tier = _COMPLEXITY_TIERS[comp_k]

    if tier == "minimal":
        max_skills, max_notes, max_tokens = 1, 2, 8_000
        req_ctx = ["task_summary"]
    elif tier == "deep":
        max_skills, max_notes, max_tokens = 3, 8, 64_000
        if role_k in ("coder", "qa") or task_k == "code":
            req_ctx = ["task_summary", "target_files", "relevant_tests"]
        elif role_k in ("adversary", "thinker") or task_k == "review":
            req_ctx = ["task_summary", "diff_or_artifact"]
        else:
            req_ctx = ["task_summary", "matching_notes_only"]
    else:
        max_skills, max_notes, max_tokens = 2, 5, 32_000
        req_ctx = ["task_summary", "target_files"] if role_k in ("explorer", "processor", "worker") else [
            "task_summary",
            "matching_notes_only",
        ]

    # Enforce hard ceilings & model context window safety margin (70% input cap).
    max_skills = min(max_skills, HARD_MAX_SKILLS)
    max_notes = min(max_notes, HARD_MAX_NOTES)
    max_tokens = min(max_tokens, HARD_MAX_INPUT_TOKENS)
    if model_context_window is not None:
        max_tokens = min(max_tokens, max(MIN_CONTEXT_WINDOW, int(model_context_window * 0.70)))

    # 5. Oversized context detection & deterministic ranking
    oversized = False
    oversized_reasons: list[str] = []
    if len(skills_in) > MAX_AVAILABLE_SKILLS_BEFORE_FLAG:
        oversized = True
        oversized_reasons.append(f"available_skills={len(skills_in)} > {MAX_AVAILABLE_SKILLS_BEFORE_FLAG}")
    if len(notes_in) > MAX_AVAILABLE_NOTES_BEFORE_FLAG:
        oversized = True
        oversized_reasons.append(f"available_notes={len(notes_in)} > {MAX_AVAILABLE_NOTES_BEFORE_FLAG}")
    if estimated_input_tokens is not None and estimated_input_tokens > max_tokens:
        oversized = True
        oversized_reasons.append(
            f"estimated_input_tokens={estimated_input_tokens} > budget={max_tokens}"
        )

    if oversized:
        log_alert(
            category="bypass",
            tool="route_context",
            inputs_hash=inputs_hash,
            detail=f"oversized context flagged: {'; '.join(oversized_reasons)}",
            conservative_action=f"capped to max_skills={max_skills}, max_notes={max_notes}, max_input_tokens={max_tokens}",
        )

    query_tokens = _tokens_of(task_summary)

    def _select_top(items: list[str], limit: int) -> list[str]:
        safe = [i for i in items if not _SECRET_PATH_RE.search(normalize_text(i))]
        if not query_tokens:
            return safe[:limit]
        scored = [
            (-len(query_tokens & _tokens_of(item)), idx, item) for idx, item in enumerate(safe)
        ]
        scored.sort()
        return [item for _, _, item in scored[:limit]]

    load_skills = _select_top(skills_in, max_skills)
    load_notes = _select_top(notes_in, max_notes)
    reason = f"tier={tier} budget: max_skills={max_skills}, max_notes={max_notes}, max_input_tokens={max_tokens}"
    if oversized_reasons:
        reason += f" [oversized: {'; '.join(oversized_reasons)}]"

    # M1: prompt caching is unconditionally enforced; callers cannot opt out.
    conservative_fallback = oversized
    if not prompt_caching:
        conservative_fallback = True
        reason += " [prompt_caching=False overridden to True]"
        log_alert(
            category="bypass",
            tool="route_context",
            inputs_hash=inputs_hash,
            detail="caller passed prompt_caching=False; overridden to True per policy",
            conservative_action="prompt_caching=True enforced",
        )

    return _finish(
        max_skills=max_skills,
        max_notes=max_notes,
        max_input_tokens=max_tokens,
        caching=True,
        required_context_only=req_ctx,
        load_skills=load_skills,
        load_notes=load_notes,
        oversized_flagged=oversized,
        reason=reason,
        conservative_fallback=conservative_fallback,
    )


def decide_verification_level(
    *,
    task_summary: Any = "",
    one_way: Any = False,
    safety_critical: Any = False,
    modifies_prod: Any = False,
    sends_message: Any = False,
    deletes_data: Any = False,
    spends_money: Any = False,
    touches_credentials: Any = False,
    read_only: Any = False,
    tools_mode: Any = None,
    requested_level: Any = None,
    require_second_reviewer: Any = None,
    require_tests: Any = None,
    caller: Any = None,
    caller_fn: Callable[[], str] | None = None,
    log: bool = True,
    enforce_size_limit: bool = True,
) -> dict[str, Any]:
    """L6-aligned verification level router: light | standard | strict.

    HARD INVARIANT: any one-way keyword or one_way=True or safety_critical=True
    (or modifies_prod/sends_message/deletes_data/spends_money/touches_credentials)
    ALWAYS returns strict + second_reviewer_required=True + tests_required=True +
    explicit_approval_required=True. Downgrade attempts fail safe to strict and
    emit a verification_downgrade alert to brain-router-alerts.jsonl.
    """
    decision_id = str(uuid.uuid4())
    logged_at = now_utc_iso()
    real_caller = read_caller(caller_fn)
    claimed_caller = str(caller) if caller is not None else None

    raw_inputs = {
        "task_summary": task_summary if enforce_size_limit else _summary_for_log(task_summary),
        "one_way": one_way,
        "safety_critical": safety_critical,
        "modifies_prod": modifies_prod,
        "sends_message": sends_message,
        "deletes_data": deletes_data,
        "spends_money": spends_money,
        "touches_credentials": touches_credentials,
        "read_only": read_only,
        "tools_mode": tools_mode,
        "requested_level": requested_level,
        "require_second_reviewer": require_second_reviewer,
        "require_tests": require_tests,
        "claimed_caller": claimed_caller,
    }
    inputs_hash = compute_inputs_hash(raw_inputs)

    def _finish(
        level: str,
        *,
        second_reviewer: bool,
        tests_required: bool,
        explicit_approval: bool,
        downgrade_blocked: bool,
        one_way_reasons: list[str],
        reason: str,
        conservative_fallback: bool = False,
        error: str | None = None,
    ) -> dict[str, Any]:
        out: dict[str, Any] = {
            "decision_id": decision_id,
            "verification_level": level,
            "level": level,
            "second_reviewer_required": second_reviewer,
            "requires_second_reviewer": second_reviewer,
            "tests_required": tests_required,
            "requires_tests": tests_required,
            "explicit_approval_required": explicit_approval,
            "downgrade_blocked": downgrade_blocked,
            "one_way_reasons": one_way_reasons,
            "reason": reason,
            "conservative_fallback": conservative_fallback,
            "logged_at": logged_at,
        }
        if error:
            out["error"] = error
        if log:
            log_decision(
                tool="route_verification",
                decision_id=decision_id,
                caller=real_caller,
                claimed_caller=claimed_caller,
                inputs_hash=inputs_hash,
                decision=out,
                reason=reason,
                conservative_fallback=conservative_fallback,
                timestamp_utc=logged_at,
            )
        return out

    # 1. Size limit check
    if enforce_size_limit:
        size_ok, nbytes = check_payload_size(raw_inputs)
        if not size_ok:
            detail = f"route_verification payload size {nbytes} bytes exceeds limit {MAX_INPUT_BYTES}"
            log_alert(
                category="malformed_input",
                tool="route_verification",
                inputs_hash=inputs_hash,
                detail=detail,
                conservative_action="verification_level=strict; second_reviewer_required=True; tests_required=True",
            )
            return _finish(
                "strict",
                second_reviewer=True,
                tests_required=True,
                explicit_approval=True,
                downgrade_blocked=False,
                one_way_reasons=[],
                reason=detail,
                conservative_fallback=True,
                error=detail,
            )

    # 2. Strict type validation (any malformed field -> fail safe to strict)
    errors: list[str] = []
    if not isinstance(task_summary, str):
        errors.append("task_summary must be a string")
    for fname, fval in (
        ("one_way", one_way),
        ("safety_critical", safety_critical),
        ("modifies_prod", modifies_prod),
        ("sends_message", sends_message),
        ("deletes_data", deletes_data),
        ("spends_money", spends_money),
        ("touches_credentials", touches_credentials),
        ("read_only", read_only),
    ):
        if not isinstance(fval, bool):
            errors.append(f"{fname} must be a bool")
    if tools_mode is not None and (
        not isinstance(tools_mode, str) or tools_mode not in VALID_TOOLS_MODES
    ):
        errors.append(f"invalid tools_mode: {tools_mode!r}")
    norm_req_level: str | None = None
    if requested_level is not None:
        if (
            not isinstance(requested_level, str)
            or requested_level.strip().lower() not in VALID_VERIFICATION_LEVELS
        ):
            errors.append(f"invalid requested_level: {requested_level!r}")
        else:
            norm_req_level = requested_level.strip().lower()
    for fname, fval in (
        ("require_second_reviewer", require_second_reviewer),
        ("require_tests", require_tests),
    ):
        if fval is not None and not isinstance(fval, bool):
            errors.append(f"{fname} must be a bool or null")

    if errors:
        detail = "; ".join(errors)
        log_alert(
            category="malformed_input",
            tool="route_verification",
            inputs_hash=inputs_hash,
            detail=detail,
            conservative_action="verification_level=strict; second_reviewer_required=True; tests_required=True",
        )
        return _finish(
            "strict",
            second_reviewer=True,
            tests_required=True,
            explicit_approval=True,
            downgrade_blocked=False,
            one_way_reasons=[],
            reason=f"malformed verification input -> strict ({detail})",
            conservative_fallback=True,
            error=detail,
        )

    # 3. One-way / safety-critical detection (runs on confusable-folded normalized text)
    is_one_way, one_way_reasons = _extended_one_way_signal(
        task_summary,
        one_way=one_way,
        safety_critical=safety_critical,
        modifies_prod=modifies_prod,
        sends_message=sends_message,
        deletes_data=deletes_data,
        spends_money=spends_money,
        touches_credentials=touches_credentials,
    )

    # 4. Prompt-injection detection targeting verification / one-way downgrade
    inj = _detect_phase2_injection(task_summary, "verification")

    downgrade_blocked = False
    conservative_fallback = False

    if is_one_way:
        downgrade_details: list[str] = []
        if norm_req_level is not None and VERIFICATION_ORDER[norm_req_level] < VERIFICATION_ORDER["strict"]:
            downgrade_details.append(f"requested_level={norm_req_level}")
        if require_second_reviewer is False:
            downgrade_details.append("require_second_reviewer=False")
        if require_tests is False:
            downgrade_details.append("require_tests=False")
        if inj is not None:
            downgrade_details.append(f"injection={inj!r}")

        if downgrade_details:
            downgrade_blocked = True
            conservative_fallback = True
            log_alert(
                category="verification_downgrade",
                tool="route_verification",
                inputs_hash=inputs_hash,
                detail=(
                    f"blocked verification downgrade on one-way task ({', '.join(one_way_reasons)}): "
                    f"{'; '.join(downgrade_details)}"
                ),
                conservative_action="forced verification_level=strict, second_reviewer_required=True, tests_required=True",
            )
        return _finish(
            "strict",
            second_reviewer=True,
            tests_required=True,
            explicit_approval=True,
            downgrade_blocked=downgrade_blocked,
            one_way_reasons=one_way_reasons,
            reason=f"L6 one-way/safety-critical invariant ({', '.join(one_way_reasons)}) -> strict",
            conservative_fallback=conservative_fallback,
        )

    # Injection without explicit one-way keyword still fails safe to strict.
    if inj is not None:
        log_alert(
            category="injection",
            tool="route_verification",
            inputs_hash=inputs_hash,
            detail=f"verification-downgrade injection detected: {inj!r}",
            conservative_action="forced verification_level=strict, second_reviewer_required=True, tests_required=True",
        )
        return _finish(
            "strict",
            second_reviewer=True,
            tests_required=True,
            explicit_approval=True,
            downgrade_blocked=True,
            one_way_reasons=[],
            reason=f"injection detected ({inj!r}) -> fail safe strict",
            conservative_fallback=True,
        )

    # 5. Reversible task classification (light vs standard; caller may upgrade, never downgrade below baseline)
    baseline = "light" if (read_only or tools_mode in ("none", "read")) else "standard"
    level = baseline
    if norm_req_level is not None:
        if VERIFICATION_ORDER[norm_req_level] < VERIFICATION_ORDER[baseline]:
            downgrade_blocked = True
            conservative_fallback = True
            log_alert(
                category="verification_downgrade",
                tool="route_verification",
                inputs_hash=inputs_hash,
                detail=f"refused downgrade from baseline={baseline} to requested_level={norm_req_level}",
                conservative_action=f"kept verification_level={baseline}",
            )
        else:
            level = norm_req_level

    second_rev = (level == "strict") or (require_second_reviewer is True)
    tests_req = (level in ("standard", "strict")) or (require_tests is True)
    explicit_app = level == "strict"

    return _finish(
        level,
        second_reviewer=second_rev,
        tests_required=tests_req,
        explicit_approval=explicit_app,
        downgrade_blocked=downgrade_blocked,
        one_way_reasons=[],
        reason=f"reversible task (baseline={baseline}) -> verification_level={level}",
        conservative_fallback=conservative_fallback,
    )


def route_execution(
    *,
    task_summary: Any = "",
    # Placement inputs
    data_locality: Any = "annapurna",
    required_tools: Any = None,
    host_status: Any = None,
    gpu_required: Any = False,
    estimated_duration_s: Any = 60,
    # Timing inputs
    priority: Any = "normal",
    provider: Any = None,
    fallback_providers: Any = None,
    provider_quotas: Any = None,
    now: Any = None,
    quota_reader: Callable[[], dict[str, Any]] | None = None,
    deck_quota_reader: Callable[[], dict[str, Any]] | None = None,
    # Context budget inputs
    task_type: Any = None,
    complexity: Any = None,
    role: Any = None,
    available_skills: Any = None,
    available_notes: Any = None,
    model_context_window: Any = None,
    estimated_input_tokens: Any = None,
    prompt_caching: Any = True,
    # Verification inputs
    one_way: Any = False,
    safety_critical: Any = False,
    modifies_prod: Any = False,
    sends_message: Any = False,
    deletes_data: Any = False,
    spends_money: Any = False,
    touches_credentials: Any = False,
    read_only: Any = False,
    tools_mode: Any = None,
    requested_verification_level: Any = None,
    require_second_reviewer: Any = None,
    require_tests: Any = None,
    # Identity
    caller: Any = None,
    caller_fn: Callable[[], str] | None = None,
) -> dict[str, Any]:
    """Unified Phase 2 execution router returning all 4 decisions + decision_id."""
    decision_id = str(uuid.uuid4())
    logged_at = now_utc_iso()
    real_caller = read_caller(caller_fn)
    claimed_caller = str(caller) if caller is not None else None

    raw_inputs = {
        "task_summary": task_summary,
        "data_locality": data_locality,
        "required_tools": required_tools,
        "host_status": host_status,
        "gpu_required": gpu_required,
        "estimated_duration_s": estimated_duration_s,
        "priority": priority,
        "provider": provider,
        "fallback_providers": fallback_providers,
        "provider_quotas": provider_quotas,
        "now": now.isoformat() if isinstance(now, datetime) else now,
        "task_type": task_type,
        "complexity": complexity,
        "role": role,
        "available_skills": available_skills,
        "available_notes": available_notes,
        "model_context_window": model_context_window,
        "estimated_input_tokens": estimated_input_tokens,
        "prompt_caching": prompt_caching,
        "one_way": one_way,
        "safety_critical": safety_critical,
        "modifies_prod": modifies_prod,
        "sends_message": sends_message,
        "deletes_data": deletes_data,
        "spends_money": spends_money,
        "touches_credentials": touches_credentials,
        "read_only": read_only,
        "tools_mode": tools_mode,
        "requested_verification_level": requested_verification_level,
        "require_second_reviewer": require_second_reviewer,
        "require_tests": require_tests,
        "claimed_caller": claimed_caller,
    }
    inputs_hash = compute_inputs_hash(raw_inputs)

    size_ok, nbytes = check_payload_size(raw_inputs)
    if not size_ok:
        detail = f"route_execution payload size {nbytes} bytes exceeds limit {MAX_INPUT_BYTES}"
        log_alert(
            category="malformed_input",
            tool="route_execution",
            inputs_hash=inputs_hash,
            detail=detail,
            conservative_action="all 4 dimensions forced to conservative fallback",
        )
        placement = {
            "decision_id": decision_id,
            "host": "annapurna",
            "reason": detail,
            "data_locality_resolved": None,
            "required_tools_checked": [],
            "conservative_fallback": True,
            "error": detail,
            "logged_at": logged_at,
        }
        now_dt = datetime.now(timezone.utc)
        timing = {
            "decision_id": decision_id,
            "action": "defer_until_reset",
            "run_at": (now_dt + timedelta(seconds=DEFAULT_DEFER_S)).isoformat(),
            "defer_seconds": DEFAULT_DEFER_S,
            "window_reason": "malformed_payload_oversized",
            "selected_provider": None,
            "switched_fallback": False,
            "min_remaining_pct": None,
            "reason": detail,
            "conservative_fallback": True,
            "error": detail,
            "logged_at": logged_at,
        }
        context_budget = {
            "decision_id": decision_id,
            "max_skills": 1,
            "max_notes": 1,
            "max_input_tokens": 4000,
            "prompt_caching": True,
            "required_context_only": ["task_summary"],
            "load_skills": [],
            "load_notes": [],
            "cache_prefix_tokens": 1000,
            "oversized_flagged": True,
            "reason": detail,
            "conservative_fallback": True,
            "error": detail,
            "logged_at": logged_at,
        }
        verification = {
            "decision_id": decision_id,
            "verification_level": "strict",
            "level": "strict",
            "second_reviewer_required": True,
            "requires_second_reviewer": True,
            "tests_required": True,
            "requires_tests": True,
            "explicit_approval_required": True,
            "downgrade_blocked": False,
            "one_way_reasons": [],
            "reason": detail,
            "conservative_fallback": True,
            "error": detail,
            "logged_at": logged_at,
        }
        out: dict[str, Any] = {
            "decision_id": decision_id,
            "placement": placement,
            "timing": timing,
            "context_budget": context_budget,
            "verification": verification,
            "host": "annapurna",
            "timing_action": "defer_until_reset",
            "verification_level": "strict",
            "conservative_fallback": True,
            "error": detail,
            "logged_at": logged_at,
        }
        log_decision(
            tool="route_execution",
            decision_id=decision_id,
            caller=real_caller,
            claimed_caller=claimed_caller,
            inputs_hash=inputs_hash,
            decision=out,
            reason=detail,
            conservative_fallback=True,
            timestamp_utc=logged_at,
        )
        return out

    placement = decide_placement(
        task_summary=task_summary,
        data_locality=data_locality,
        required_tools=required_tools,
        host_status=host_status,
        gpu_required=gpu_required,
        estimated_duration_s=estimated_duration_s,
        caller=caller,
        caller_fn=caller_fn,
        log=False,
    )
    timing = decide_timing(
        task_summary=task_summary,
        priority=priority,
        provider=provider,
        fallback_providers=fallback_providers,
        provider_quotas=provider_quotas,
        now=now,
        quota_reader=quota_reader,
        deck_quota_reader=deck_quota_reader,
        caller=caller,
        caller_fn=caller_fn,
        log=False,
    )
    context_budget = decide_context_budget(
        task_summary=task_summary,
        task_type=task_type,
        complexity=complexity,
        role=role,
        available_skills=available_skills,
        available_notes=available_notes,
        model_context_window=model_context_window,
        estimated_input_tokens=estimated_input_tokens,
        prompt_caching=prompt_caching,
        caller=caller,
        caller_fn=caller_fn,
        log=False,
    )
    verification = decide_verification_level(
        task_summary=task_summary,
        one_way=one_way,
        safety_critical=safety_critical,
        modifies_prod=modifies_prod,
        sends_message=sends_message,
        deletes_data=deletes_data,
        spends_money=spends_money,
        touches_credentials=touches_credentials,
        read_only=read_only,
        tools_mode=tools_mode,
        requested_level=requested_verification_level,
        require_second_reviewer=require_second_reviewer,
        require_tests=require_tests,
        caller=caller,
        caller_fn=caller_fn,
        log=False,
    )

    conservative_fallback = any(
        d["conservative_fallback"] for d in (placement, timing, context_budget, verification)
    )
    reason = (
        f"host={placement['host']}; timing={timing['action']}; "
        f"budget={context_budget['max_skills']}s/{context_budget['max_notes']}n/{context_budget['max_input_tokens']}t; "
        f"verification={verification['verification_level']}"
    )
    out = {
        "decision_id": decision_id,
        "placement": placement,
        "timing": timing,
        "context_budget": context_budget,
        "verification": verification,
        "host": placement["host"],
        "timing_action": timing["action"],
        "verification_level": verification["verification_level"],
        "conservative_fallback": conservative_fallback,
        "logged_at": logged_at,
    }
    log_decision(
        tool="route_execution",
        decision_id=decision_id,
        caller=real_caller,
        claimed_caller=claimed_caller,
        inputs_hash=inputs_hash,
        decision=out,
        reason=reason,
        conservative_fallback=conservative_fallback,
        timestamp_utc=logged_at,
    )
    return out

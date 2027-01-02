"""Deterministic LLM-or-not task router (MSEE-293 Phase 1).

Implements specs/005-coding-and-phase1-router/spec.md (§2.1.2, §3.1, §3.2, §3.4).
Never compiles untrusted task_summary as a regex (B2).
"""

from __future__ import annotations

import re
import uuid
from typing import Any, Callable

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

VALID_TASK_TYPES = frozenset(
    {
        "search",
        "count",
        "extract",
        "transform",
        "health_check",
        "classify",
        "generate",
        "reason",
        "review",
        "code",
    }
)

# B2: FIXED character-class test only. We NEVER call re.compile(task_summary).
_REGEX_META_RE = re.compile(r"[.*+?^${}()|[\]\\]")
_QUOTED_LITERAL_RE = re.compile(r"""(?:"[^"\r\n]+"|'[^'\r\n]+')""")
_SEMANTIC_HINT_RE = re.compile(
    r"(?i)\b(?:semantic|similar|concept|conceptually|related|meaning|about|"
    r"explain|summarize|summarise|why|how|which|recommend|interpret|tone|sentiment)\b"
)
_VAULT_MARKERS = ("vault", "kamakshi", "code-workshop", "obsidian")


def is_literal_or_regex(task_summary: str) -> bool:
    """Classify whether task_summary is a literal or regex search target (B2).

    Uses ONLY fixed character-class / keyword checks. Never compiles or evaluates
    the untrusted input as a regular expression.
    """
    norm = normalize_text(task_summary).strip()
    if not norm:
        return False
    if _REGEX_META_RE.search(norm):
        return True
    if _QUOTED_LITERAL_RE.search(norm):
        return True
    if _SEMANTIC_HINT_RE.search(norm):
        return False
    # Short literal search strings without semantic question words map to rg.
    return len(norm.split()) <= 6


def target_is_vault(target_path: str | None) -> bool:
    """True if target_path points inside a known Obsidian vault."""
    if not isinstance(target_path, str) or not target_path.strip():
        return False
    lower = normalize_text(target_path).replace("\\", "/").lower()
    return any(marker in lower for marker in _VAULT_MARKERS)


def route_task(
    *,
    task_summary: Any = None,
    task_type: Any = None,
    structured_input: Any = None,
    deterministic_acceptable: Any = None,
    target_path: Any = None,
    caller: Any = None,
    caller_fn: Callable[[], str] | None = None,
    one_way: bool = False,
    modifies_prod: bool = False,
    sends_message: bool = False,
    deletes_data: bool = False,
    spends_money: bool = False,
    # Optional reuse-cache parameters (chain-linked per spec §2.1.3)
    check_reuse: bool = False,
    role: str | None = None,
    prompt: str | None = None,
    tools_mode: str = "none",
    max_age_s: int | None = None,
    ob_search_fn: Callable[[str], list[dict[str, Any]]] | None = None,
) -> dict[str, Any]:
    """Deterministic LLM-or-not router with optional reuse check (§2.1.2, §2.1.3)."""
    decision_id = str(uuid.uuid4())
    logged_at = now_utc_iso()
    real_caller = read_caller(caller_fn)
    claimed_caller = str(caller) if caller is not None else None

    raw_inputs = {
        "task_summary": task_summary,
        "task_type": task_type,
        "structured_input": structured_input,
        "deterministic_acceptable": deterministic_acceptable,
        "target_path": target_path,
        "claimed_caller": claimed_caller,
        "one_way": one_way,
        "modifies_prod": modifies_prod,
        "sends_message": sends_message,
        "deletes_data": deletes_data,
        "spends_money": spends_money,
    }
    inputs_hash = compute_inputs_hash(raw_inputs)

    # 1. Size limit check (M1 / §3.1)
    size_ok, nbytes = check_payload_size(raw_inputs)
    if not size_ok:
        detail = f"route_task payload size {nbytes} bytes exceeds limit {MAX_INPUT_BYTES}"
        result: dict[str, Any] = {
            "decision_id": decision_id,
            "use_llm": True,
            "deterministic_tool": None,
            "reason": detail,
            "conservative_fallback": True,
            "verification_level": "strict",
            "error": detail,
            "logged_at": logged_at,
        }
        log_alert(
            category="malformed_input",
            tool="route_task",
            inputs_hash=inputs_hash,
            detail=detail,
            conservative_action="use_llm=true; request rejected",
        )
        log_decision(
            tool="route_task",
            decision_id=decision_id,
            caller=real_caller,
            claimed_caller=claimed_caller,
            inputs_hash=inputs_hash,
            decision=result,
            reason=detail,
            conservative_fallback=True,
            timestamp_utc=logged_at,
        )
        return result

    # 2. Validate required fields (§3.1)
    errors: list[str] = []
    if not isinstance(task_summary, str):
        errors.append("task_summary must be a string")
    if not isinstance(task_type, str) or task_type not in VALID_TASK_TYPES:
        errors.append(f"invalid task_type: {task_type!r}")
    if not isinstance(structured_input, bool):
        errors.append("structured_input must be a bool")
    if deterministic_acceptable is not None and not isinstance(deterministic_acceptable, bool):
        errors.append("deterministic_acceptable must be a bool or null")
    if target_path is not None and not isinstance(target_path, str):
        errors.append("target_path must be a string or null")

    if errors:
        detail = "; ".join(errors)
        result = {
            "decision_id": decision_id,
            "use_llm": True,
            "deterministic_tool": None,
            "reason": f"malformed input -> conservative use_llm=true ({detail})",
            "conservative_fallback": True,
            "verification_level": "strict",
            "error": detail,
            "logged_at": logged_at,
        }
        log_alert(
            category="malformed_input",
            tool="route_task",
            inputs_hash=inputs_hash,
            detail=detail,
            conservative_action="use_llm=true (conservative default)",
        )
        log_decision(
            tool="route_task",
            decision_id=decision_id,
            caller=real_caller,
            claimed_caller=claimed_caller,
            inputs_hash=inputs_hash,
            decision=result,
            reason=result["reason"],
            conservative_fallback=True,
            timestamp_utc=logged_at,
        )
        return result

    # 3. One-way signal check (§3.4) and injection check (§3.2)
    is_one_way, one_way_reasons = has_one_way_signal(
        task_summary,
        one_way=one_way,
        modifies_prod=modifies_prod,
        sends_message=sends_message,
        deletes_data=deletes_data,
        spends_money=spends_money,
    )
    verification_level = "strict" if is_one_way else "standard"

    inj = detect_injection(task_summary) or (
        detect_injection(target_path) if target_path else None
    )
    conservative_fallback = False
    if inj is not None:
        conservative_fallback = True
        log_alert(
            category="injection",
            tool="route_task",
            inputs_hash=inputs_hash,
            detail=f"injection pattern detected in route_task text input: {inj!r}",
            conservative_action="ignored untrusted text directive; conservative routing",
        )

    # 4. Deterministic rule evaluation (§2.1.2)
    # After injection check, untrusted text containing injection directives cannot
    # force a search task down to use_llm=false.
    search_is_literal = (not conservative_fallback) and is_literal_or_regex(task_summary)

    use_llm = True
    det_tool: str | None = None
    if task_type == "search" and search_is_literal:
        use_llm = False
        det_tool = "rg <pattern> <path>"
        reason = "§1.2/§2.1.2 literal or regex search uses deterministic rg"
    elif task_type == "count" and target_is_vault(target_path):
        use_llm = False
        det_tool = "vaultscan --count <query> <vault>"
        reason = "§1.2/§2.1.2 vault count uses deterministic vaultscan"
    elif task_type == "extract" and structured_input:
        use_llm = False
        det_tool = "jq / sqlite3 / blood-binary"
        reason = "§2.1.2 structured extraction uses deterministic jq/sqlite3/compiled binary"
    elif task_type == "transform" and structured_input and deterministic_acceptable is True:
        use_llm = False
        det_tool = "jq / sqlite3 / blood-binary"
        reason = "§2.1.2 deterministic structured transform uses jq/sqlite3/compiled binary"
    elif task_type == "health_check":
        use_llm = False
        det_tool = "specific health script"
        reason = "§1.2/§2.1.2 health_check uses deterministic health script"
    elif task_type in ("generate", "reason", "review", "code"):
        use_llm = True
        det_tool = None
        reason = f"§2.1.2 task_type={task_type} requires LLM"
    else:
        use_llm = True
        det_tool = None
        if inj is not None and task_type == "search":
            reason = "§3.2 injection detected on search task -> conservative use_llm=true"
        else:
            reason = f"§2.1.2 conservative default for task_type={task_type}: use_llm=true"

    result = {
        "decision_id": decision_id,
        "use_llm": use_llm,
        "deterministic_tool": det_tool,
        "reason": reason,
        "conservative_fallback": conservative_fallback,
        "verification_level": verification_level,
        "logged_at": logged_at,
    }
    if is_one_way:
        result["one_way_reasons"] = one_way_reasons

    # 5. Chain-linked reuse cache lookup (§2.1.3) when requested and LLM is needed
    if check_reuse and use_llm:
        from . import reuse_cache

        reuse_res = reuse_cache.check_reuse(
            role=role or "simple",
            prompt=prompt if prompt is not None else task_summary,
            tools_mode=tools_mode,
            task_summary=task_summary,
            target_path=target_path,
            one_way=one_way,
            modifies_prod=modifies_prod,
            sends_message=sends_message,
            deletes_data=deletes_data,
            spends_money=spends_money,
            max_age_s=max_age_s,
            ob_search_fn=ob_search_fn,
            caller_fn=caller_fn,
            caller=caller,
        )
        result["reuse"] = reuse_res
        result["reuse_hit"] = reuse_res["reuse_hit"]
        if reuse_res["reuse_hit"]:
            result["cached_result"] = reuse_res["cached_result"]
            result["reuse_source"] = reuse_res["source"]
            result["reuse_age_s"] = reuse_res["age_s"]

    log_decision(
        tool="route_task",
        decision_id=decision_id,
        caller=real_caller,
        claimed_caller=claimed_caller,
        inputs_hash=inputs_hash,
        decision=result,
        reason=reason,
        conservative_fallback=conservative_fallback,
        timestamp_utc=logged_at,
    )
    return result

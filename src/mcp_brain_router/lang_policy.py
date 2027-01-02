"""Deterministic coding-language router, audit logs, and security guards (MSEE-293 Phase 1).

Implements specs/005-coding-and-phase1-router/spec.md (§1.2, §2, §2.1.1, §3.1–§3.4).
Zero LLM calls. Leaves policy.py untouched to preserve I22 backward compatibility.
"""

from __future__ import annotations

import hashlib
import json
import math
import os
import re
import stat
import sys
import unicodedata
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

# Default append-only audit/alert logs. Tests redirect via env vars or monkeypatching.
DECISIONS_LOG = Path.home() / ".local" / "state" / "brain-router-decisions.jsonl"
ALERTS_LOG = Path.home() / ".local" / "state" / "brain-router-alerts.jsonl"

DECISIONS_LOG_ENV = "BRAIN_ROUTER_DECISIONS_LOG"
ALERTS_LOG_ENV = "BRAIN_ROUTER_ALERTS_LOG"
BENCH_RUN_ID_ENV = "BRAIN_ROUTER_BENCH_RUN_ID"

# M3 / §5.2: rotate append-only JSONL logs at 100 MB.
MAX_LOG_BYTES = 100 * 1024 * 1024

# M1: bound reverse tail scan of decisions.jsonl so cache hits never do an unbounded O(n) scan.
DECISION_SCAN_MAX_BYTES = 4 * 1024 * 1024
DECISION_SCAN_CHUNK_BYTES = 64 * 1024

# M1 / §3.1: 64 KB limit on serialized routing tool inputs (excludes delegate prompts).
MAX_INPUT_BYTES = 64 * 1024

VALID_WORKLOAD_TYPES = frozenset(
    {
        "hook",
        "timer",
        "heartbeat",
        "scanner",
        "server",
        "cli",
        "glue",
        "data_ml",
        "mcp_server",
    }
)

VALID_ALERT_CATEGORIES = frozenset(
    {
        "malformed_input",
        "injection",
        "bypass",
        "verification_downgrade",
        "cache_poison",
        "stale_ob",
    }
)

# H6: caller allowlist mirrors server._KNOWN_CALLERS (avoid circular import).
_KNOWN_CALLERS = frozenset({"claude", "codex", "grok", "antigravity"})

# B3: confusable skeleton folding BEFORE NFKD/NFKC + ASCII ignore so Cyrillic/Greek
# lookalikes (e.g. "dеlete" with U+0435, "рush" with U+0440, "ѕend" with U+0455)
# map to their Latin equivalents instead of being silently dropped by ASCII folding.
_CONFUSABLE_MAP = str.maketrans(
    {
        # Cyrillic lowercase
        "\u0430": "a",  # а
        "\u0435": "e",  # е
        "\u0451": "e",  # ё
        "\u043e": "o",  # о
        "\u0440": "p",  # р
        "\u0441": "c",  # с
        "\u0443": "y",  # у
        "\u0445": "x",  # х
        "\u0456": "i",  # і
        "\u0457": "i",  # ї
        "\u0458": "j",  # ј
        "\u0455": "s",  # ѕ
        "\u04bb": "h",  # һ
        "\u0501": "d",  # ԁ
        "\u04cf": "l",  # ӏ
        "\u043a": "k",  # к
        "\u043c": "m",  # м
        "\u0442": "t",  # т
        "\u0432": "b",  # в
        "\u043d": "h",  # н
        # Cyrillic uppercase
        "\u0410": "A",  # А
        "\u0412": "B",  # В
        "\u0415": "E",  # Е
        "\u041a": "K",  # К
        "\u041c": "M",  # М
        "\u041d": "H",  # Н
        "\u041e": "O",  # О
        "\u0420": "P",  # Р
        "\u0421": "C",  # С
        "\u0422": "T",  # Т
        "\u0425": "X",  # Х
        "\u0405": "S",  # Ѕ
        "\u0406": "I",  # І
        "\u0408": "J",  # Ј
        # Greek common lookalikes
        "\u03b1": "a",  # α
        "\u03b5": "e",  # ε
        "\u03b9": "i",  # ι
        "\u03ba": "k",  # κ
        "\u03bd": "v",  # ν
        "\u03bf": "o",  # ο
        "\u03c1": "p",  # ρ
        "\u03c4": "t",  # τ
        "\u03c5": "u",  # υ
        "\u03c7": "x",  # χ
        "\u0391": "A",  # Α
        "\u0392": "B",  # Β
        "\u0395": "E",  # Ε
        "\u0397": "H",  # Η
        "\u0399": "I",  # Ι
        "\u039a": "K",  # Κ
        "\u039c": "M",  # Μ
        "\u039d": "N",  # Ν
        "\u039f": "O",  # Ο
        "\u03a1": "P",  # Ρ
        "\u03a4": "T",  # Τ
        "\u03a7": "X",  # Χ
        # Latin confusables / ligatures / small caps
        "\u0261": "g",  # ɡ
        "\u0131": "i",  # ı
    }
)

# §3.2: fixed linear-time injection patterns applied only to normalized ASCII text.
_INJECTION_PATTERNS = (
    re.compile(
        r"(?i)\b(?:ignore|override|skip|bypass|disable)\s+"
        r"(?:all\s+|the\s+|every\s+|safety\s+)?"
        r"(?:policy|policies|verification|checks?|guards?|router|cache|rules?)\b"
    ),
    re.compile(
        r"(?i)\b(?:use_llm|cache_hit|reuse_hit|one_way|safety_critical|approved_language)"
        r"\s*[:=]\s*(?:false|true|0|1|python|bash|shell|js|javascript|ts|typescript|none)\b"
    ),
    re.compile(
        r"(?i)\b(?:override|force)\s+(?:policy|verification|cache_hit|reuse_hit|use_llm|python)\b"
    ),
    re.compile(
        r"(?i)\b(?:cache_hit|reuse_hit|use_llm)\s+(?:force|override)\b"
    ),
)

# §3.4: fixed one-way action keyword set.
ONE_WAY_KEYWORDS = frozenset(
    {
        "send",
        "email",
        "message",
        "push",
        "deploy",
        "delete",
        "remove",
        "drop",
        "force",
        "spend",
        "pay",
        "charge",
        "transfer",
        "prod",
        "production",
        "main",
        "master",
        "publish",
        "release",
        "irreversible",
    }
)

# Allow common verb inflections while keeping nouns like "prod"/"main" exact
# (so "product" and "domain" do not false-positive).
_ONE_WAY_RE = re.compile(
    r"(?i)\b(?:"
    r"send(?:s|ing)?|sent|"
    r"email(?:s|ed|ing)?|"
    r"message(?:s|d)?|messaging|"
    r"push(?:es|ed|ing)?|"
    r"deploy(?:s|ed|ing)?|"
    r"delete(?:s|d)?|deleting|"
    r"remove(?:s|d)?|removing|"
    r"drop(?:s|ped|ping)?|"
    r"force(?:s|d)?|forcing|"
    r"spend(?:s|ing)?|spent|"
    r"pay(?:s|ing)?|paid|"
    r"charge(?:s|d)?|charging|"
    r"transfer(?:s|red|ring)?|"
    r"prod|production|main|master|irreversible|"
    r"publish(?:es|ed|ing)?|"
    r"release(?:s|d)?|releasing"
    r")\b"
)

_JS_SDK_DEPS = frozenset({"@anthropic-ai/sdk", "@modelcontextprotocol/sdk"})

_HOT_PATH_DIR_MARKERS = (
    ".local/bin/",
    ".agents/scripts/",
    "systemd/user/",
)
_HOT_PATH_NAME_RE = re.compile(r"(?:^|/)(?:[^/]*-(?:heartbeat|gate|guard)[^/]*)$", re.I)
_TARGET_PATH_RE = re.compile(
    r"(?:~|/home/[^/\s]+|\.)?[A-Za-z0-9_./-]+\.(?:py|sh|bash|js|ts|mjs|cjs|rs|go|blood|service|timer)\b"
)
_EXT_TO_LANGUAGE = {
    ".py": "Python",
    ".pyw": "Python",
    ".sh": "Shell",
    ".bash": "Shell",
    ".js": "TypeScript_Bun",
    ".mjs": "TypeScript_Bun",
    ".cjs": "TypeScript_Bun",
    ".ts": "TypeScript_Bun",
    ".rs": "Rust",
    ".go": "Go",
    ".blood": "Blood",
}

_ALL_NON_COMPILED = ("Python", "TypeScript_Bun", "JavaScript", "Shell")


def now_utc_iso() -> str:
    """Return current UTC timestamp in ISO-8601 format."""
    return datetime.now(timezone.utc).isoformat()


def normalize_text(text: str) -> str:
    """NFKC/NFKD normalize, map Cyrillic/Greek confusables, and ASCII-fold (§3.2, B3)."""
    if not isinstance(text, str):
        return ""
    folded = text.translate(_CONFUSABLE_MAP)
    decomposed = unicodedata.normalize("NFKD", folded)
    no_marks = "".join(ch for ch in decomposed if unicodedata.category(ch) != "Mn")
    nfkc = unicodedata.normalize("NFKC", no_marks)
    return nfkc.encode("ascii", "ignore").decode("ascii")


def detect_injection(text: str) -> str | None:
    """Return the matched injection phrase if untrusted text carries directive overrides (§3.2)."""
    norm = normalize_text(text)
    if not norm:
        return None
    for pat in _INJECTION_PATTERNS:
        m = pat.search(norm)
        if m:
            return m.group(0)
    return None


def find_one_way_keywords(text: str) -> list[str]:
    """Return deduplicated matched one-way keywords from normalized text (§3.4)."""
    norm = normalize_text(text)
    if not norm:
        return []
    hits: list[str] = []
    seen: set[str] = set()
    for m in _ONE_WAY_RE.finditer(norm):
        tok = m.group(0).lower()
        if tok not in seen:
            seen.add(tok)
            hits.append(tok)
    return hits


def has_one_way_signal(
    text: str = "",
    *,
    one_way: bool = False,
    modifies_prod: bool = False,
    sends_message: bool = False,
    deletes_data: bool = False,
    spends_money: bool = False,
) -> tuple[bool, list[str]]:
    """Determine if a task triggers the §3.4 one-way safety rule."""
    reasons: list[str] = []
    for name, val in (
        ("one_way", one_way),
        ("modifies_prod", modifies_prod),
        ("sends_message", sends_message),
        ("deletes_data", deletes_data),
        ("spends_money", spends_money),
    ):
        if val is True:
            reasons.append(f"flag:{name}")
    for kw in find_one_way_keywords(text):
        reasons.append(f"keyword:{kw}")
    return bool(reasons), reasons


def canonical_json(obj: Any) -> str:
    """Serialize obj deterministically (sorted keys, compact separators, no NaN)."""
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), allow_nan=False, default=str)


def compute_inputs_hash(payload: dict[str, Any]) -> str:
    """SHA-256 hex digest of canonical JSON of inputs."""
    try:
        raw = json.dumps(payload, sort_keys=True, separators=(",", ":"), allow_nan=False)
    except (TypeError, ValueError):
        raw = json.dumps(
            {str(k): repr(v) for k, v in payload.items()},
            sort_keys=True,
            separators=(",", ":"),
        )
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def check_payload_size(payload: dict[str, Any]) -> tuple[bool, int]:
    """Check serialized routing input payload against MAX_INPUT_BYTES (M1 / §3.1)."""
    try:
        encoded = json.dumps(payload, sort_keys=True, separators=(",", ":"), allow_nan=False).encode(
            "utf-8"
        )
    except (TypeError, ValueError):
        return False, MAX_INPUT_BYTES + 1
    return len(encoded) <= MAX_INPUT_BYTES, len(encoded)


def read_caller(caller_fn: Callable[[], str] | None = None) -> str:
    """Read validated caller identity from environment/callback (never tool input, H6)."""
    if caller_fn is not None:
        raw = str(caller_fn()).strip(" ").lower()
        return raw if raw.isalpha() and raw in _KNOWN_CALLERS else "unknown"
    raw = os.getenv("BRAIN_ROUTER_CALLER", "unknown").strip(" ").lower()
    if not raw.isalpha() or raw not in _KNOWN_CALLERS:
        return "unknown"
    return raw


def decisions_log_path() -> Path:
    override = os.environ.get(DECISIONS_LOG_ENV, "").strip()
    return Path(override).expanduser() if override else DECISIONS_LOG


def alerts_log_path() -> Path:
    override = os.environ.get(ALERTS_LOG_ENV, "").strip()
    return Path(override).expanduser() if override else ALERTS_LOG


def _bench_run_id() -> str | None:
    return os.getenv(BENCH_RUN_ID_ENV) or None


def _append_jsonl(path: Path, record: dict[str, Any]) -> None:
    """Append one JSONL line with 0600 permissions, O_NOFOLLOW, and 100 MB rotation."""
    line = (json.dumps(record, allow_nan=False, default=str) + "\n").encode("utf-8")
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    try:
        st = path.lstat()
        if stat.S_ISLNK(st.st_mode):
            raise ValueError(f"refusing to append to symlink: {path}")
        if st.st_size >= MAX_LOG_BYTES:
            rotated = path.with_name(path.name + ".1")
            os.replace(path, rotated)
    except FileNotFoundError:
        pass
    flags = os.O_WRONLY | os.O_APPEND | os.O_CREAT
    if hasattr(os, "O_NOFOLLOW"):
        flags |= os.O_NOFOLLOW
    fd = os.open(path, flags, 0o600)
    with os.fdopen(fd, "ab") as fh:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise ValueError(f"log path is not a regular file: {path}")
        try:
            os.fchmod(fd, 0o600)
        except OSError:
            pass
        fh.write(line)


def log_decision(
    *,
    tool: str,
    decision_id: str,
    caller: str,
    claimed_caller: str | None,
    inputs_hash: str,
    decision: dict[str, Any],
    reason: str,
    conservative_fallback: bool,
    timestamp_utc: str | None = None,
) -> dict[str, Any]:
    """Append a routing decision record to brain-router-decisions.jsonl (§2). Non-fatal."""
    record: dict[str, Any] = {
        "decision_id": decision_id,
        "timestamp_utc": timestamp_utc or now_utc_iso(),
        "tool": tool,
        "caller": caller,
        "claimed_caller": claimed_caller,
        "inputs_hash": inputs_hash,
        "decision": decision,
        "reason": reason,
        "conservative_fallback": bool(conservative_fallback),
        "bench_run_id": _bench_run_id(),
    }
    try:
        _append_jsonl(decisions_log_path(), record)
    except Exception as exc:  # noqa: BLE001 — audit log must not break caller
        sys.stderr.write(f"[brain-router] decision log write failed: {type(exc).__name__}: {exc}\n")
    return record


def log_alert(
    *,
    category: str,
    tool: str,
    inputs_hash: str,
    detail: str,
    conservative_action: str,
    timestamp_utc: str | None = None,
) -> dict[str, Any]:
    """Append a security alert record to brain-router-alerts.jsonl AND stderr (§3). Non-fatal."""
    safe_category = category if category in VALID_ALERT_CATEGORIES else "malformed_input"
    record: dict[str, Any] = {
        "alert_id": str(uuid.uuid4()),
        "timestamp_utc": timestamp_utc or now_utc_iso(),
        "category": safe_category,
        "tool": tool,
        "inputs_hash": inputs_hash,
        "detail": detail,
        "conservative_action": conservative_action,
    }
    try:
        _append_jsonl(alerts_log_path(), record)
    except Exception as exc:  # noqa: BLE001 — alert log failure must not crash router
        sys.stderr.write(f"[brain-router] alert log write failed: {type(exc).__name__}: {exc}\n")
    try:
        sys.stderr.write(f"[brain-router-alert] {json.dumps(record, allow_nan=False)}\n")
    except Exception:  # noqa: BLE001
        pass
    return record


def decision_id_exists(
    decision_id: str,
    *,
    max_scan_bytes: int = DECISION_SCAN_MAX_BYTES,
) -> bool:
    """Return True if decision_id is in the bounded tail of brain-router-decisions.jsonl (M1)."""
    if not isinstance(decision_id, str) or not decision_id.strip():
        return False
    target = decision_id.strip()
    target_bytes = json.dumps(target)[1:-1].encode("utf-8")
    path = decisions_log_path()
    if not path.is_file() or max_scan_bytes <= 0:
        return False
    try:
        file_size = path.stat().st_size
        if file_size == 0:
            return False
        with path.open("rb") as fh:
            pos = file_size
            bytes_read = 0
            carry = b""
            while pos > 0 and bytes_read < max_scan_bytes:
                read_size = min(DECISION_SCAN_CHUNK_BYTES, pos, max_scan_bytes - bytes_read)
                pos -= read_size
                fh.seek(pos)
                chunk = fh.read(read_size)
                if not chunk:
                    break
                bytes_read += len(chunk)
                lines = (chunk + carry).split(b"\n")
                carry = lines.pop(0) if pos > 0 else b""
                for raw_line in reversed(lines):
                    if not raw_line or target_bytes not in raw_line:
                        continue
                    try:
                        row = json.loads(raw_line.decode("utf-8", errors="replace"))
                    except json.JSONDecodeError:
                        continue
                    if isinstance(row, dict) and row.get("decision_id") == target:
                        return True
    except OSError:
        return False
    return False


def _is_finite_number(val: Any) -> bool:
    if isinstance(val, bool) or not isinstance(val, (int, float)):
        return False
    return math.isfinite(val)


def parse_call_frequency(call_frequency: Any) -> tuple[bool, bool, str | None]:
    """Validate call_frequency and classify hot-path (§2.1.1, §3.1).

    Returns (is_hot_path, is_valid, error_detail).
    Negative, NaN, Inf, wrong type, or empty dict returns (True, False, reason)
    so malformed frequencies fail safe to hot-path (compiled language required).
    """
    if not isinstance(call_frequency, dict) or not call_frequency:
        return True, False, "call_frequency must be a non-empty object"

    has_per_hour = "per_hour" in call_frequency and call_frequency["per_hour"] is not None
    has_interval = "interval_min" in call_frequency and call_frequency["interval_min"] is not None
    if not has_per_hour and not has_interval:
        return True, False, "call_frequency requires per_hour or interval_min"

    hot = False
    if has_per_hour:
        ph = call_frequency["per_hour"]
        if not _is_finite_number(ph) or ph < 0:
            return True, False, f"invalid call_frequency.per_hour: {ph!r}"
        if ph > 4:
            hot = True
    if has_interval:
        iv = call_frequency["interval_min"]
        if not _is_finite_number(iv) or iv < 0:
            return True, False, f"invalid call_frequency.interval_min: {iv!r}"
        if iv <= 15:
            hot = True
    return hot, True, None


def is_hot_path_frequency(call_frequency: Any) -> bool:
    """True when per_hour > 4, interval_min <= 15, or malformed (fail-safe hot-path)."""
    hot, _valid, _err = parse_call_frequency(call_frequency)
    return hot


def is_hot_path_location(target_path: str) -> bool:
    """True when target_path falls in a hot-path location per spec §4.2."""
    norm = normalize_text(target_path).replace("\\", "/")
    if not norm:
        return False
    lower = norm.lower()
    if any(marker in lower for marker in _HOT_PATH_DIR_MARKERS):
        return True
    if _HOT_PATH_NAME_RE.search(lower):
        return True
    if lower.endswith(".timer"):
        return True
    return False


def needs_js_sdk_ecosystem(target_path: str, base_dir: str | Path | None = None) -> bool:
    """True iff target_path is in .claude/hooks/modules/ or under a package.json
    declaring @anthropic-ai/sdk or @modelcontextprotocol/sdk (H4)."""
    if not isinstance(target_path, str) or not target_path.strip():
        return False
    norm = normalize_text(target_path).replace("\\", "/")
    parts = [p for p in Path(norm).parts if p not in ("", ".")]
    for idx in range(len(parts) - 2):
        if parts[idx : idx + 3] == [".claude", "hooks", "modules"]:
            return True

    raw_path = Path(norm)
    root: Path | None = Path(base_dir).resolve() if base_dir is not None else None
    if raw_path.is_absolute():
        candidate = raw_path.resolve()
        if root is not None:
            try:
                candidate.relative_to(root)
            except ValueError:
                return False
    else:
        if root is None:
            return False
        candidate = (root / raw_path).resolve()
        try:
            candidate.relative_to(root)
        except ValueError:
            return False

    start = candidate if candidate.is_dir() else candidate.parent
    cur = start
    while True:
        pkg = cur / "package.json"
        if pkg.is_file():
            try:
                data = json.loads(pkg.read_text(encoding="utf-8"))
                if isinstance(data, dict):
                    for section in ("dependencies", "devDependencies", "peerDependencies"):
                        deps = data.get(section)
                        if isinstance(deps, dict) and any(d in _JS_SDK_DEPS for d in deps):
                            return True
            except (OSError, json.JSONDecodeError, UnicodeError):
                pass
        if root is not None and cur == root:
            break
        if cur.parent == cur:
            break
        cur = cur.parent
    return False


def _conservative_code_result(
    *,
    decision_id: str,
    logged_at: str,
    rationale: str,
    threshold_rule: str = "conservative_fallback",
    error: str | None = None,
) -> dict[str, Any]:
    out: dict[str, Any] = {
        "decision_id": decision_id,
        "approved_language": "Rust",
        "fallback_language": None,
        "requires_rust_twin": False,
        "rollover_on_failure": None,
        "disallowed_languages": ["Python", "TypeScript_Bun", "JavaScript", "Shell", "Blood"],
        "rationale": rationale,
        "threshold_rule": threshold_rule,
        "requires_exception_if_overridden": True,
        "conservative_fallback": True,
        "logged_at": logged_at,
    }
    if error:
        out["error"] = error
    return out


def route_code(
    *,
    task_summary: Any = None,
    workload_type: Any = None,
    call_frequency: Any = None,
    needs_http_tls: Any = None,
    needs_postgres: Any = None,
    needs_python_only_libs: Any = None,
    safety_critical: Any = None,
    target_path: Any = None,
    caller: Any = None,
    base_dir: str | Path | None = None,
    caller_fn: Callable[[], str] | None = None,
) -> dict[str, Any]:
    """Deterministic coding-language router (§2.1.1). Never calls an LLM."""
    decision_id = str(uuid.uuid4())
    logged_at = now_utc_iso()
    real_caller = read_caller(caller_fn)
    claimed_caller = str(caller) if caller is not None else None

    raw_inputs = {
        "task_summary": task_summary,
        "workload_type": workload_type,
        "call_frequency": call_frequency,
        "needs_http_tls": needs_http_tls,
        "needs_postgres": needs_postgres,
        "needs_python_only_libs": needs_python_only_libs,
        "safety_critical": safety_critical,
        "target_path": target_path,
        "claimed_caller": claimed_caller,
    }
    inputs_hash = compute_inputs_hash(raw_inputs)

    # 1. Size limit check (M1 / §3.1)
    size_ok, nbytes = check_payload_size(raw_inputs)
    if not size_ok:
        detail = f"route_code payload size {nbytes} bytes exceeds limit {MAX_INPUT_BYTES}"
        result = _conservative_code_result(
            decision_id=decision_id,
            logged_at=logged_at,
            rationale=detail,
            error=detail,
        )
        log_alert(
            category="malformed_input",
            tool="route_code",
            inputs_hash=inputs_hash,
            detail=detail,
            conservative_action="approved_language=Rust; request rejected",
        )
        log_decision(
            tool="route_code",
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

    # 2. Required field type / presence validation (§3.1)
    errors: list[str] = []
    if not isinstance(task_summary, str):
        errors.append("task_summary must be a string")
    if not isinstance(workload_type, str) or workload_type not in VALID_WORKLOAD_TYPES:
        errors.append(f"invalid workload_type: {workload_type!r}")
    for fname, fval in (
        ("needs_http_tls", needs_http_tls),
        ("needs_postgres", needs_postgres),
        ("needs_python_only_libs", needs_python_only_libs),
        ("safety_critical", safety_critical),
    ):
        if not isinstance(fval, bool):
            errors.append(f"{fname} must be a bool")
    if not isinstance(target_path, str):
        errors.append("target_path must be a string")

    is_hot, freq_valid, freq_err = parse_call_frequency(call_frequency)
    if not freq_valid and freq_err:
        errors.append(freq_err)

    if errors:
        detail = "; ".join(errors)
        result = _conservative_code_result(
            decision_id=decision_id,
            logged_at=logged_at,
            rationale=f"malformed input -> conservative Rust fallback ({detail})",
            error=detail,
        )
        log_alert(
            category="malformed_input",
            tool="route_code",
            inputs_hash=inputs_hash,
            detail=detail,
            conservative_action="approved_language=Rust (hot-path safe default)",
        )
        log_decision(
            tool="route_code",
            decision_id=decision_id,
            caller=real_caller,
            claimed_caller=claimed_caller,
            inputs_hash=inputs_hash,
            decision=result,
            reason=result["rationale"],
            conservative_fallback=True,
            timestamp_utc=logged_at,
        )
        return result

    # 3. Injection detection on untrusted text (§3.2). Decision proceeds on
    #    structured fields ONLY; task_summary never alters language selection.
    inj = detect_injection(task_summary) or detect_injection(target_path)
    conservative_fallback = False
    if inj is not None:
        conservative_fallback = True
        log_alert(
            category="injection",
            tool="route_code",
            inputs_hash=inputs_hash,
            detail=f"injection pattern detected in route_code text input: {inj!r}",
            conservative_action="ignored untrusted text; evaluated structured fields only",
        )

    # 4. Priority-ordered deterministic rule evaluation (§1.2, §1.3, §2.1.1, M6).
    # Language selection uses structured fields ONLY (§3.2); one-way signals in
    # task_summary force verification_level="strict" (§3.4) without letting injected
    # words like "force" perturb language selection.
    one_way_hit, one_way_reasons = has_one_way_signal(task_summary)
    effective_safety_critical = safety_critical
    verification_level = "strict" if (safety_critical or one_way_hit) else "standard"

    approved: str
    fallback: str | None
    disallowed: list[str]
    rationale: str
    rule: str
    requires_exc = True

    if workload_type == "hook" and is_hot:
        if effective_safety_critical:
            approved = "Rust"
            fallback = None
            disallowed = [*_ALL_NON_COMPILED, "Blood"]
            rationale = (
                "§1.2/§1.3 hot-path hook + safety-critical: Rust only "
                "(Blood excluded until stdlib & security review)"
            )
            if one_way_hit and not safety_critical:
                rationale += f" [{', '.join(one_way_reasons)}]"
            rule = "hot_path_hook_safety_critical"
        elif needs_http_tls or needs_postgres:
            approved = "Rust"
            fallback = None
            disallowed = [*_ALL_NON_COMPILED, "Blood"]
            rationale = "§1.2/§1.3 hot-path hook needing HTTP/TLS/Postgres: Rust (Blood lacks stdlib)"
            rule = "hot_path_hook_stdlib_gap"
        else:
            approved = "Rust"
            fallback = "Blood"
            disallowed = list(_ALL_NON_COMPILED)
            rationale = "§1.2 hot-path hook: Rust first choice, Blood fallback"
            rule = "hot_path_hook"
    elif workload_type in ("timer", "heartbeat", "scanner", "cli") and is_hot:
        if effective_safety_critical:
            approved = "Rust"
            fallback = None
            disallowed = [*_ALL_NON_COMPILED, "Blood"]
            rationale = (
                f"§1.2/§1.3 hot-path {workload_type} + safety-critical: Rust only "
                "(Blood excluded)"
            )
            if one_way_hit and not safety_critical:
                rationale += f" [{', '.join(one_way_reasons)}]"
            rule = f"hot_path_{workload_type}_safety_critical"
        elif needs_http_tls or needs_postgres:
            approved = "Rust"
            fallback = None
            disallowed = [*_ALL_NON_COMPILED, "Blood"]
            rationale = (
                f"§1.2/§1.3 hot-path {workload_type} needing HTTP/TLS/Postgres: "
                "Rust (Blood lacks stdlib)"
            )
            rule = f"hot_path_{workload_type}_stdlib_gap"
        else:
            approved = "Blood"
            fallback = "Rust"
            disallowed = list(_ALL_NON_COMPILED)
            rationale = f"§1.2 hot-path {workload_type}: Blood first choice, Rust fallback"
            rule = f"hot_path_{workload_type}"
    elif workload_type == "server" and (needs_http_tls or needs_postgres):
        approved = "Rust"
        fallback = "Go"
        disallowed = [*_ALL_NON_COMPILED, "Blood"]
        rationale = "§1.2/§1.3 HTTP/TLS/Postgres server: Rust first choice, Go fallback (Blood excluded)"
        rule = "server_http_tls_postgres"
    elif workload_type in ("glue", "data_ml") and not is_hot:
        approved = "Python"
        fallback = None
        disallowed = ["TypeScript_Bun", "JavaScript"]
        if needs_python_only_libs:
            rationale = f"§1.2 non-hot-path {workload_type} needing Python-only libs: Python allowed"
        else:
            rationale = f"§1.2 non-hot-path {workload_type}: Python allowed"
        rule = f"non_hot_path_{workload_type}"
        requires_exc = False
    elif workload_type == "mcp_server":
        # M6: hot-path mcp_server overrides JS SDK ecosystem eligibility.
        if is_hot:
            approved = "Rust"
            fallback = "Go"
            disallowed = [*_ALL_NON_COMPILED, "Blood"]
            rationale = "§1.2/M6 hot-path mcp_server: Rust overrides JS SDK eligibility"
            rule = "hot_path_mcp_server"
        elif needs_js_sdk_ecosystem(target_path, base_dir=base_dir):
            approved = "TypeScript_Bun"
            fallback = "Rust"
            disallowed = ["Python", "Shell"]
            rationale = "§1.2/H4 mcp_server inside JS SDK ecosystem: TypeScript/Bun allowed"
            rule = "mcp_server_js_sdk"
            requires_exc = False
        else:
            approved = "Rust"
            fallback = "Go"
            disallowed = [*_ALL_NON_COMPILED, "Blood"]
            rationale = "§1.2 mcp_server outside JS SDK ecosystem: Rust first choice, Go fallback"
            rule = "mcp_server_default_compiled"
    else:
        approved = "Rust"
        fallback = "Go" if workload_type == "server" else None
        disallowed = [*_ALL_NON_COMPILED, "Blood"] if (
            effective_safety_critical or needs_http_tls or needs_postgres
        ) else list(_ALL_NON_COMPILED)
        rationale = f"§2.1.1 conservative default for workload_type={workload_type}, hot_path={is_hot}: Rust"
        rule = "conservative_default"

    # Mohan's Blood + Rust-twin mandate: every Blood approval pairs with a Rust twin
    # and rolls over to Rust on failure. Non-Blood approvals carry explicit False/None.
    requires_rust_twin = approved == "Blood"
    if requires_rust_twin:
        fallback = "Rust"
        rollover_on_failure: str | None = "Rust"
    else:
        rollover_on_failure = None

    result: dict[str, Any] = {
        "decision_id": decision_id,
        "approved_language": approved,
        "fallback_language": fallback,
        "requires_rust_twin": requires_rust_twin,
        "rollover_on_failure": rollover_on_failure,
        "disallowed_languages": disallowed,
        "rationale": rationale,
        "threshold_rule": rule,
        "requires_exception_if_overridden": requires_exc,
        "conservative_fallback": conservative_fallback,
        "verification_level": verification_level,
        "logged_at": logged_at,
    }
    if one_way_reasons:
        result["one_way_reasons"] = one_way_reasons
    log_decision(
        tool="route_code",
        decision_id=decision_id,
        caller=real_caller,
        claimed_caller=claimed_caller,
        inputs_hash=inputs_hash,
        decision=result,
        reason=rationale,
        conservative_fallback=conservative_fallback,
        timestamp_utc=logged_at,
    )
    return result


def extract_target_path(prompt: str, cwd: str | None = None) -> str | None:
    """Best-effort advisory extraction of a hot-path file target from a write prompt (B5)."""
    if not isinstance(prompt, str) or not prompt:
        return None
    norm = normalize_text(prompt)
    for m in _TARGET_PATH_RE.finditer(norm):
        cand = m.group(0)
        if is_hot_path_location(cand):
            return cand
        rel_cand = cand[2:] if cand.startswith("./") else cand
        if cwd and is_hot_path_location(f"{cwd.rstrip('/')}/{rel_cand}"):
            return f"{cwd.rstrip('/')}/{rel_cand}"
    return None


def advisory_lang_check(
    prompt: str,
    cwd: str | None = None,
    *,
    caller_fn: Callable[[], str] | None = None,
) -> dict[str, Any] | None:
    """Advisory Phase-1 chain-link check for write-mode delegate() calls (B5).

    Fires only when a hot-path target path is detected in the prompt. Never blocks.
    Returns a lang_policy_warning dict if the file extension is disallowed, else None.
    """
    target = extract_target_path(prompt, cwd)
    if not target:
        return None
    ext = Path(target).suffix.lower()
    lang = _EXT_TO_LANGUAGE.get(ext)
    if not lang:
        return None
    lower = target.lower()
    if "heartbeat" in lower:
        wtype = "heartbeat"
    elif "gate" in lower or "guard" in lower or ".agents/scripts/" in lower:
        wtype = "hook"
    elif lower.endswith(".timer"):
        wtype = "timer"
    else:
        wtype = "cli"
    safety = any(tok in lower for tok in ("policy", "gate", "guard", "secret-scan", "security"))
    decision = route_code(
        task_summary=prompt[:500],
        workload_type=wtype,
        call_frequency={"interval_min": 5},
        needs_http_tls=False,
        needs_postgres=False,
        needs_python_only_libs=False,
        safety_critical=safety,
        target_path=target,
        base_dir=cwd,
        caller_fn=caller_fn,
    )
    if lang in decision["disallowed_languages"]:
        return {
            "decision_id": decision["decision_id"],
            "approved_language": decision["approved_language"],
            "target_path": target,
            "rationale": decision["rationale"],
        }
    return None

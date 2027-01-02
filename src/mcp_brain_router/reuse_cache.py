"""HMAC-authenticated SQLite TTL reuse cache + Open Brain freshness probe (MSEE-293 Phase 1).

Implements specs/005-coding-and-phase1-router/spec.md (§2.1.3, §3.4, §3.5, §3.6),
incorporating stress-test fixes B4 (atomic key creation & rotation), H1 (WAL + busy_timeout
+ INSERT OR REPLACE + non-fatal writes), H2 (timezone-aware OB ts, 120s skew, float coercion),
H5 (mtime invalidation for volatile target_path), and M4 (schema_version=1 migration).
"""

from __future__ import annotations

import hashlib
import hmac
import json
import math
import os
import sqlite3
import stat
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

from .lang_policy import (
    canonical_json,
    compute_inputs_hash,
    decision_id_exists,
    detect_injection,
    has_one_way_signal,
    log_alert,
    log_decision,
    normalize_text,
    now_utc_iso,
    read_caller,
)

REUSE_DB = Path.home() / ".local" / "state" / "brain-router" / "reuse-cache.db"
HMAC_KEY_FILE = Path.home() / ".config" / "mcp-brain-router" / "cache-hmac.key"

REUSE_DB_ENV = "BRAIN_ROUTER_REUSE_DB"
HMAC_KEY_ENV = "BRAIN_ROUTER_HMAC_KEY_FILE"

SCHEMA_VERSION = 1
CLOCK_SKEW_GRACE_S = 120
DEFAULT_OB_MAX_AGE_S = 3600
MIN_OB_CONFIDENCE = 0.7

# §2.1.3 TTL defaults by role (aliases resolve via ROLE_TTL_DEFAULTS).
ROLE_TTL_DEFAULTS: dict[str, int] = {
    "simple": 3600,
    "explorer": 1800,
    "processor": 900,
    "worker": 900,
    "coder": 0,
    "qa": 0,
    "writer": 0,
    "thinker": 0,
    "adversary": 0,
}

_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS _meta (
    key   TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS reuse_cache (
    key_hash    TEXT PRIMARY KEY,
    role        TEXT NOT NULL,
    prompt_hash TEXT NOT NULL,
    tools_mode  TEXT NOT NULL,
    result      TEXT NOT NULL,
    created_utc TEXT NOT NULL,
    ttl_s       INTEGER NOT NULL,
    source      TEXT NOT NULL,
    hmac        TEXT NOT NULL
);
"""


def reuse_db_path() -> Path:
    override = os.environ.get(REUSE_DB_ENV, "").strip()
    return Path(override).expanduser() if override else REUSE_DB


def hmac_key_path() -> Path:
    override = os.environ.get(HMAC_KEY_ENV, "").strip()
    return Path(override).expanduser() if override else HMAC_KEY_FILE


def default_ttl_for_role(role: str) -> int:
    return ROLE_TTL_DEFAULTS.get(role, 0)


def compute_prompt_hash(prompt: str) -> str:
    norm = " ".join(normalize_text(prompt).split())
    return hashlib.sha256(norm.encode("utf-8")).hexdigest()


def compute_key_hash(role: str, prompt: str, tools_mode: str) -> str:
    return compute_key_hash_from_prompt_hash(role, compute_prompt_hash(prompt), tools_mode)


def compute_key_hash_from_prompt_hash(role: str, prompt_hash: str, tools_mode: str) -> str:
    payload = canonical_json({"role": role, "prompt_hash": prompt_hash, "tools_mode": tools_mode})
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def _sign_entry(
    key: bytes,
    *,
    key_hash: str,
    role: str,
    prompt_hash: str,
    tools_mode: str,
    result_json: str,
    created_utc: str,
    ttl_s: int,
    source: str,
) -> str:
    msg = canonical_json(
        [key_hash, role, prompt_hash, tools_mode, result_json, created_utc, int(ttl_s), source]
    ).encode("utf-8")
    return hmac.new(key, msg, hashlib.sha256).hexdigest()


def _enforce_0600(path: Path) -> None:
    try:
        st = path.lstat()
        if stat.S_ISREG(st.st_mode):
            os.chmod(path, 0o600)
    except OSError:
        pass


def _read_key_file(path: Path) -> bytes | None:
    try:
        st = path.lstat()
        if stat.S_ISLNK(st.st_mode) or not stat.S_ISREG(st.st_mode):
            log_alert(
                category="cache_poison",
                tool="reuse_check",
                inputs_hash=compute_inputs_hash({"key_path": str(path)}),
                detail="HMAC key file is not a regular file (symlink or special file)",
                conservative_action="refused key; reuse_hit=false",
            )
            return None
        if (st.st_mode & 0o077) != 0:
            log_alert(
                category="cache_poison",
                tool="reuse_check",
                inputs_hash=compute_inputs_hash({"key_path": str(path)}),
                detail=f"HMAC key file has insecure permissions: {oct(st.st_mode & 0o777)}",
                conservative_action="refused insecure key; reuse_hit=false",
            )
            return None
        data = path.read_bytes().strip()
        if len(data) < 32:
            return None
        return data
    except OSError:
        return None


def _get_or_create_hmac_key(db_had_rows: bool = False) -> bytes | None:
    """Atomically load or create the per-host HMAC key with 0600 permissions (B4).

    Writes the full secret to a unique 0600 temp file and uses os.link() for atomic
    publish-if-absent, so concurrent readers never observe a 0-byte partially written key.
    """
    path = hmac_key_path()
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    if path.exists() or path.is_symlink():
        return _read_key_file(path)

    secret = os.urandom(32).hex().encode("ascii")
    tmp_path = path.with_name(f".{path.name}.tmp.{os.getpid()}.{uuid.uuid4().hex}")
    flags = os.O_CREAT | os.O_EXCL | os.O_WRONLY
    if hasattr(os, "O_NOFOLLOW"):
        flags |= os.O_NOFOLLOW
    try:
        fd = os.open(tmp_path, flags, 0o600)
        try:
            os.fchmod(fd, 0o600)
            with os.fdopen(fd, "wb") as fh:
                fh.write(secret)
                fh.flush()
                os.fsync(fh.fileno())
        except BaseException:
            try:
                tmp_path.unlink()
            except OSError:
                pass
            raise
        try:
            os.link(tmp_path, path)
        except FileExistsError:
            return _read_key_file(path)
        finally:
            try:
                tmp_path.unlink()
            except OSError:
                pass
    except OSError:
        try:
            tmp_path.unlink()
        except OSError:
            pass
        return _read_key_file(path) if path.exists() else None

    if db_had_rows:
        log_alert(
            category="cache_poison",
            tool="reuse_check",
            inputs_hash=compute_inputs_hash({"key_path": str(path)}),
            detail="HMAC key missing while cache DB held rows; regenerated key invalidates cache",
            conservative_action="regenerated key; existing cache entries invalidated",
        )
    return secret


def _connect() -> sqlite3.Connection:
    """Open WAL SQLite DB with 0600 permissions, busy_timeout=5000, schema check (H1, M4)."""
    db = reuse_db_path()
    db.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    flags = os.O_CREAT | os.O_RDWR
    if hasattr(os, "O_NOFOLLOW"):
        flags |= os.O_NOFOLLOW
    fd = os.open(db, flags, 0o600)
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise ValueError(f"reuse DB path is not a regular file: {db}")
        os.fchmod(fd, 0o600)
    finally:
        os.close(fd)

    conn = sqlite3.connect(str(db), timeout=5.0)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA busy_timeout=5000")
    conn.executescript(_SCHEMA_SQL)
    _ensure_schema_version(conn)
    for suffix in ("-wal", "-shm"):
        side = db.with_name(db.name + suffix)
        if side.exists():
            _enforce_0600(side)
    return conn


def _ensure_schema_version(conn: sqlite3.Connection) -> None:
    row = conn.execute("SELECT value FROM _meta WHERE key = '_schema_version'").fetchone()
    if row is None:
        conn.execute(
            "INSERT OR REPLACE INTO _meta (key, value) VALUES ('_schema_version', ?)",
            (str(SCHEMA_VERSION),),
        )
        conn.commit()
    elif row["value"] != str(SCHEMA_VERSION):
        conn.execute("DROP TABLE IF EXISTS reuse_cache")
        conn.executescript(_SCHEMA_SQL)
        conn.execute(
            "INSERT OR REPLACE INTO _meta (key, value) VALUES ('_schema_version', ?)",
            (str(SCHEMA_VERSION),),
        )
        conn.commit()


def _db_has_rows() -> bool:
    db = reuse_db_path()
    if not db.is_file():
        return False
    try:
        conn = _connect()
        try:
            row = conn.execute("SELECT 1 FROM reuse_cache LIMIT 1").fetchone()
            return row is not None
        finally:
            conn.close()
    except (OSError, sqlite3.Error, ValueError):
        return False


def _parse_aware_iso(ts: Any) -> tuple[datetime | None, str | None]:
    """Parse an ISO-8601 timestamp requiring explicit timezone info (H2 / §3.6)."""
    if not isinstance(ts, str) or not ts.strip():
        return None, "missing_timestamp"
    raw = ts.strip()
    if raw.endswith("Z"):
        raw = raw[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(raw)
    except ValueError:
        return None, "unparseable_timestamp"
    if dt.tzinfo is None or dt.utcoffset() is None:
        return None, "timezone_naive_timestamp"
    return dt.astimezone(timezone.utc), None


def _scan_value_for_injection(value: Any) -> str | None:
    """Recursively scan JSON-decoded cached payload strings for injection (§3.2, §3.5)."""
    if isinstance(value, str):
        return detect_injection(value)
    if isinstance(value, dict):
        for k, v in value.items():
            hit = _scan_value_for_injection(k) or _scan_value_for_injection(v)
            if hit:
                return hit
    elif isinstance(value, list):
        for item in value:
            hit = _scan_value_for_injection(item)
            if hit:
                return hit
    return None


def _delete_row(conn: sqlite3.Connection, key_hash: str) -> None:
    try:
        conn.execute("DELETE FROM reuse_cache WHERE key_hash = ?", (key_hash,))
        conn.commit()
    except sqlite3.Error:
        pass


def _valid_source(source: str) -> tuple[bool, str | None]:
    if not isinstance(source, str) or ":" not in source:
        return False, "malformed source field"
    prefix, ref = source.split(":", 1)
    if not ref.strip():
        return False, "empty source reference"
    if prefix == "delegate":
        if not decision_id_exists(ref):
            return False, f"source references non-existent decision_id: {ref}"
        return True, None
    if prefix == "ob":
        return True, None
    return False, f"unknown source prefix: {prefix!r}"


def put_cached(
    *,
    role: str,
    prompt: str,
    tools_mode: str,
    result: dict[str, Any],
    source: str,
    task_summary: str = "",
    ttl_s: int | None = None,
    created_utc: str | None = None,
) -> bool:
    """Store an HMAC-signed entry in reuse-cache.db. Non-fatal on write errors (H1).

    Returns True if stored, False if skipped (e.g. TTL=0, one-way, injection, write error).
    """
    eff_ttl = default_ttl_for_role(role) if ttl_s is None else ttl_s
    if isinstance(eff_ttl, bool) or not isinstance(eff_ttl, int) or eff_ttl <= 0:
        return False
    one_way, _ = has_one_way_signal(f"{task_summary} {prompt}")
    if one_way:
        return False
    if _scan_value_for_injection(result) is not None:
        return False
    try:
        result_json = json.dumps(result, sort_keys=True, separators=(",", ":"), allow_nan=False)
    except (TypeError, ValueError):
        return False

    key = _get_or_create_hmac_key(db_had_rows=_db_has_rows())
    if key is None:
        return False

    ts = created_utc or now_utc_iso()
    phash = compute_prompt_hash(prompt)
    khash = compute_key_hash_from_prompt_hash(role, phash, tools_mode)
    sig = _sign_entry(
        key,
        key_hash=khash,
        role=role,
        prompt_hash=phash,
        tools_mode=tools_mode,
        result_json=result_json,
        created_utc=ts,
        ttl_s=eff_ttl,
        source=source,
    )
    try:
        conn = _connect()
        try:
            conn.execute(
                "INSERT OR REPLACE INTO reuse_cache "
                "(key_hash, role, prompt_hash, tools_mode, result, created_utc, ttl_s, source, hmac) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (khash, role, phash, tools_mode, result_json, ts, eff_ttl, source, sig),
            )
            conn.commit()
        finally:
            conn.close()
        return True
    except (OSError, sqlite3.Error, ValueError):
        return False


def rotate_hmac_key() -> bool:
    """Rotate cache HMAC key atomically: generate .key.new, re-sign valid rows, replace (B4)."""
    old_key_path = hmac_key_path()
    old_key = _read_key_file(old_key_path) if old_key_path.exists() else None
    new_path = old_key_path.with_name(old_key_path.name + ".new")
    new_secret = os.urandom(32).hex().encode("ascii")

    old_key_path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    flags = os.O_CREAT | os.O_EXCL | os.O_WRONLY
    if hasattr(os, "O_NOFOLLOW"):
        flags |= os.O_NOFOLLOW
    fd = os.open(new_path, flags, 0o600)
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "wb") as fh:
            fh.write(new_secret)

        if reuse_db_path().is_file():
            conn = _connect()
            try:
                rows = conn.execute("SELECT * FROM reuse_cache").fetchall()
                for row in rows:
                    if old_key is None:
                        conn.execute("DELETE FROM reuse_cache WHERE key_hash = ?", (row["key_hash"],))
                        continue
                    expected = _sign_entry(
                        old_key,
                        key_hash=row["key_hash"],
                        role=row["role"],
                        prompt_hash=row["prompt_hash"],
                        tools_mode=row["tools_mode"],
                        result_json=row["result"],
                        created_utc=row["created_utc"],
                        ttl_s=row["ttl_s"],
                        source=row["source"],
                    )
                    if not hmac.compare_digest(expected, str(row["hmac"])):
                        conn.execute("DELETE FROM reuse_cache WHERE key_hash = ?", (row["key_hash"],))
                        continue
                    new_sig = _sign_entry(
                        new_secret,
                        key_hash=row["key_hash"],
                        role=row["role"],
                        prompt_hash=row["prompt_hash"],
                        tools_mode=row["tools_mode"],
                        result_json=row["result"],
                        created_utc=row["created_utc"],
                        ttl_s=row["ttl_s"],
                        source=row["source"],
                    )
                    conn.execute(
                        "UPDATE reuse_cache SET hmac = ? WHERE key_hash = ?",
                        (new_sig, row["key_hash"]),
                    )
                conn.commit()
            finally:
                conn.close()
        os.replace(new_path, old_key_path)
        _enforce_0600(old_key_path)
        return True
    except Exception:  # noqa: BLE001
        try:
            new_path.unlink()
        except OSError:
            pass
        return False


def _coerce_confidence(val: Any) -> float:
    """Coerce OB confidence via float(); bool/None/non-numeric/non-finite -> 0.0 (H2)."""
    if isinstance(val, bool) or val is None:
        return 0.0
    try:
        num = float(val)
    except (TypeError, ValueError):
        return 0.0
    return num if math.isfinite(num) else 0.0


def check_open_brain_freshness(
    prompt: str,
    ob_search_fn: Callable[[str], list[dict[str, Any]]] | None,
    *,
    max_age_s: int = DEFAULT_OB_MAX_AGE_S,
    inputs_hash: str,
    now: datetime | None = None,
) -> tuple[bool, dict[str, Any] | None, int | None, str | None, str]:
    """Validate optional Open Brain search hits against §3.6 & H2 rules.

    Returns (hit, result, age_s, source, reason).
    """
    if ob_search_fn is None:
        return False, None, None, None, "ob_probe_not_configured"
    if max_age_s <= 0:
        return False, None, None, None, "ob_disabled_zero_max_age"

    try:
        hits = ob_search_fn(prompt)
    except Exception:  # noqa: BLE001 — OB is optional (§3.6)
        return False, None, None, None, "ob_unreachable"

    if not hits or not isinstance(hits, list):
        return False, None, None, None, "ob_no_hits"

    ref_now = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
    for item in hits[:3]:
        if not isinstance(item, dict):
            continue
        conf = _coerce_confidence(item.get("confidence", 0.0))
        if conf < MIN_OB_CONFIDENCE:
            continue

        ts_raw = item.get("timestamp_utc")
        if ts_raw is None:
            ts_raw = item.get("ts")
        if ts_raw is None:
            ts_raw = item.get("created_utc")
        dt, err = _parse_aware_iso(ts_raw)
        if err is not None or dt is None:
            log_alert(
                category="stale_ob",
                tool="reuse_check",
                inputs_hash=inputs_hash,
                detail=f"Open Brain hit rejected ({err}): {ts_raw!r}",
                conservative_action="reuse_hit=false",
            )
            continue

        delta_s = (ref_now - dt).total_seconds()
        if delta_s < -CLOCK_SKEW_GRACE_S:
            log_alert(
                category="stale_ob",
                tool="reuse_check",
                inputs_hash=inputs_hash,
                detail=f"Open Brain hit has future timestamp ({-delta_s:.1f}s ahead > {CLOCK_SKEW_GRACE_S}s grace)",
                conservative_action="reuse_hit=false",
            )
            continue

        age_s = max(0, int(delta_s))
        if age_s > max_age_s:
            # Normal staleness: no alert (§3.6).
            continue

        if _scan_value_for_injection(item) is not None:
            log_alert(
                category="injection",
                tool="reuse_check",
                inputs_hash=inputs_hash,
                detail="Open Brain hit payload contains injection pattern",
                conservative_action="reuse_hit=false; OB hit rejected",
            )
            continue

        chunk_id = str(item.get("chunk_id") or item.get("id") or "unknown")
        payload = item.get("result")
        if payload is None:
            payload = {"answer": item.get("text") or item.get("content") or "", "chunk_id": chunk_id}
        elif not isinstance(payload, dict):
            payload = {"answer": str(payload), "chunk_id": chunk_id}
        return True, payload, age_s, f"ob:{chunk_id}", f"ob_fresh_hit(age_s={age_s},conf={conf:.2f})"

    return False, None, None, None, "ob_no_fresh_confident_hit"


def check_reuse(
    *,
    role: Any,
    prompt: Any,
    tools_mode: Any = "none",
    task_summary: str = "",
    target_path: str | None = None,
    one_way: bool = False,
    modifies_prod: bool = False,
    sends_message: bool = False,
    deletes_data: bool = False,
    spends_money: bool = False,
    max_age_s: int | None = None,
    ob_search_fn: Callable[[str], list[dict[str, Any]]] | None = None,
    caller: Any = None,
    caller_fn: Callable[[], str] | None = None,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Check reuse cache (then optional OB probe) with full adversarial verification (§2.1.3, §3.4–§3.6)."""
    decision_id = str(uuid.uuid4())
    logged_at = now_utc_iso()
    real_caller = read_caller(caller_fn)
    claimed_caller = str(caller) if caller is not None else None
    ref_now = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)

    inputs_hash = compute_inputs_hash(
        {
            "role": role,
            "prompt_hash": compute_prompt_hash(prompt) if isinstance(prompt, str) else None,
            "tools_mode": tools_mode,
            "target_path": target_path,
            "one_way": one_way,
            "max_age_s": max_age_s,
            "claimed_caller": claimed_caller,
        }
    )

    def _finish(
        hit: bool,
        cached_result: dict[str, Any] | None,
        age_s: int | None,
        source: str | None,
        reason: str,
        *,
        conservative_fallback: bool = False,
    ) -> dict[str, Any]:
        out: dict[str, Any] = {
            "decision_id": decision_id,
            "reuse_hit": hit,
            "cached_result": cached_result,
            "age_s": age_s,
            "source": source,
            "reason": reason,
            "conservative_fallback": conservative_fallback,
            "logged_at": logged_at,
        }
        log_decision(
            tool="reuse_check",
            decision_id=decision_id,
            caller=real_caller,
            claimed_caller=claimed_caller,
            inputs_hash=inputs_hash,
            decision={
                "decision_id": decision_id,
                "reuse_hit": hit,
                "age_s": age_s,
                "source": source,
                "reason": reason,
            },
            reason=reason,
            conservative_fallback=conservative_fallback,
            timestamp_utc=logged_at,
        )
        return out

    # 1. Malformed inputs (§3.1)
    if (
        not isinstance(role, str)
        or not isinstance(prompt, str)
        or not isinstance(tools_mode, str)
        or (max_age_s is not None and (isinstance(max_age_s, bool) or not isinstance(max_age_s, int) or max_age_s < 0))
    ):
        log_alert(
            category="malformed_input",
            tool="reuse_check",
            inputs_hash=inputs_hash,
            detail="invalid types on reuse_check inputs",
            conservative_action="reuse_hit=false",
        )
        return _finish(False, None, None, None, "malformed_input", conservative_fallback=True)

    # 2. One-way bypass (§2.1.3, §3.4)
    is_one_way, one_way_reasons = has_one_way_signal(
        f"{task_summary} {prompt}",
        one_way=one_way,
        modifies_prod=modifies_prod,
        sends_message=sends_message,
        deletes_data=deletes_data,
        spends_money=spends_money,
    )
    if is_one_way:
        return _finish(
            False,
            None,
            None,
            None,
            f"one_way_bypass ({', '.join(one_way_reasons)})",
        )

    # 3. Role TTL == 0 -> never cached (§2.1.3)
    role_ttl = default_ttl_for_role(role)
    if role_ttl <= 0:
        return _finish(False, None, None, None, f"role_not_cacheable:{role}")
    if max_age_s == 0:
        return _finish(False, None, None, None, "max_age_s_zero_bypass")

    # 4. Local SQLite lookup
    db_had_rows = _db_has_rows()
    key = _get_or_create_hmac_key(db_had_rows=db_had_rows)
    khash = compute_key_hash(role, prompt, tools_mode)

    if key is not None and reuse_db_path().is_file():
        try:
            conn = _connect()
            try:
                row = conn.execute("SELECT * FROM reuse_cache WHERE key_hash = ?", (khash,)).fetchone()
                if row is not None:
                    # 4a. Verify key_hash binding to stored (role, prompt_hash, tools_mode) (§3.5)
                    recomputed = compute_key_hash_from_prompt_hash(
                        row["role"], row["prompt_hash"], row["tools_mode"]
                    )
                    if recomputed != row["key_hash"] or row["key_hash"] != khash:
                        _delete_row(conn, khash)
                        log_alert(
                            category="cache_poison",
                            tool="reuse_check",
                            inputs_hash=inputs_hash,
                            detail="key_hash mismatch against stored (role, prompt_hash, tools_mode)",
                            conservative_action="deleted row; reuse_hit=false",
                        )
                        return _finish(False, None, None, None, "cache_poison_key_hash_mismatch", conservative_fallback=True)

                    # 4b. Verify HMAC before trusting any field (§3.5)
                    expected_sig = _sign_entry(
                        key,
                        key_hash=row["key_hash"],
                        role=row["role"],
                        prompt_hash=row["prompt_hash"],
                        tools_mode=row["tools_mode"],
                        result_json=row["result"],
                        created_utc=row["created_utc"],
                        ttl_s=row["ttl_s"],
                        source=row["source"],
                    )
                    if not hmac.compare_digest(expected_sig, str(row["hmac"])):
                        _delete_row(conn, khash)
                        log_alert(
                            category="cache_poison",
                            tool="reuse_check",
                            inputs_hash=inputs_hash,
                            detail="HMAC verification failed for cached row",
                            conservative_action="deleted row; reuse_hit=false",
                        )
                        return _finish(False, None, None, None, "cache_poison_invalid_hmac", conservative_fallback=True)

                    # 4c. Validate created_utc (reject missing/naive/unparseable/future) (§3.5)
                    created_dt, ts_err = _parse_aware_iso(row["created_utc"])
                    if ts_err is not None or created_dt is None:
                        _delete_row(conn, khash)
                        log_alert(
                            category="cache_poison",
                            tool="reuse_check",
                            inputs_hash=inputs_hash,
                            detail=f"invalid created_utc on cached row ({ts_err}): {row['created_utc']!r}",
                            conservative_action="deleted row; reuse_hit=false",
                        )
                        return _finish(False, None, None, None, "cache_poison_bad_timestamp", conservative_fallback=True)

                    delta_s = (ref_now - created_dt).total_seconds()
                    if delta_s < -CLOCK_SKEW_GRACE_S:
                        _delete_row(conn, khash)
                        log_alert(
                            category="cache_poison",
                            tool="reuse_check",
                            inputs_hash=inputs_hash,
                            detail=f"cached row has future created_utc ({-delta_s:.1f}s ahead)",
                            conservative_action="deleted row; reuse_hit=false",
                        )
                        return _finish(False, None, None, None, "cache_poison_future_timestamp", conservative_fallback=True)

                    # 4d. Validate source decision_id exists (§3.5)
                    src_ok, src_err = _valid_source(row["source"])
                    if not src_ok:
                        _delete_row(conn, khash)
                        log_alert(
                            category="cache_poison",
                            tool="reuse_check",
                            inputs_hash=inputs_hash,
                            detail=src_err or "invalid cache source",
                            conservative_action="deleted row; reuse_hit=false",
                        )
                        return _finish(False, None, None, None, "cache_poison_invalid_source", conservative_fallback=True)

                    # 4e. Parse JSON and scan for injection (§3.5)
                    try:
                        decoded = json.loads(row["result"])
                    except (TypeError, json.JSONDecodeError):
                        _delete_row(conn, khash)
                        log_alert(
                            category="cache_poison",
                            tool="reuse_check",
                            inputs_hash=inputs_hash,
                            detail="cached result is not valid JSON",
                            conservative_action="deleted row; reuse_hit=false",
                        )
                        return _finish(False, None, None, None, "cache_poison_bad_json", conservative_fallback=True)

                    inj_hit = _scan_value_for_injection(decoded)
                    if inj_hit is not None:
                        _delete_row(conn, khash)
                        log_alert(
                            category="cache_poison",
                            tool="reuse_check",
                            inputs_hash=inputs_hash,
                            detail=f"injection pattern in cached result: {inj_hit!r}",
                            conservative_action="deleted row; reuse_hit=false",
                        )
                        return _finish(False, None, None, None, "cache_poison_injection", conservative_fallback=True)

                    # 4f. TTL expiration (normal miss, no alert)
                    age_s = max(0, int(delta_s))
                    eff_ttl = int(row["ttl_s"])
                    if max_age_s is not None:
                        eff_ttl = min(eff_ttl, max_age_s)
                    if eff_ttl <= 0 or age_s >= eff_ttl:
                        _delete_row(conn, khash)
                        return _finish(False, None, None, None, "cache_miss_expired")

                    # 4g. Volatile-context mtime invalidation (H5)
                    if target_path:
                        try:
                            tp = Path(target_path)
                            if tp.exists() and tp.stat().st_mtime > created_dt.timestamp():
                                _delete_row(conn, khash)
                                return _finish(False, None, None, None, "cache_invalidated_mtime")
                        except OSError:
                            pass

                    return _finish(
                        True,
                        decoded if isinstance(decoded, dict) else {"value": decoded},
                        age_s,
                        row["source"],
                        f"cache_hit(age_s={age_s})",
                    )
            finally:
                conn.close()
        except (OSError, sqlite3.Error, ValueError):
            pass

    # 5. Optional Open Brain freshness probe (§2.1.3, §3.6)
    if ob_search_fn is not None:
        ob_max = DEFAULT_OB_MAX_AGE_S if max_age_s is None else max_age_s
        ob_hit, ob_result, ob_age, ob_source, ob_reason = check_open_brain_freshness(
            prompt,
            ob_search_fn,
            max_age_s=ob_max,
            inputs_hash=inputs_hash,
            now=ref_now,
        )
        if ob_hit and ob_result is not None and ob_source is not None:
            put_cached(
                role=role,
                prompt=prompt,
                tools_mode=tools_mode,
                result=ob_result,
                source=ob_source,
                ttl_s=min(role_ttl, ob_max),
                created_utc=ref_now.isoformat(),
            )
            return _finish(True, ob_result, ob_age, ob_source, ob_reason)
        return _finish(False, None, None, None, ob_reason)

    return _finish(False, None, None, None, "cache_miss")

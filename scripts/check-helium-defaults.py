#!/usr/bin/env python3
"""Guard against Brain Router or agy defaults drifting back to Gemini 4 when Helium is available.

Exits:
  0  all checked defaults use Gemini Helium (or agy lacks Helium / is unavailable without --require-agy)
  1  drift detected
  2  usage or unreadable required file
"""
from __future__ import annotations

import argparse
import json
import re
import shutil
import subprocess
import sys
from pathlib import Path
from typing import List, Optional, Tuple


_ANTIGRAVITY_DEFAULT_RE = re.compile(r'"antigravity"\s*:\s*"([^"]+)"')
_HYDROGEN_CODE_RE = re.compile(r'"gemini-4-hydrogen(?:-[a-z]+)?"')


def _default_router_pkg() -> Optional[Path]:
    try:
        import mcp_brain_router.router as r

        return Path(r.__file__).resolve().parent
    except Exception:
        pass
    repo_src = Path(__file__).resolve().parents[1] / "src" / "mcp_brain_router"
    return repo_src if repo_src.is_dir() else None


def _helium_available(models_file: Optional[Path], require_agy: bool) -> Tuple[Optional[bool], str]:
    if models_file is not None:
        if not models_file.is_file():
            return None, f"models file not found: {models_file}"
        text = models_file.read_text(encoding="utf-8", errors="replace")
        has = "gemini-helium-" in text
        return has, f"models file ({'has' if has else 'no'} gemini-helium-*)"

    agy = shutil.which("agy")
    if not agy:
        for cand in ("/opt/homebrew/bin/agy", "/usr/local/bin/agy", str(Path.home() / ".local/bin/agy")):
            if Path(cand).is_file():
                agy = cand
                break
    if not agy:
        return (False if not require_agy else None), "agy not found"

    try:
        proc = subprocess.run(
            [agy, "models"],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=30,
        )
    except Exception as exc:
        return (False if not require_agy else None), f"agy models failed: {exc}"

    out = (proc.stdout or "") + "\n" + (proc.stderr or "")
    if "sign in" in out.lower() or proc.returncode != 0:
        return (False if not require_agy else None), f"agy models unavailable (rc={proc.returncode})"
    has = "gemini-helium-" in out
    return has, f"agy models ({'has' if has else 'no'} gemini-helium-*)"


def check_files(
    router_py: Optional[Path],
    config_py: Optional[Path],
    agy_settings: Optional[Path],
) -> List[str]:
    failures: List[str] = []

    if router_py is not None:
        if not router_py.is_file():
            failures.append(f"router.py missing: {router_py}")
        else:
            m = _ANTIGRAVITY_DEFAULT_RE.search(router_py.read_text(encoding="utf-8"))
            if not m:
                failures.append(f"router.py missing antigravity default entry: {router_py}")
            elif not m.group(1).startswith("gemini-helium-"):
                failures.append(
                    f"router.py antigravity default drifted to {m.group(1)!r} (expected gemini-helium-*): {router_py}"
                )

    if config_py is not None:
        if not config_py.is_file():
            failures.append(f"config.py missing: {config_py}")
        else:
            text = config_py.read_text(encoding="utf-8")
            code_lines = [ln for ln in text.splitlines() if not ln.lstrip().startswith("#")]
            code = "\n".join(code_lines)
            stale = _HYDROGEN_CODE_RE.findall(code)
            if stale:
                failures.append(f"config.py still references {sorted(set(stale))}: {config_py}")
            if '"gemini-helium"' not in code:
                failures.append(f"config.py has no gemini-helium role slot: {config_py}")

    if agy_settings is not None and agy_settings.is_file():
        try:
            data = json.loads(agy_settings.read_text(encoding="utf-8"))
        except Exception as exc:
            failures.append(f"agy settings unreadable ({exc}): {agy_settings}")
        else:
            model = data.get("model")
            if not isinstance(model, str) or not (
                model.startswith("Gemini Helium") or model.startswith("gemini-helium-")
            ):
                failures.append(
                    f"agy settings.json model drifted to {model!r} (expected Gemini Helium *): {agy_settings}"
                )

    return failures


def main(argv: Optional[List[str]] = None) -> int:
    ap = argparse.ArgumentParser(description="Fail if Gemini/Antigravity defaults drift off Helium.")
    ap.add_argument("--router-py", type=Path, default=None)
    ap.add_argument("--config-py", type=Path, default=None)
    ap.add_argument("--agy-settings", type=Path, default=Path.home() / ".gemini/antigravity-cli/settings.json")
    ap.add_argument("--no-agy-settings", action="store_true")
    ap.add_argument("--agy-models-file", type=Path, default=None)
    ap.add_argument("--require-agy", action="store_true")
    args = ap.parse_args(argv)

    has_helium, reason = _helium_available(args.agy_models_file, args.require_agy)
    if has_helium is None:
        print(f"FAIL: {reason}", file=sys.stderr)
        return 1
    if not has_helium:
        print(f"SKIP: Helium check skipped ({reason})")
        return 0

    pkg = _default_router_pkg()
    router_py = args.router_py or (pkg / "router.py" if pkg else None)
    config_py = args.config_py or (pkg / "config.py" if pkg else None)
    agy_settings = None if args.no_agy_settings else args.agy_settings

    failures = check_files(router_py, config_py, agy_settings)
    if failures:
        for f in failures:
            print(f"FAIL: {f}", file=sys.stderr)
        return 1

    print(f"OK: Helium defaults verified ({reason})")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

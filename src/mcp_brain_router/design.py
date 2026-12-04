"""Design routing defaults (Mohan, 4 Dec 2026).

Orange Health work uses the Orange Health Stitch design system; everything else uses
Kamakshi Modern; every Stitch screen is generated in both dark and light.
Source of truth: the rig's stitch-design-defaults.json (local-bin). The built-in copy
below is the fallback when that file is absent. Reads no keys.
"""
from __future__ import annotations

import json
import os
import re
from pathlib import Path
from typing import Any

BUILTIN: dict[str, Any] = {
    "default_system": "kamakshi-modern",
    "modes": ["dark", "light"],
    "systems": {
        "kamakshi-modern": {
            "display_name": "Kamakshi Modern",
            "assets": {"dark": "17067628535357451897", "light": "6466653045940584965"},
            "canon": "~/vaults/Kamakshi/4.reference/design/kamakshi-modern/DESIGN.md",
        },
        "orange": {
            "display_name": "Orange Health",
            "assets": {"light": "16262024988132309391", "dark": "4268471392088285463"},
            "canon": "~/vaults/Kamakshi/4.reference/design/orange/DESIGN.md",
            "match": ["orange health", "orange-health", "orange_health", "orangehealth",
                      "claude projects/orange health", "class=orange"],
        },
    },
}

_DESIGN_RE = re.compile(
    r"\b(stitch|ui|ux|screens?|mock-?ups?|wireframes?|redesign|design system|visual design|"
    r"landing page|css|theme|layout|figma)\b", re.I)


def defaults(path: str | None = None) -> dict[str, Any]:
    p = Path(os.path.expanduser(path or os.environ.get("STITCH_DESIGN_DEFAULTS")
                                or "~/.local/bin/stitch-design-defaults.json"))
    try:
        return json.loads(p.read_text())
    except (OSError, ValueError):
        return BUILTIN


def is_design_task(text: str) -> bool:
    return bool(_DESIGN_RE.search(text or ""))


def design_system_for(text: str, data_class: str | None = None, cfg: dict[str, Any] | None = None) -> dict[str, Any]:
    cfg = cfg or defaults()
    ctx = (text or "").lower()
    orange = cfg["systems"]["orange"]
    key = "orange" if ((data_class or "").lower() == "orange"
                       or any(m in ctx for m in orange.get("match", []))) else cfg["default_system"]
    s = cfg["systems"][key]
    return {"system": key, "display_name": s["display_name"], "modes": list(cfg["modes"]),
            "assets": {m: s["assets"][m] for m in cfg["modes"]}, "canon": s["canon"]}


def with_design_defaults(prompt: str, data_class: str | None = None) -> str:
    """Append the design defaults to a design prompt; leave every other prompt untouched."""
    if not is_design_task(prompt) or "stitch-design-defaults" in prompt:
        return prompt
    d = design_system_for(prompt, data_class)
    assets = ", ".join(f"{m}: {a}" for m, a in d["assets"].items())
    return (f"{prompt}\n\n[stitch-design-defaults] Use Stitch, not hand design. Design system: "
            f"{d['display_name']} (assets {assets}; canon {d['canon']}). Generate every screen in "
            f"both dark and light.")


def summary() -> dict[str, Any]:
    cfg = defaults()
    return {"default_system": cfg["default_system"], "modes": cfg["modes"],
            "systems": {k: {"assets": v["assets"], "canon": v["canon"]} for k, v in cfg["systems"].items()}}

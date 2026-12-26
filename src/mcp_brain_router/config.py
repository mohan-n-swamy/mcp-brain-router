"""Configuration management for mcp-brain-router.

Loads from ~/.config/mcp-brain-router/config.toml with 0600 permissions.
"""

import logging
import os
import shlex
import stat
from dataclasses import dataclass
from pathlib import Path
from typing import Dict, List, Optional

try:
    import tomllib
except ImportError:
    import tomli as tomllib


class ConfigError(Exception):
    """Unified config exception (file missing, permissions, parse error)."""
    pass


CONFIG_DIR = Path.home() / ".config" / "mcp-brain-router"
CONFIG_FILE = CONFIG_DIR / "config.toml"
COMPUTE_ENV = Path.home() / ".config" / "mohan" / "compute.env"


def compute_settings() -> Dict[str, str]:
    """Read shared inference settings without executing shell code; env wins."""
    keys = ("MOHAN_OLLAMA_HOST",)
    values = {}
    try:
        for line in COMPUTE_ENV.read_text().splitlines():
            key, sep, raw = line.strip().removeprefix("export ").partition("=")
            if sep and key.strip() in keys:
                try:
                    parts = shlex.split(raw, comments=True)
                except ValueError as exc:
                    raise ConfigError(f"Invalid compute.env setting: {key.strip()}") from exc
                if len(parts) > 1:
                    raise ConfigError(f"Invalid compute.env setting: {key.strip()}")
                values[key.strip()] = parts[0] if parts else ""
    except FileNotFoundError:
        pass
    except (OSError, UnicodeError, ConfigError) as exc:
        # Optional local inference must never disable the independent cloud lanes.
        logging.getLogger(__name__).warning("compute.env unavailable (%s); Ollama needs env overrides", type(exc).__name__)
        values = {}
    return values | {key: os.environ[key] for key in keys if key in os.environ}

@dataclass(frozen=True)
class Slot:
    """One entry of a role's order: a model and the thinking level it runs at.
    `family` names the model when it can be reached by more than one route (004)."""
    model: str
    level: Optional[str] = None
    family: Optional[str] = None

    @property
    def provider(self) -> str:
        m = self.model.lower()
        for prefix, name in (("ollama/", "ollama"), ("agy-claude-", "antigravity"), ("gemini", "antigravity"), ("claude", "anthropic"), ("grok", "grok"),
                             ("apple", "apple"), ("gpt-oss", "ollama")):
            if m.startswith(prefix):
                return name
        raise ValueError(f"unknown model id: {self.model!r}")

    @property
    def id(self) -> str:
        """The id the router resolves. Antigravity takes the level as the id's
        suffix (agy rejects a separate --effort); every other provider keeps the
        bare id and gets the level through its own effort parameter."""
        return f"{self.model}-{self.level}" if self.provider == "antigravity" and self.level else self.model


@dataclass(frozen=True)
class RoleDef:
    name: str
    job: str
    pick_when: str
    slots: tuple
    tools: str  # default tools mode: none, read or write (delegate's `tools` overrides it)
    deadline_s: int

    @property
    def needs_tools(self) -> bool:
        return self.tools != "none"


TOOLS_MODES = ("none", "read", "write")


# 004 (Mohan, 2026-11-26): one model, many routes. A family is one model at one
# quality; its routes are listed in cost order (which week he would rather spend:
# Antigravity, then Grok, then the Claude week) with the highest level each route
# serves (None = any). A role names a family at a level, and that level is the floor:
# a route that cannot reach it is not eligible ("never lower the floor"). Per call,
# quota.reorder puts same-family routes in order of live headroom, cost breaking ties.
LEVELS = ("low", "medium", "high", "xhigh", "max")
COST_RANK = {"antigravity": 0, "grok": 1, "anthropic": 2}
FAMILIES: Dict[str, tuple] = {
    "claude-sonnet-5-5": (("agy-claude-sonnet-5-5", "high"), ("claude-sonnet-5-5", None)),
    "claude-opus-5-5": (("agy-claude-opus-5-5", "high"), ("claude-opus-5-5", None)),
}


ROUTE_CAPS: Dict[str, str] = {m: cap for routes in FAMILIES.values() for m, cap in routes if cap}


def _reaches(level: Optional[str], cap: Optional[str]) -> bool:
    """A capped route needs a known level at or under its cap (agy ids carry the level)."""
    if cap is None:
        return True
    return level in LEVELS and LEVELS.index(level) <= LEVELS.index(cap)


def below_floor(model_id: str, effort: Optional[str]) -> bool:
    """True when a caller's effort asks for more than this route can serve (004: the
    floor never bends, so a capped route is skipped, not run at its cap)."""
    if effort not in LEVELS:
        return False
    cap = next((c for m, c in ROUTE_CAPS.items() if model_id == m or model_id.startswith(m + "-")), None)
    return cap is not None and not _reaches(effort, cap)


def _expand(entry) -> list:
    slot = Slot(*entry) if isinstance(entry, tuple) else Slot(entry)
    routes = FAMILIES.get(slot.model)
    if not routes:
        return [slot]
    return [Slot(model, slot.level, slot.model) for model, cap in routes if _reaches(slot.level, cap)]


def _role(name, job, pick_when, slots, deadline_s=15 * 60, tools="none") -> RoleDef:
    return RoleDef(name, job, pick_when, tuple(r for s in slots for r in _expand(s)), tools, deadline_s)


# Opus 5.6 first for thinker (Mohan, 2026-12-25) and adversary (Mohan, 2026-12-26).
_TOP = (("claude-opus-5-6", "max"), ("claude-fable-5-2", "max"), ("gemini-4-neon", "xhigh"),
        ("gemini-4-carbon", "high"), ("grok-4.7", "xhigh"))

# THE definition of the roles, in one place: every order, job text, deadline and
# every string a caller reads (tool description, refusal, README block) comes from
# here. Orders run best first; each is a one-line edit. Mohan decides at merge
# whether the orders stand (D17 rule). Earlier decisions that still hold: D16 put
# Codex, Kimi and DeepSeek out of every role (their call_* functions stay, reachable
# only by explicit model name); a host config.toml [roles] table is ignored
# (Config.load) so the retired-ID scan (lean-rig I18) sees every order; a missing
# binary is a free skip; gpt-oss runs only when warm and only for `simple`; the
# adversary never resolves to the caller's own provider (router.resolve_role).
# Gemini 3.8 Flash retires 2026-11-30, so it is in no order. `worker` is an alias
# of `processor`. Deadlines: simple 120 s, the rest 15 min, except the slow top-level
# roles at 30 min. Tools (Mohan, 2026-11-26: delegated workers get tools): every
# role reads by default, coder and qa write, simple stays tools-off so apple-fm and
# Ollama keep their turn.
# Grok first for routine roles (processor/worker, explorer; simple keeps free local models first): Mohan, 2026-12-17,
# "max out grok for routine tasks".
# Gemini Helium (2026-12-21): replaces Gemini 4 Hydrogen in worker/routine roles
# (processor, explorer, simple). Neon and Carbon stay in thinker/adversary/coder/
# writer/qa (and processor step-up fallback) where frontier accuracy and lower
# hallucination rate matter more than worker-tier efficiency.
# Claude floors (Mohan, 2026-11-26): coder, processor/worker and qa run Claude at
# high, so the Ultra route (agy, capped at high) is eligible; writer,
# thinker and adversary keep xhigh/max, so they reach direct Claude only. A Claude
# caller's adversary never gets an agy-claude route anyway (router._same_brain, A28).
# Claude 5.6 (2026-12-22): Anthropic released claude-opus-5-6 and claude-sonnet-5-6
# at the same prices as 5.5 ($4/$20 and $2/$10 MTok, 1M ctx / 128K out). Direct
# Claude CLI slots upgrade to 5.6 everywhere (thinker, adversary, writer, coder,
# processor, qa). agy 1.6.1 only serves Claude 5.5, so agy-claude-*-5-5 remains
# separate from 5.6 in FAMILIES since 5.5 != 5.6 (it previously led coder to
# preserve Ultra quota; superseded below for coder and qa). Note: 5.6
# biology/cyber/crypto/pretraining safeguards may route risky queries to older
# models server-side.
# Re-evaluation (Mohan, 2026-12-26), superseding the 2026-11-26 and 2026-12-22
# placement of agy-claude-*-5-5 in coder and qa: Opus 5.6 leads coder
# (Terminal-Bench 4.1: 67.17 in 20 min a task; Sonnet 5.5 63.64 in 82), which
# spends the Claude week before Antigravity on purpose. qa keeps Carbon first,
# so the usual checker is another provider than the usual coder. When the Claude
# week runs ahead of pace, quota.reorder gives coder's first place to Neon.
# simple keeps Haiku last. The reason then was that a Claude worker had Bash and Write
# even with tools=none; since PLAN §8 step 2 it has no tools there. Order unchanged.

ROLES: Dict[str, RoleDef] = {r.name: r for r in (
    _role("thinker", "Plan, decide, design", "the answer is a decision, a plan or a design", _TOP, 30 * 60,
          tools="read"),
    _role("adversary", "Review from a different provider than the author",
          "you need a second opinion on work another model wrote", _TOP, 30 * 60, tools="read"),
    _role("coder", "Scoped multi-file code changes", "the task changes code in a bounded set of files",
          (("claude-opus-5-6", "high"), ("gemini-4-neon", "high"), ("claude-sonnet-5-6", "high"),
           ("agy-claude-sonnet-5-5", "high"), ("agy-claude-opus-5-5", "high")),
          tools="write"),
    _role("processor", "Transform and synthesise documents at volume", "many or long documents go in, one result comes out",
          (("grok-4.7", "high"), ("gemini-helium", "high"), ("gemini-4-neon", "medium"),
           ("agy-claude-sonnet-5-5", "high"), ("claude-sonnet-5-6", "high")), tools="read"),
    _role("writer", "Prose that reasons and argues", "the output is an argument or an essay a person will read",
          (("claude-fable-5-2", "xhigh"), ("claude-opus-5-6", "xhigh"), ("gemini-4-carbon", "high")),
          30 * 60, tools="read"),
    _role("explorer", "Fast read-only search across a repo or sources; returns files, lines, a summary",
          "you need to find where something is before you change it",
          (("grok-4.7", "high"), ("claude-haiku-5-5", "medium"), ("gemini-helium", "high")),
          tools="read"),
    _role("qa", "Run the checks and the app against the spec; report pass or fail with evidence; change nothing",
          "work is built and needs an independent check",
          (("gemini-4-carbon", "high"), ("claude-opus-5-6", "high"), ("gemini-4-neon", "high"),
           ("agy-claude-opus-5-5", "high")), 30 * 60,
          tools="write"),
    _role("simple", "Cheap reads, extraction, classification", "the task is short, self-contained and needs no judgment",
          ("apple-fm", ("gemini-helium", "medium"), ("claude-haiku-5-5", "medium")), 120),
)}
# `worker` is what skills and workflows call for volume jobs (research, classify,
# summarise, bulk transform), so it keeps a cheap non-Claude-first order: processor.
# Code changes ask for `coder` by name.
ROLE_ALIASES = {"worker": "processor"}

# Derived views for code that reads orders as id lists. Never edit these.
DEFAULT_ROLES: Dict[str, List[str]] = {name: [s.id for s in r.slots] for name, r in ROLES.items()}
DEFAULT_ROLES.update({alias: list(DEFAULT_ROLES[target]) for alias, target in ROLE_ALIASES.items()})

# Per-role execution mode (spec 002): every role is an agentic CLI worker. A
# config.toml [role_modes] section is merged ON TOP only for non-default roles.
DEFAULT_ROLE_MODES: Dict[str, str] = {name: "agentic" for name in DEFAULT_ROLES}


def slot_level(role: str, model_id: str) -> Optional[str]:
    """The thinking level the table gives `model_id` in `role` (None if absent)."""
    r = ROLES.get(ROLE_ALIASES.get(role, role))
    return next((s.level for s in r.slots if s.id == model_id), None) if r else None


def render_roles() -> str:
    """The one renderer: tool description, refusal text and README block."""
    lines = []
    for r in ROLES.values():
        order = " > ".join(f"{s.model}@{s.level}" if s.level else s.model for s in r.slots)
        lines.append(f"- {r.name}: {r.job}. Pick when {r.pick_when}. Order: {order}.")
    lines.extend(f"- {alias}: alias of {target}." for alias, target in ROLE_ALIASES.items())
    return "\n".join(lines)


# The Codex models a host [model_overrides] adversarial entry may name: the
# ChatGPT login refuses the rest (D5, probed 2026-12-25).
CODEX_MODELS = ("gpt-6-luna",)


def ensure_config_dir() -> Path:
    """Create config directory with secure permissions if needed."""
    CONFIG_DIR.mkdir(parents=True, exist_ok=True)
    return CONFIG_DIR


# C04: which band each role draws from when routing_mode == "deck".
DEFAULT_ROLE_BANDS: Dict[str, str] = {
    "simple": "B1", "worker": "B3", "adversary": "B4", "thinker": "B5",
}


@dataclass
class Config:
    """Configuration for mcp-brain-router."""
    deepseek_key: Optional[str] = None
    codex_enabled: bool = False
    grok_enabled: bool = False
    kimi_enabled: bool = False
    fm_host: Optional[str] = None  # ssh host running Apple's fm CLI; unset = no apple-fm tier
    jev_key_file: Optional[str] = None
    jev_key_files: Optional[List[str]] = None  # JEV-LOAD pool, tried in order
    decide_backends: Optional[List[Dict[str, str]]] = None  # DECIDE-SWITCH: {name, url, provider, key_file}
    headroom_base_url: Optional[str] = None
    ollama_host: Optional[str] = None  # shared compute.env, else this file's ollama_host
    # True when ollama_host came from config.toml: loopback on any port. False keeps the
    # MOHAN_OLLAMA_HOST rule (loopback or tailnet, :11435 only), and is never saved.
    ollama_own_endpoint: bool = False
    model_overrides: Optional[Dict[str, str]] = None
    roles: Optional[Dict[str, List[str]]] = None
    # Data class a delegate call gets when the caller names none. "orange"
    # (Orange work) routes exactly like "personal" (Mohan 4 Dec 2026).
    default_class: Optional[str] = None
    # Per-role default execution mode (spec 002): 'agentic' shells to a CLI
    # harness in the real cwd (writes files); 'chat' is the text-only path.
    # A code default is merged on load so a config.toml that omits the section
    # still resolves worker->agentic, every other role->chat.
    role_modes: Optional[Dict[str, str]] = None
    # C04 (specs/001-agent-capability-routing). "legacy" walks [roles] exactly as
    # before; "deck" resolves the role's band to a card by deck lookup and falls
    # through to [roles] when the deck offers nothing. Legacy is the default and
    # stays so until every band's top-3 carries a measured cost (SC5, R26). The
    # rollback is this one value, not a redeploy (R16). [roles] is never deleted.
    routing_mode: str = "legacy"
    role_bands: Optional[Dict[str, str]] = None
    # R8: per-provider daily call ceiling (deck provider names). Absent = off.
    daily_call_cap: Optional[Dict[str, int]] = None
    # R26 says a band routes only when its top-3 carries measured cost. Week 0
    # (Mohan, 2026-09-05): one ranked card is enough; the spec default stays 3.
    deck_min_ranked: int = 3

    @classmethod
    def load(cls) -> "Config":
        """Load configuration from file. Raises ConfigError if file missing or invalid."""
        if not CONFIG_FILE.exists():
            raise ConfigError(
                f"Config file not found: {CONFIG_FILE}\n"
                f"Run 'mcp-brain-router-install' to set up."
            )

        # Check file permissions (should be 0600)
        file_stat = CONFIG_FILE.stat()
        file_mode = stat.filemode(file_stat.st_mode)
        if (file_stat.st_mode & 0o777) != 0o600:
            raise ConfigError(
                f"Config file has insecure permissions: {file_mode}\n"
                f"Run: chmod 600 {CONFIG_FILE}"
            )

        try:
            with open(CONFIG_FILE, "rb") as f:
                data = tomllib.load(f)
        except Exception as e:
            raise ConfigError(f"Failed to parse config: {e}")

        log = logging.getLogger(__name__)
        if data.get("roles"):
            # D5 orders live in the repo (DEFAULT_ROLES). A host table would
            # hide them from the retired-ID scan, so it no longer routes.
            log.warning("config.toml [roles] ignored: role orders come from the router repo")
        if data.get("routing_mode") not in (None, "legacy"):
            # Deck mode picks cards from a state file outside the repo, the
            # same hole as a host [roles] table, so the D5 walk is the only one.
            log.warning("config.toml routing_mode=%r ignored: the D5 role orders route",
                        data.get("routing_mode"))
        overrides = dict(data.get("model_overrides") or {})
        if overrides.get("adversarial") not in (None, *CODEX_MODELS):
            # An older install wrote the model the ChatGPT login now refuses.
            log.warning("config.toml adversarial override %r ignored: Codex runs %s",
                        overrides.pop("adversarial"), CODEX_MODELS[0])
        compute = compute_settings()
        # A host that sets MOHAN_OLLAMA_HOST keeps its rule whatever config.toml says.
        own_ollama = "MOHAN_OLLAMA_HOST" not in compute and bool(data.get("ollama_host"))
        return cls(
            deepseek_key=data.get("deepseek_key"),
            codex_enabled=data.get("codex_enabled", False),
            grok_enabled=data.get("grok_enabled", False),
            kimi_enabled=data.get("kimi_enabled", False),
            fm_host=data.get("fm_host"),
            jev_key_file=data.get("jev_key_file"),
            jev_key_files=data.get("jev_key_files"),
            decide_backends=data.get("decide_backends"),
            headroom_base_url=data.get("headroom_base_url"),
            ollama_host=str(data["ollama_host"]) if own_ollama else compute.get("MOHAN_OLLAMA_HOST"),
            ollama_own_endpoint=own_ollama,
            model_overrides=overrides or None,
            roles={role: list(order) for role, order in DEFAULT_ROLES.items()},
            default_class=data.get("default_class"),
            # Role delegation is agentic-only. Older config files may still
            # contain chat overrides; normalize them during the shard migration.
            role_modes=DEFAULT_ROLE_MODES.copy(),
            routing_mode="legacy",
            role_bands=DEFAULT_ROLE_BANDS | (data.get("role_bands") or {}),
            daily_call_cap=data.get("daily_call_cap") or None,
            deck_min_ranked=int(data.get("deck_min_ranked") or 3),
        )

    def save(self) -> None:
        """Save configuration to file with 0600 permissions."""
        CONFIG_DIR.mkdir(parents=True, exist_ok=True)

        # Build TOML content (avoid tomli_w dependency; simple string format)
        lines = []
        if self.deepseek_key:
            lines.append(f'deepseek_key = "{self._escape_toml(self.deepseek_key)}"')
        if self.codex_enabled:
            lines.append("codex_enabled = true")
        if self.grok_enabled:
            lines.append("grok_enabled = true")
        if self.kimi_enabled:
            lines.append("kimi_enabled = true")
        if self.fm_host:
            lines.append(f'fm_host = "{self._escape_toml(self.fm_host)}"')
        if self.ollama_host and self.ollama_own_endpoint:
            lines.append(f'ollama_host = "{self._escape_toml(self.ollama_host)}"')
        if self.jev_key_file:
            lines.append(f'jev_key_file = "{self._escape_toml(self.jev_key_file)}"')
        if self.jev_key_files:
            lines.append("jev_key_files = [" + ", ".join(f'"{self._escape_toml(p)}"' for p in self.jev_key_files) + "]")
        if self.decide_backends:
            lines.append("decide_backends = [" + ", ".join("{" + ", ".join(f'{k} = "{self._escape_toml(str(v))}"' for k, v in b.items()) + "}" for b in self.decide_backends) + "]")
        if self.headroom_base_url:
            lines.append(
                f'headroom_base_url = "{self._escape_toml(self.headroom_base_url)}"'
            )
        if self.default_class:
            lines.append(f'default_class = "{self._escape_toml(self.default_class)}"')
        if self.model_overrides:
            lines.append("[model_overrides]")
            for complexity, model in self.model_overrides.items():
                lines.append(f'{complexity} = "{self._escape_toml(model)}"')
        # C04: a load -> save -> load cycle must not silently revert deck mode to
        # legacy or drop the bands (refuter finding). Emitted before the tables so
        # TOML keeps them top-level.
        if self.routing_mode and self.routing_mode != "legacy":
            lines.append(f'routing_mode = "{self._escape_toml(self.routing_mode)}"')
        if self.role_bands:
            lines.append("[role_bands]")
            for role, band in self.role_bands.items():
                lines.append(f'{role} = "{self._escape_toml(band)}"')
        if self.role_modes:
            lines.append("[role_modes]")
            for role, mode in self.role_modes.items():
                lines.append(f'{role} = "{self._escape_toml(mode)}"')

        content = "\n".join(lines)

        # Atomic 0600 write: create the temp file with 0600 BEFORE writing the
        # secret (os.open with O_CREAT|O_EXCL|O_WRONLY + mode), so the key is
        # never on disk world-readable — closes the chmod-after-write race.
        # Unique per-pid name + O_EXCL defeats the predictable-name/symlink attack.
        temp_file = CONFIG_FILE.with_suffix(f".tmp.{os.getpid()}")
        flags = os.O_CREAT | os.O_EXCL | os.O_WRONLY
        fd = os.open(temp_file, flags, 0o600)
        try:
            with os.fdopen(fd, "w") as f:
                f.write(content)
            # Belt-and-suspenders: enforce 0600 even if umask altered creation.
            os.chmod(temp_file, 0o600)
            os.replace(temp_file, CONFIG_FILE)
        except BaseException:
            # Never leave a stray temp file holding the key on any failure.
            try:
                os.unlink(temp_file)
            except FileNotFoundError:
                pass
            raise

    @staticmethod
    def _escape_toml(value: str) -> str:
        """Escape a string for TOML."""
        return value.replace("\\", "\\\\").replace('"', '\\"')

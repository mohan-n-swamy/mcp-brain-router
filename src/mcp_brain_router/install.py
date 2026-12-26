#!/usr/bin/env python3
"""
mcp-brain-router: Zero-friction interactive installer.

Console script: mcp-brain-router-install
Entry point: main()

Flow:
1. Banner + purpose
2. Offer to store a DeepSeek API key (optional: no role uses it)
3. Detect Codex on PATH; optionally enable + configure
4. Detect headroom proxy (env var or localhost); optional configuration
5. Write ~/.config/mcp-brain-router/config.toml with chmod 0600 (idempotent)
6. Self-register in Claude Code via 'claude mcp add'
7. Post-install smoke test (ping each backend)
8. Summary + next steps
"""

import argparse
import getpass
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path
from typing import Dict, List, Optional

# Import actual config module
from mcp_brain_router.config import (
    CONFIG_FILE,
    DEFAULT_ROLE_MODES,
    DEFAULT_ROLES,
    Config,
    ConfigError,
    ensure_config_dir,
)


# Color codes for terminal output
class Color:
    RESET = "\033[0m"
    BOLD = "\033[1m"
    GREEN = "\033[92m"
    YELLOW = "\033[93m"
    RED = "\033[91m"
    BLUE = "\033[94m"


def print_banner():
    """Print installer banner."""
    print(f"\n{Color.BOLD}{Color.BLUE}╔════════════════════════════════════════════════════════════╗{Color.RESET}")
    print(f"{Color.BOLD}{Color.BLUE}║{Color.RESET}   {Color.BOLD}mcp-brain-router: Interactive Installer{Color.RESET}")
    print(f"{Color.BOLD}{Color.BLUE}╚════════════════════════════════════════════════════════════╝{Color.RESET}")
    print()
    print("This installer will:")
    print("  1. Optionally store a DeepSeek API key (no role needs one)")
    print("  2. Optionally enable Codex adversarial backend")
    print("  3. Configure headroom proxy (if available)")
    print("  4. Store secrets in ~/.config/mcp-brain-router/config.toml (mode 0600)")
    print("  5. Register the MCP server in Claude Code")
    print("  6. Run a smoke test to verify backends are reachable")
    print()


def prompt_for_key(label: str, required: bool = False) -> Optional[str]:
    """
    Prompt for an API key using getpass (hidden input).

    Args:
        label: Descriptive label for the key (e.g., "DeepSeek API Key")
        required: If True, re-prompt until a non-empty value is provided

    Returns:
        The API key string, or None if optional and user left blank
    """
    while True:
        try:
            key = getpass.getpass(
                f"{Color.YELLOW}Enter {label}: {Color.RESET}",
                stream=sys.stderr
            )
        except (KeyboardInterrupt, EOFError):
            print("\n" + Color.RED + "Installation cancelled." + Color.RESET)
            sys.exit(1)

        if key.strip():
            return key.strip()
        elif required:
            print(f"{Color.RED}This key is required. Please try again.{Color.RESET}")
        else:
            return None


def detect_codex_on_path() -> bool:
    """Check if 'codex' CLI is available on PATH."""
    return shutil.which("codex") is not None


def ask_enable_codex() -> bool:
    """Prompt user to enable Codex backend (only if available on PATH)."""
    if not detect_codex_on_path():
        print(f"{Color.YELLOW}Note:{Color.RESET} Codex CLI not found on PATH. Adversarial backend disabled.")
        return False

    try:
        response = input(
            f"{Color.YELLOW}Enable Codex adversarial backend (gpt-6-luna default)? [y/N]: {Color.RESET}"
        ).strip().lower()
    except (KeyboardInterrupt, EOFError):
        print("\n" + Color.RED + "Installation cancelled." + Color.RESET)
        sys.exit(1)

    return response == "y"


def prompt_codex_model() -> str:
    """Prompt for Codex model name (default: gpt-6-luna, the one the ChatGPT login takes)."""
    try:
        model = input(
            f"{Color.YELLOW}Codex model name [gpt-6-luna]: {Color.RESET}"
        ).strip()
    except (KeyboardInterrupt, EOFError):
        print("\n" + Color.RED + "Installation cancelled." + Color.RESET)
        sys.exit(1)

    return model or "gpt-6-luna"


def detect_headroom_proxy() -> Optional[str]:
    """
    Check for headroom proxy availability.

    Priority:
    1. Environment variable HEADROOM_BASE_URL
    2. Localhost proxy at http://localhost:8282 (or standard headroom port)

    Returns:
        Base URL if found, else None
    """
    # Check environment variable
    env_url = os.environ.get("HEADROOM_BASE_URL", "").strip()
    if env_url:
        return env_url

    # Check localhost (common headroom default port is 8282)
    localhost_urls = [
        "http://localhost:8282",
        "http://127.0.0.1:8282",
    ]
    for url in localhost_urls:
        try:
            # Lightweight check: try to connect with short timeout
            import socket
            host, port = "localhost", 8282
            sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            sock.settimeout(1)
            result = sock.connect_ex((host, port))
            sock.close()
            if result == 0:
                return url
        except Exception:
            pass

    return None


def ask_headroom_config() -> Optional[str]:
    """
    Prompt user for headroom proxy URL.

    Checks for auto-detection first; if found, confirms with user.
    Otherwise, prompts for manual entry (optional).

    Returns:
        Headroom base URL, or None if not configured
    """
    detected = detect_headroom_proxy()

    if detected:
        try:
            response = input(
                f"{Color.YELLOW}Headroom proxy detected at {detected}. Use it? [Y/n]: {Color.RESET}"
            ).strip().lower()
        except (KeyboardInterrupt, EOFError):
            print("\n" + Color.RED + "Installation cancelled." + Color.RESET)
            sys.exit(1)

        if response != "n":
            return detected

    # Manual entry (optional)
    try:
        url = input(
            f"{Color.YELLOW}Headroom proxy base URL (optional, press Enter to skip): {Color.RESET}"
        ).strip()
    except (KeyboardInterrupt, EOFError):
        print("\n" + Color.RED + "Installation cancelled." + Color.RESET)
        sys.exit(1)

    return url if url else None


def write_config(
    deepseek_key: Optional[str],
    codex_enabled: bool,
    codex_model: Optional[str],
    headroom_url: Optional[str],
) -> Path:
    """
    Write configuration to ~/.config/mcp-brain-router/config.toml via Config.save().

    Creates directory if needed. Sets permissions to 0600 (user read/write only).
    Idempotent: if file exists, loads existing values and updates only changed fields.

    Returns:
        Path to the written config file

    Raises:
        ConfigError: an existing file cannot be loaded. It is left as it was, because
            rewriting it would drop the stored key and ollama_host.
    """
    ensure_config_dir()
    config_file = CONFIG_FILE

    # Build Config object
    model_overrides = None
    if codex_enabled and codex_model:
        model_overrides = {"adversarial": codex_model}

    existing = Config.load() if config_file.exists() else None

    config = Config(
        # Skipping the prompt on a rerun keeps the stored key.
        deepseek_key=deepseek_key or (existing.deepseek_key if existing is not None else None),
        codex_enabled=codex_enabled,
        grok_enabled=(
            existing.grok_enabled
            if existing is not None
            else shutil.which("grok") is not None
        ),
        headroom_base_url=headroom_url,
        model_overrides=model_overrides,
        # Role orders live in the repo (DEFAULT_ROLES); the host keeps its class.
        roles=DEFAULT_ROLES.copy(),
        default_class=existing.default_class if existing is not None else None,
        ollama_host=existing.ollama_host if existing is not None else None,
        ollama_own_endpoint=existing.ollama_own_endpoint if existing is not None else False,
        role_modes=DEFAULT_ROLE_MODES.copy(),
    )

    # Use Config.save() (handles TOML format + 0600 permissions)
    config.save()

    print(f"{Color.GREEN}✓{Color.RESET} Configuration written to {config_file}")
    print(f"  {Color.BOLD}Permissions: 0600 (user read/write only){Color.RESET}")

    return config_file


def is_claude_registered() -> bool:
    """Check if 'brain-router' MCP is already registered in Claude Code."""
    try:
        result = subprocess.run(
            ["claude", "mcp", "list"],
            capture_output=True,
            text=True,
            timeout=5,
        )
        if result.returncode == 0:
            return "brain-router" in result.stdout
    except (FileNotFoundError, subprocess.TimeoutExpired):
        pass
    return False


def register_in_claude_code() -> bool:
    """Backward-compatible single-client registration entrypoint."""
    return _register_client(*_registration_specs(sys.executable)[0])


def _registration_specs(python_exe: str) -> tuple[tuple, ...]:
    return (
        (
            "Claude Code", "claude", ["claude", "mcp", "list"],
            ["claude", "mcp", "add", "--scope", "user", "brain-router", "-e",
             "BRAIN_ROUTER_CALLER=claude", "--", python_exe, "-m",
             "mcp_brain_router.server"],
        ),
        (
            "Codex", "codex", ["codex", "mcp", "list"],
            ["codex", "mcp", "add", "brain-router", "--env",
             "BRAIN_ROUTER_CALLER=codex", "--", python_exe, "-m",
             "mcp_brain_router.server"],
        ),
        (
            "Grok", "grok", ["grok", "mcp", "list"],
            ["grok", "mcp", "add", "--scope", "user", "brain-router", "-e",
             "BRAIN_ROUTER_CALLER=grok", "--", python_exe, "-m",
             "mcp_brain_router.server"],
        ),
    )


def _register_client(
    label: str, binary: str, list_cmd: list[str], add_cmd: list[str]
) -> bool:
    if shutil.which(binary) is None:
        return True
    try:
        listed = subprocess.run(list_cmd, capture_output=True, text=True, timeout=10)
        already_listed = listed.returncode == 0 and "brain-router" in listed.stdout
        if already_listed and binary != "grok":
            detail = subprocess.run(
                [binary, "mcp", "get", "brain-router"],
                capture_output=True,
                text=True,
                timeout=10,
            )
            caller_marker = (
                "BRAIN_ROUTER_CALLER=claude"
                if binary == "claude"
                else "BRAIN_ROUTER_CALLER="
            )
            python_marker = add_cmd[-3]
            if (
                detail.returncode == 0
                and caller_marker in detail.stdout
                and python_marker in detail.stdout
                and "mcp_brain_router.server" in detail.stdout
            ):
                print(f"{Color.GREEN}✓{Color.RESET} brain-router verified in {label}")
                return True

        # Grok's `mcp add` is explicitly add-or-update. For Claude/Codex this
        # also installs a missing entry; a stale existing entry fails loud
        # instead of being accepted by name alone.
        added = subprocess.run(add_cmd, capture_output=True, text=True, timeout=15)
        if added.returncode != 0:
            print(
                f"{Color.YELLOW}Warning:{Color.RESET} {label} registration is stale "
                "or could not be updated; remove brain-router and rerun installer"
            )
            return False
        verified = subprocess.run(list_cmd, capture_output=True, text=True, timeout=10)
        if verified.returncode == 0 and "brain-router" in verified.stdout:
            print(f"{Color.GREEN}✓{Color.RESET} brain-router verified in {label}")
            return True
        print(f"{Color.YELLOW}Warning:{Color.RESET} {label} verification failed")
        return False
    except (OSError, subprocess.TimeoutExpired) as exc:
        print(f"{Color.YELLOW}Warning:{Color.RESET} {label}: {exc}")
        return False


def register_in_supported_clients() -> bool:
    """Register and verify every installed orchestrator CLI."""
    results = [
        _register_client(*spec) for spec in _registration_specs(sys.executable)
    ]
    return all(results)


def run_smoke_test(
    deepseek_key: Optional[str],
    codex_enabled: bool,
    codex_model: Optional[str],
    headroom_url: Optional[str],
) -> Dict[str, bool]:
    """
    Run minimal smoke tests for each configured backend.

    For each backend, sends a minimal prompt with small max_tokens.
    Records PASS/FAIL and latency.

    Returns:
        Dict mapping backend name to pass/fail boolean
    """
    results = {}

    print(f"\n{Color.BOLD}Running smoke tests...{Color.RESET}")

    # Test DeepSeek (if a key was given)
    if deepseek_key:
        results["DeepSeek"] = _test_backend_deepseek(deepseek_key, headroom_url)

    # Test Codex (if enabled)
    if codex_enabled:
        results["Codex"] = _test_backend_codex(codex_model or "gpt-6-luna")

    return results


def _test_backend_deepseek(api_key: str, headroom_url: Optional[str]) -> bool:
    """Test DeepSeek backend connectivity."""
    try:
        import httpx
    except ImportError:
        print(f"  {Color.YELLOW}⊘{Color.RESET} DeepSeek: httpx not available")
        return False

    try:
        start = time.time()
        headers = {
            "x-api-key": api_key,
            "anthropic-version": "2023-06-01",
            "content-type": "application/json",
        }

        # Use headroom proxy if configured
        if headroom_url:
            url = f"{headroom_url}/anthropic/v1/messages"
        else:
            url = "https://api.deepseek.com/anthropic/v1/messages"

        payload = {
            "model": "deepseek-flash",
            "max_tokens": 10,
            "messages": [{"role": "user", "content": "OK"}],
        }

        with httpx.Client(timeout=10) as client:
            response = client.post(url, json=payload, headers=headers)

        elapsed = time.time() - start
        if response.status_code in (200, 400):
            print(f"  {Color.GREEN}✓{Color.RESET} DeepSeek: {elapsed:.2f}s")
            return True
        else:
            print(f"  {Color.RED}✗{Color.RESET} DeepSeek: HTTP {response.status_code}")
            return False
    except Exception as e:
        print(f"  {Color.RED}✗{Color.RESET} DeepSeek: {type(e).__name__}")
        return False


def _test_backend_codex(model: str = "gpt-6-luna") -> bool:
    """Test Codex CLI availability."""
    try:
        start = time.time()
        import tempfile

        from .backends import CODEX_EXEC_BASE, _run_provider
        result = _run_provider(
            CODEX_EXEC_BASE + ["-C", tempfile.gettempdir(), "-m", model, "--", "reply: OK"],
            # On an open stdin `codex exec` waits for EOF (lean-rig, 2026-11-06).
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            # codex answers in ~20-30s even with MCP boot skipped; 10s was
            # guaranteed-fail once startup included any model round-trip.
            timeout=45,
        )
        elapsed = time.time() - start

        if result.returncode == 0:
            print(f"  {Color.GREEN}✓{Color.RESET} Codex ({model}): {elapsed:.2f}s")
            return True
        else:
            print(f"  {Color.RED}✗{Color.RESET} Codex: exit code {result.returncode}")
            return False
    except (FileNotFoundError, subprocess.TimeoutExpired) as e:
        print(f"  {Color.RED}✗{Color.RESET} Codex: {type(e).__name__}")
        return False
    except Exception as e:
        print(f"  {Color.RED}✗{Color.RESET} Codex: {type(e).__name__}")
        return False


def print_summary(
    config_file: Path,
    registered: bool,
    smoke_results: Dict[str, bool],
):
    """Print final summary and next steps."""
    print(f"\n{Color.BOLD}{Color.GREEN}╔════════════════════════════════════════════════════════════╗{Color.RESET}")
    print(f"{Color.BOLD}{Color.GREEN}║{Color.RESET}   Installation Complete!")
    print(f"{Color.BOLD}{Color.GREEN}╚════════════════════════════════════════════════════════════╝{Color.RESET}")

    print(f"\n{Color.BOLD}Configuration:{Color.RESET}")
    print(f"  Config file: {config_file}")

    print(f"\n{Color.BOLD}Backend status:{Color.RESET}")
    if not smoke_results:
        print(f"  {Color.YELLOW}⊘{Color.RESET} Nothing to test (no DeepSeek key, Codex off)")
    for backend_name, passed in smoke_results.items():
        status = f"{Color.GREEN}✓ PASS{Color.RESET}" if passed else f"{Color.RED}✗ FAIL{Color.RESET}"
        print(f"  {backend_name}: {status}")

    if registered:
        print(f"\n{Color.BOLD}Claude Code:{Color.RESET}")
        print(f"  {Color.GREEN}✓{Color.RESET} MCP registered as 'brain-router'")
    else:
        print(f"\n{Color.BOLD}Claude Code:{Color.RESET}")
        print(f"  {Color.YELLOW}⊘{Color.RESET} Manual registration may be required (see above)")

    print(f"\n{Color.BOLD}Next steps:{Color.RESET}")
    print("  1. Restart Claude Code or reload the MCP")
    print("  2. Test the tool in a conversation")
    print("  3. To update API keys, run: mcp-brain-router-install")

    print()


def parse_args(argv: Optional[List[str]] = None) -> argparse.Namespace:
    """Parse CLI arguments for mcp-brain-router-install."""
    parser = argparse.ArgumentParser(
        prog="mcp-brain-router-install",
        description=(
            "Interactive installer for mcp-brain-router. "
            "Every API key prompt can be skipped by pressing Enter."
        ),
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Print what would be written and where without writing files or changing registrations.",
    )
    return parser.parse_args(argv)


def run_dry_run() -> int:
    """Print planned config writes and client registrations without writing anything."""
    config_file = CONFIG_FILE
    existing_exists = config_file.exists()
    codex_found = detect_codex_on_path()
    grok_found = shutil.which("grok") is not None
    headroom_detected = detect_headroom_proxy()

    print("Dry run: no files will be written and no client registrations will be changed.")
    print()
    action = "update" if existing_exists else "create"
    print(f"Would {action} config file: {config_file} (mode 0600)")
    print("  deepseek_key: <optional; press Enter to skip in interactive run>")
    print(f"  codex_enabled: false (default; codex CLI {'found' if codex_found else 'not found'} on PATH)")
    print(f"  grok_enabled: {'true' if grok_found else 'false'} (grok CLI {'found' if grok_found else 'not found'} on PATH)")
    print(f"  headroom_base_url: {headroom_detected or '<not set>'}")
    print()
    print("Client registrations:")
    for label, binary, _list_cmd, add_cmd in _registration_specs(sys.executable):
        if shutil.which(binary) is not None:
            print(f"  Would register in {label}: {' '.join(add_cmd)}")
        else:
            print(f"  Skip {label}: '{binary}' not found on PATH")
    return 0


def main(argv: Optional[List[str]] = None):
    """Main installer entry point."""
    if argv is None:
        prog = Path(sys.argv[0]).stem if sys.argv else ""
        argv = sys.argv[1:] if prog in ("mcp-brain-router-install", "install") else []
    args = parse_args(argv)
    if args.dry_run:
        return run_dry_run()

    try:
        print_banner()

        # Optional: DeepSeek
        print(f"{Color.BOLD}Step 1: DeepSeek API Key (optional){Color.RESET}")
        deepseek_key = prompt_for_key("DeepSeek API Key (press Enter to skip)", required=False)

        # Optional: Codex
        print(f"\n{Color.BOLD}Step 2: Codex Backend (optional){Color.RESET}")
        codex_enabled = ask_enable_codex()
        codex_model = None
        if codex_enabled:
            codex_model = prompt_codex_model()

        # Optional: Headroom
        print(f"\n{Color.BOLD}Step 3: Headroom Proxy (optional){Color.RESET}")
        headroom_url = ask_headroom_config()
        if headroom_url:
            print(f"  {Color.GREEN}✓{Color.RESET} Headroom configured: {headroom_url}")
        else:
            print(f"  {Color.YELLOW}⊘{Color.RESET} Headroom disabled (direct API calls)")

        # Write config
        print(f"\n{Color.BOLD}Step 4: Writing Configuration{Color.RESET}")
        config_file = write_config(
            deepseek_key=deepseek_key,
            codex_enabled=codex_enabled,
            codex_model=codex_model,
            headroom_url=headroom_url,
        )

        # Register in every installed orchestrator CLI.
        print(f"\n{Color.BOLD}Step 5: Claude/Codex/Grok Registration{Color.RESET}")
        registered = register_in_supported_clients()

        # Smoke test
        print(f"\n{Color.BOLD}Step 6: Smoke Tests{Color.RESET}")
        smoke_results = run_smoke_test(
            deepseek_key=deepseek_key,
            codex_enabled=codex_enabled,
            codex_model=codex_model,
            headroom_url=headroom_url,
        )

        # Summary
        print_summary(config_file, registered, smoke_results)

        return 0

    except KeyboardInterrupt:
        print("\n" + Color.RED + "Installation cancelled by user." + Color.RESET)
        return 1
    except ConfigError as e:
        print(f"\n{Color.RED}Installation stopped: the existing config cannot be loaded, "
              f"so it was left unchanged.{Color.RESET}\n  {CONFIG_FILE}\n  {e}\n"
              "Fix it (or move it aside), then rerun mcp-brain-router-install.")
        return 1
    except Exception as e:
        print(f"\n{Color.RED}Installation failed: {e}{Color.RESET}")
        import traceback
        traceback.print_exc()
        return 1


if __name__ == "__main__":
    sys.exit(main())

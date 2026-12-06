#!/usr/bin/env python3
"""PATH-first `git` wrapper for Brain Router jobs: blocks `git reset --hard`.

Standalone, stdlib only. The router copies this file to `<state>/guard-bin/git`
with REAL_GIT replaced by an absolute path found at install time (never via
PATH, so the shim cannot call itself), then puts that directory first on the
PATH of every provider CLI it spawns and sets BRAIN_ROUTER_JOB=1 there.

Behaviour:
  * BRAIN_ROUTER_JOB unset  -> exec the real git untouched (the shim is inert).
  * subcommand `reset` with any arg that is a prefix of `--hard` of length >= 3
    (`--hard`, `--hard=x`, `--ha`, ...) before a `--` -> exit 126, message on stderr.
  * everything else (`reset`, `--soft`, `--mixed`, `reset -- file`, status,
    commit, ...) -> exec the real git.
  * global options (-C, -c, --git-dir, --work-tree, ...) are skipped to find the
    subcommand, so `git -C x -c k=v reset --hard` is caught.
  * git aliases are resolved with the real git (`alias.nuke=reset --hard`,
    `git -c alias.r='reset --hard' r`); a shell alias (`!...`) is denied when its
    text has `reset` and a `--hard`-prefix word. An alias chain deeper than
    MAX_ALIAS_DEPTH is denied (fail closed).

Limits (not a sandbox): it only sees a `git` found through PATH. An absolute
/usr/bin/git, another program linking libgit2, or git's own internal resets
(rebase, stash) are not intercepted. Not covered: `git checkout -f`,
`git clean -fd`, `git switch --discard-changes`, `git restore`,
`git read-tree --reset`, `git update-ref`.
"""
import os
import shlex
import subprocess
import sys

# Replaced by the router's installer with an absolute path to the real git.
REAL_GIT = "@REAL_GIT@"
_FALLBACKS = ("/usr/bin/git", "/bin/git", "/usr/local/bin/git", "/opt/homebrew/bin/git")
MESSAGE = "git reset --hard is blocked in Brain Router jobs (Mohan, 6 Dec 2026)"
EXIT_DENIED = 126
MAX_ALIAS_DEPTH = 10

# Global options that take a SEPARATE value argument (the `--opt=value` form is one token).
_GLOBAL_WITH_VALUE = frozenset(
    {"-C", "-c", "--git-dir", "--work-tree", "--namespace", "--config-env",
     "--super-prefix", "--attr-source"})


def real_git():
    if os.path.isabs(REAL_GIT) and os.access(REAL_GIT, os.X_OK):
        return REAL_GIT
    me = os.path.realpath(__file__)
    for cand in _FALLBACKS:  # absolute paths only: PATH would find this shim again
        if os.access(cand, os.X_OK) and os.path.realpath(cand) != me:
            return cand
    sys.stderr.write("git shim: no real git found\n")
    sys.exit(127)


def is_hard(arg):
    """True for `--hard`, `--hard=...` and any unique-prefix abbreviation >= 3 chars."""
    name = arg.split("=", 1)[0]
    return len(name) >= 3 and "--hard".startswith(name)


def split_command(args):
    """(global_opts, subcommand, rest). subcommand is None when there is none."""
    i = 0
    while i < len(args):
        a = args[i]
        if not a.startswith("-"):
            return args[:i], a, args[i + 1:]
        i += 2 if a in _GLOBAL_WITH_VALUE else 1
    return args, None, []


def reset_is_hard(rest):
    for a in rest:
        if a == "--":
            return False
        if a.startswith("--") and is_hard(a):
            return True
    return False


def alias_value(git, pre, name):
    try:
        r = subprocess.run([git, *pre, "config", "--get", "alias." + name],
                           capture_output=True, text=True, timeout=10, check=False)
    except (OSError, subprocess.SubprocessError):
        return None
    return r.stdout.strip() if r.returncode == 0 and r.stdout.strip() else None


def denied(git, args, depth=0):
    if depth > MAX_ALIAS_DEPTH:
        return True
    pre, sub, rest = split_command(args)
    if sub is None:
        return False
    if sub == "reset":
        return reset_is_hard(rest)
    value = alias_value(git, pre, sub)
    if value is None:
        return False
    if value.startswith("!"):
        words = value[1:].replace(";", " ").replace("&", " ").replace("|", " ").split()
        return "reset" in words and any(w.startswith("--") and is_hard(w) for w in words)
    try:
        expanded = shlex.split(value)
    except ValueError:
        return True  # unparsable alias: fail closed
    return denied(git, pre + expanded + rest, depth + 1)


def main(argv):
    git = real_git()
    args = argv[1:]
    if os.environ.get("BRAIN_ROUTER_JOB") and denied(git, args):
        sys.stderr.write(MESSAGE + "\n")
        return EXIT_DENIED
    os.execv(git, [git, *args])


if __name__ == "__main__":
    sys.exit(main(sys.argv))

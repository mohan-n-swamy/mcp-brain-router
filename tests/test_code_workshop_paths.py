"""MSEE-128 guard test: scripts/code-workshop-paths.sh flags retired Mac Code Workshop paths.

Literals are built in parts so this file never matches the guard itself.
"""
import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
GUARD = ROOT / "scripts" / "code-workshop-paths.sh"
NAME = "code" + " " + "workshop"


def _repo(tmp_path, files):
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    for rel, text in files.items():
        p = tmp_path / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(text)
    subprocess.run(["git", "-C", str(tmp_path), "add", "-A"], check=True)
    return subprocess.run(["bash", str(GUARD), str(tmp_path)], capture_output=True, text=True)


def test_tracked_tree_is_clean():
    r = subprocess.run(["bash", str(GUARD), str(ROOT)], capture_output=True, text=True)
    assert r.returncode == 0, r.stderr


def test_flags_each_retired_form(tmp_path):
    forms = [f"~/{NAME}/x", f"$HOME/{NAME}/x", f"${{HOME}}/{NAME}/x",
             "/Us" + f"ers/anyone/{NAME}/x", f'Path.home() / "{NAME}"']
    for i, form in enumerate(forms):
        d = tmp_path / str(i)
        d.mkdir()
        r = _repo(d, {"a.md": f"cd {form}\n"})
        assert r.returncode == 1, form
        assert "a.md" in r.stderr


def test_clean_annapurna_paths_pass(tmp_path):
    r = _repo(tmp_path, {"a.md": "cd $HOME/work/code-workshop/x and $CODE_WORKSHOP\n"})
    assert r.returncode == 0, r.stderr


def test_historical_logs_are_excluded(tmp_path):
    r = _repo(tmp_path, {"history.jsonl": f"~/{NAME}\n", "projects/p/memory/m.md": f"~/{NAME}\n"})
    assert r.returncode == 0, r.stderr

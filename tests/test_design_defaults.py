from mcp_brain_router import design


def test_non_design_prompt_untouched():
    assert design.with_design_defaults("fix the failing quota test") == "fix the failing quota test"


def test_design_defaults_kamakshi_both_modes():
    out = design.with_design_defaults("redesign the daily note screen", None)
    assert "Kamakshi Modern" in out and "dark and light" in out
    assert "17067628535357451897" in out and "6466653045940584965" in out


def test_orange_by_text_or_class():
    assert design.design_system_for("Orange Health lab TAT dashboard UI")["system"] == "orange"
    assert design.design_system_for("ops dashboard UI", data_class="orange")["system"] == "orange"
    assert design.design_system_for("personal reading tracker UI")["system"] == "kamakshi-modern"


def test_idempotent():
    once = design.with_design_defaults("new screen for the vault")
    assert design.with_design_defaults(once) == once


def test_builtin_fallback(monkeypatch, tmp_path):
    monkeypatch.setenv("STITCH_DESIGN_DEFAULTS", str(tmp_path / "missing.json"))
    assert design.defaults()["default_system"] == "kamakshi-modern"

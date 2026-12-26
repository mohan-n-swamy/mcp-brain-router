.PHONY: start

VENV := .venv

$(VENV)/.deps: pyproject.toml
	[ -x $(VENV)/bin/python ] || python3 -m venv $(VENV)
	PIP_NO_CACHE_DIR=1 PIP_DISABLE_PIP_VERSION_CHECK=1 XDG_CACHE_HOME=$(CURDIR)/.venv/.cache $(VENV)/bin/pip install --no-cache-dir -q -e '.[dev]'
	touch $@

start: $(VENV)/.deps
	@tmp_home="$(CURDIR)/.tmp-start-home"; \
	rm -rf "$$tmp_home"; mkdir -p "$$tmp_home"; \
	trap 'rm -rf "$$tmp_home"' EXIT INT TERM; \
	HOME="$$tmp_home" XDG_CONFIG_HOME="$$tmp_home/.config" XDG_STATE_HOME="$$tmp_home/.local/state" XDG_CACHE_HOME="$$tmp_home/.cache" \
	$(VENV)/bin/pytest -q -m "not slow" -k "not test_real_agy and not test_every_gemini_role_id_is_one_agy_lists"

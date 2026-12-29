@AGENTS.md

## Claude Code notes

Shared rules live in `AGENTS.md`, which Codex also reads. Change them there.

- Tests from the Bash tool: `.venv/Scripts/python.exe -m unittest discover -s tests -q`
  (626 tests, about 15 s). Focused: `-m unittest tests.test_<module> -q`.
  The tests use unittest; pytest is not installed in the venv.
- Never start `main.py`, `headless.py`, `gui.py` or tuning workers on this
  machine, even briefly. Locally, use the tests and `scripts/simulate_tuning.py`.
- Large files: search for the symbol, then read only that line range.
  Approximate line counts: `autotune.py` 10,200; `hypertune.py` 3,700;
  `timing_margin.py` 3,000; `hardened_profiles.py`, `recovery.py` and
  `config.py` 2,000 each. For `README.md` (1,900 lines), list the headings
  with `grep -n '^#'` first.
- `logs/` is about 700 MB. Search it by device, event and time, never as a whole.
  Treat `HYPERTUNING_REVIEW.md` and `GAMMA_601_*.md` the same way.
- Never read `.portainer-token` into the conversation. Pass it straight from the
  file, e.g. `-H "X-API-Key: $(cat .portainer-token)"`.
- Read `.codex/TRUENAS_DEPLOYMENT.md` only for deployment or live-operations
  tasks.

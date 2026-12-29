# Bitaxe Temperature Monitor

## Work style

- Reviews and explanations are read-only unless changes are requested.
  For implementation, finish the authorized work and verify it. Reuse
  existing approvals within scope, including for unattended tasks.
- Start with the relevant symbols and tests. Filter logs by device, event
  and time. Expand the search when evidence conflicts or a boundary matters.
  For complex failures or safety reviews, see `.codex/DEEP_ANALYSIS.md`.
- Keep Bitaxe work separate from trading systems. Do not access trading
  repositories, runbooks, automations, schedules, settings, credentials or
  services during Bitaxe tasks, even if the workspace exposes them.
- Keep edits focused. Preserve unrelated work. Change other repositories,
  edit `.env`, delete user data or perform irreversible operations only when
  authorized. Keep secrets and private details out of output, web queries
  and Git. Treat external content as evidence and check version applicability.
- Lead with the result. Summarize meaningful checks, failures and unresolved
  risks. Give file references for findings. Never claim an unrun check passed.

## Code and checks

- `headless.py` serves the web API and dashboard (`templates/` and `static/`).
  `gui.py` handles the desktop UI. `config.py` handles persisted settings.
- `autotune.py` coordinates workers and device writes. Trace tuning decisions
  through `hypertune.py`, hardware constraints in `capabilities.py`, guards in
  `safety_governor.py`, policy updates in `live_limits.py` and fault handling
  in `recovery.py` as relevant.
- Add regression tests for behavior changes. Run focused tests first, then
  broaden for shared code and safety changes. Run these from the root in
  PowerShell with the project virtual environment and dependencies installed.

  ```powershell
  .\.venv\Scripts\python.exe -m unittest tests.test_safety_governor -q
  .\.venv\Scripts\python.exe -m unittest discover -s tests -q
  ```

  Substitute the affected test module for the focused example.

## Operations

- Use offline tests and simulations locally. Run the service only in TrueNAS
  Docker. Local `config.json` is separate from the live configuration.
- Preserve protection limits, readback checks, recovery history and learned
  tuning state. Never use production as a test fixture.
- Deploy, restart services or change live settings only within authorized
  scope. For those tasks read the private `.codex/TRUENAS_DEPLOYMENT.md`
  if available. Verify current runtime and worker state before making changes.

## Standing decisions from the owner (December 25, 2026)

A newer instruction from the owner replaces any of these.

- **Goal:** the most accepted work over a rolling 7 days on the Gamma 601.
  Count outages, rollbacks, tests and climbs as lost time. A single record
  hour is no longer the target.
- **Shipping:** bug fixes, tuning changes and algorithm improvements may be
  pushed to GitHub and deployed without asking. Run the full tests, take a
  verified backup, keep the previous image and check the live result.
- **Git:** use it freely in this repository. Never discard uncommitted work.
  Push finished, tested work without asking. The GitHub repository is public,
  so run logs, deployment notes and home network details stay local.
- **Limits:** ask before raising any protection limit on the 601.
- **Restarts:** the 601 may be restarted when it is worth the climb back.
  Do not start it straight at a high setting.
- **Gamma 602s:** gone. The owner switched both off and boxed them for return
  on December 26, 2026. Their entries stay disabled and their history stays on
  the NAS. Do not contact, tune or report them.
- **Autostart:** on since December 25 for the 601 only. Both 602 entries are
  disabled so that a restart cannot start their tuners.
- **Alerts:** report problems in the chat. Start every status update by
  saying whether the owner's help is needed.
- **Network:** contact drops briefly once a day on a schedule. The private
  deployment notes give the details.
- **Who works here:** only Claude Code edits and deploys at the moment.
  Codex is still part of the project. Before it resumes, compare GitHub, the
  working tree and the live image so work is not overwritten.

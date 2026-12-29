# Bitaxe investigations

Use the relevant steps for audits, hard-to-reproduce failures, or changes
that might affect miner safety. Skip steps that cannot affect the conclusion.

1. State the symptom, expected behavior and affected version. Distinguish
   working tree, built image, deployed code, saved settings and live telemetry.
2. Trace the affected path from input through validation and policy to the
   device write, readback, persistence and recovery. Check other callers of
   shared code. For differences across repositories, identify the authoritative
   contract and the revisions actually involved.
3. Test competing explanations against a narrow timeline. Check device
   identity, firmware, units, stale or missing samples, restarts and concurrent
   workers where relevant. Separate measured results from estimates.
4. Prefer an offline reproduction, fixture or simulation. For tuning work,
   see the repeatable checks in `GAMMA_PREFLIGHT.md`. Exercise boundary
   values, rejected writes and recovery as appropriate. A passing simulation
   cannot establish a safe operating limit on a physical miner.
5. Verify the fix and adjacent failure paths. Report high-impact findings
   first with locations, evidence, uncertainty and remaining validation.
   Distinguish pre-existing failures from regressions.

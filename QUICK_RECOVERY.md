# Returning a Bitaxe to productive work

**Local worker integration, December 23, 2026.** The worker records
naturally occurring recovery ramps. Each move uses the normal dispatcher,
readback and protection checks. The controller never schedules a restart
to gather route data. The existing restart tests keep their schedule.

## Timing the return to a proven rate

The performance panel separates three measurements.

* **First minute** requires a full rolling minute at one measured clock and
  voltage. Both the time-weighted rate and the firmware minute must reach
  the goal. Shares must advance with no rejection, counter reset or gap.
  The elapsed time includes startup and all intermediate holds.
* **Useful hour** uses complete wall-clock coverage and adjusts for pool
  accepts and rejects. Offline replay reports the first complete calendar
  minute and rolling hour at each 100 GH/s milestone from 2 TH/s. These
  buckets can cross settings and differ from the live fixed-setting timer.
* **Profile certification** uses the existing tier at one exact operating
  point and the lower of the tenth percentile of window medians and the
  median of within-window tenth percentiles. It checks the underlying
  values before display rounding. Each milestone prefers the highest
  earned tier and then the closest sufficient floor. The panel also shows
  candidates still earning their tier. Reaching a milestone never initiates
  a reboot or pauses a climb to wait for a higher tier.

### Rapid ramp on an uninterrupted miner boot

A valid same-boot checkpoint still takes priority. Where a controller
replacement or worker start falls back to the low recovery pair, an Active
Gamma 601 can use a supervised measurement trace for the same setup and
boot. The worker must complete its normal healthy startup interval of at
least two minutes. No trace, a changed setup, an old trace, a reboot, a
later fault or a failed attempt leaves the ordinary controller in charge.
The existing restart and fault paths retain their separate eligibility
rules. Neither 602 uses the 601's measurements.

The worker compares the trace with the last seven days of qualified
windows. It chooses the furthest covered setting with an active Bronze
or better profile and at least three qualified windows. It checks every
intervening timing floor and cooldown. Only a single clock or voltage
change can be sent at a time. Low-load clock steps can be up to 25 MHz.
At the tuning minimum they taper to at most 5 MHz. Voltage steps are at
most 5 mV. Current, power, input, temperature, domain, pool, motion and
recovery checks can stop any move. Each advance needs accepted work. Arrival
starts a new full tuning baseline. Short ramp samples never count toward
a tier, a checkpoint or a reboot test.

During replay, only voltage preparation at the recovery clock gets extra
time for hardware errors to settle. The next measured move must keep the
clock fixed and raise voltage by at most 5 mV, no higher than the tuning
minimum. For the first 30 seconds at that step, even three consecutive
warnings can settle if no sample exceeds twice the configured error limit
or 2%, whichever is lower. A new warning never restarts the timer. The
worker retains every reading. The mean, both latest readings and the
fresh check immediately before the write must all meet the configured
limit. Persistent errors still end the ramp.

At the tuning voltage minimum and before any clock increase, the stricter
half-limit average and ordinary stop rules apply. The grace period never
applies to a hardware fault, missing work or a protective limit. It does
not change which supervised traces qualify or clear an earlier failure.

The operator evidence file lives beside the miner's performance database.
Replace the SQLite file suffix with `.ramp.json` for its name. Version 1
stores `version`, the matching operating history `context` and `readings`
from one continuous supervised trial. Keep it private. Each reading
contains the Unix time `at`, uptime `up`, requested MHz and mV (`f`, `v`),
measured MHz and mV (`clock`, `mv`), instantaneous and one-minute GH/s
(`ghs`, `one`), cumulative `accepted` and `rejected`, hardware `error`
in percent, four `domains`, watts `w`, regulator amps `a`, temperatures
`asic` and `vr` in Celsius, and input mV `vin`. The first reading is the
safe pair. Never combine separate attempts or include the return steps.
The file provides observations only. It cannot change a limit.

### Returning through proven settings

An Active Gamma 601 can also return without a recorded trace. This applies
after a pool loss cut the core power, or after a controller restart that
falls back to the recovery pair. The miner must have been up for at least
ten minutes. A crash, an unexpected reboot, a current trip, an emergency pause,
or a drop below the tuning range unrelated to a pool loss in the last 24 hours
leaves the ordinary climb in charge. An ordinary load cut also does, until three
full windows within 50 MHz of it have followed. So does a cooling warning, until
three full windows at most 10 MHz and 10 mV lower have. Those windows must be below
both temperature stops. A warmer
room raises that warning too. Rapid heating also derates the miner and keeps
the full 24 hours. The return waits while a cooling warning is showing.

The same return runs in two cases without a drop. After a controller switch
that kept the live setting, the worker looks once for a faster proven setting.
It also looks when the search settles on a maximum, at most every two hours,
because short comparisons are noisy. It never plans a route to a lower clock.

The worker plans once, after every hold from the interruption has cleared:

- The target is the fastest reachable setting with room below the ramp's
  current, power and temperature stops. It must be Bronze or better with at
  least three qualified windows in the last seven days, or confirmed by the
  optimizer with at least twelve and no recorded failure.
- Every step must be a setting with qualified windows on the same setup in the
  last 14 days. Its three latest windows must sit below the return's current
  and power stops, so one warm evening does not bar it. From the tuning range
  up, those readings are corrected for the change in room temperature since,
  by 0.5 W and 0.38 A per °C. The room comes from the last ten steady minutes
  in that range, if they are under three hours old. The live reading must stay below the same
  stops at every step. A return does not start above them.
  A voltage step can also sit between two proven voltages at the
  same clock. Below the tuning range it can rely on a higher proven clock at
  that voltage. Learned minimums and cooldowns still apply.
- Moves are the same size as in a supervised ramp and use the same checks
  before each write. Settings with low measured errors are preferred.

A failed step is avoided for a day, or until it has three new qualified
windows. The ordinary climb takes over there. If the step failed on errors, work
or a share, which can happen by chance in a short sample, the worker plans the
rest of the route again once the ordinary climb has passed it with a full
window. That one window also clears the step for later returns. If a blocked
step hides the whole route, the worker plans again for up to two hours as the
ordinary climb moves up. A load limit, a fault or an outside change ends the
return. A dropped connection or another pool loss is not a failure. The worker
plans again from the current setting after three minutes of steady contact. All
of these retries together are limited to five. Arrival starts
a new full baseline. Nothing on the way counts toward a tier or checkpoint.
`hypertune_recovery_resume_tuning` turns this off together with other fast
returns.

## Qualification tiers

Each tier belongs to a single miner and exact requested MHz/mV pair. A
current optimizer qualification and fresh eligible evidence are required.
The longest continuous eligible run since failure determines the time credit.
Separate trials cannot be added together. The worker counts distinct passed
restart verifications at that pair after the last failure. A restart request,
API outage or controller replacement earns no restart credit by itself.

| Tier | Continuous healthy time | Verified restarts | What it enables |
| --- | ---: | ---: | --- |
| Bronze | 30 minutes | 0 | A place to park for a controller update |
| Silver | 2 hours | 1 | A guarded climb after a clean operator restart |
| Gold | 8 hours | 2 | Preferred over Silver after a clean operator restart |
| Platinum | 24 hours | 2 | A candidate for the measured route after a fault |

Platinum also needs 120 eligible windows, two distinct UTC dates, full
restart qualification and any stricter configured requirements. An ordinary
recovery still follows its configured policy. A measured route must also
pass the independent checks below. The registry derives tiers from the
existing ledger without resetting the original accreditation. Changing the
power-supply revision, cooling, firmware or current-policy context separates
the evidence. Check the current tier, best run and restart count in the
performance panel or under `hardened_profiles` in `GET /api/autotune/status`.

### Controller updates

1. Stage the replacement code and image first. Keep settings, persistent
   storage and device setup unchanged. Use **Hold for maintenance** to stop
   opening trials without choosing a lower setting. **Prepare for update**
   also permits parking. It sends `{"enabled":true,"prepare_update":true}`
   to `PATCH /api/autotune/maintenance/<device_id>`.
2. The worker finishes the current comparison and returns to its baseline.
   It prefers a qualifying current pair, then a reachable Bronze or higher
   pair with the best estimated floor. Clock reductions come before voltage
   reductions, one axis at a time, at most 5 MHz or 5 mV per step. Protection
   and measured readback still apply. Without a reachable tier the normal
   three-window checkpoint can qualify at the current baseline.
3. The worker requires a saved same-boot checkpoint and two consecutive
   healthy readings that pass the reconnect checks. Readiness expires after
   12 seconds without a fresh reading. A failed check leaves the controller
   online. Inspect the reason on the dashboard. **Resume comparisons**
   cancels the hold, including any hold left after a timeout or partial request.

Run the following from the candidate checkout with the project environment.
Supply the monitor base URL and the canonical device ID from worker status.

```powershell
.\.venv\Scripts\python.exe prepare_update.py --monitor $monitorUrl --device $deviceId
```

This requests preparation and reports readiness once. It leaves the hold
active. Repeat `--device` for additional supported workers. The default
wait is 1,800 seconds, configurable with `--wait-seconds`. For an automated
rollout, append `--deploy` followed by a trusted local executable and its
arguments as the final option. The executable must only replace the
controller using the staged build. The script checks the installed and
candidate reconnect functions and checkpoint identity rules for a matching
signature. A mismatch requires review before a rollout. This check cannot
predict configuration edits, missing volumes or a different image supplied
by the deployment command.

With `--deploy`, the script calls the executable once after all selected
workers are ready. It waits up to ten minutes for replacement workers to
confirm the original settings, uninterrupted miner uptime and verified
checkpoint startup. The new controller repeats startup health checks.
Failure after replacement requires inspection. The script never attempts
another deployment or a miner reboot.

The power row compares the live reading with the strict reconnect ceiling.
An extended-budget Gamma 601 without cooling pressure can use up to 97%
of its budget for a same-boot reconnect. Other supported cases retain the
95% cap. A lower trial or hard limit takes priority. At the ceiling the
worker must wait. Saving a checkpoint alone does not confirm readiness.

Only selected workers are checked. A shared controller replacement interrupts
all its workers. The current 601 supports same-boot checkpoints. The two
602s lack the required current telemetry and follow normal startup. A build
without update preparation cannot use this gate for its own replacement.

### Clean miner restart

Only a restart requested through the monitor and observed by the running
worker can start this climb. The miner must return to its exact pre-restart
pair and pass the existing restart verification. The worker prefers Platinum,
then Gold, then Silver, comparing estimated floors within a tier. It checks
weather, caps, timing, projected load and fresh measured work at each step.
An interruption or failed check cancels the climb. At the destination it
requires the configured recovery soak before returning to tuning or holding.
This earns no post-crash recovery credit. Automatic restart tests, fault
handling and unplanned resets cannot start this path.

## Recovery fixes in the local worker

Two changes can shorten ordinary recovery independently of route planning.
They do not change the reboot-test schedule or the gates for qualification.

- [Expected work during startup](./autotune.py#L1095) uses a rate per MHz
  from chip geometry or a paired firmware rate and requested clock. With
  one BM1370, 525 MHz gives 1,071 GH/s expected and a 535.5 GH/s check
  at the current 50% minimum. A transient 50 MHz actual reading still
  fails the clock check. It can no longer inflate the expected work for
  the entire recovery attempt.
- [Reconnecting to the same boot](./autotune.py#L1127) records which check
  failed. If the only issue is a low instantaneous rate at least 85% of
  the higher of nominal and firmware expected work, the worker may wait
  one poll, capped at five seconds, for a fresh reading. Uptime must
  advance on the same device and firmware. The new sample must pass all
  original checks including the full rate threshold. A second failure
  takes the normal fallback. Startup verification still runs after a
  successful reattachment.

### Recovering from a startup clock reading

[ESP-Miner v2.15.4](https://github.com/bitaxeorg/ESP-Miner/blob/v2.15.4/main/tasks/power_management_task.c#L87-L96)
initializes the measured clock to 50 MHz. If a Gamma 601 enters protective
rollback at that instant, even a healthy 525 MHz recovery would appear to
be an increase from 50 MHz. The worker can verify the exact recovery setting
again when the saved request was higher and the saved clock was 50 MHz.
The clock and voltage must match the recovery pair, including the required
voltage movement. Device identity, fault, current, temperature, input voltage,
power and mining health checks still apply.

The worker requires at least 120 seconds of continuous proof, or the full
configured verification interval if longer. Uptime and accepted shares
must advance. Rejections, gaps, resets and mismatches invalidate the run.
The worker records `boot_rollback_requalified` on success. A stuck clock
keeps the rollback pending. This check gives no restart credit, changes
no limits and never requests a reboot.

### Recovering after AxeOS powers the core down

[ESP-Miner v2.15.4](https://github.com/bitaxeorg/ESP-Miner/blob/v2.15.4/main/tasks/power_management_task.c#L31-L56)
stops mining when every configured pool is unreachable. It winds the clock
down to 50 MHz, cuts VCORE and reports an ASIC temperature of −1 °C. When a
pool returns it restores the last saved voltage. The worker requests the
recovery pair as soon as it sees the missing temperature, so the core
restarts at the lower setting.

A reading at or below 100 mV shows no direction of movement. Raising VCORE
from there to the recovery pair would look like an increase and leave the
rollback pending indefinitely. The worker keeps the last energized reading
as the reference. If it only has an unpowered one, including one saved by
an earlier release, it requires the full verification described above at
the exact recovery pair. All of the same checks apply, whatever clock
was reported while the core was off. A core still at the old voltage
keeps the rollback pending.

The clock takes several seconds to wind down before the core loses power. A
reading saved in those seconds, such as 140 MHz while 1,040 MHz was still
requested, also makes 525 MHz look like an increase. Any saved clock more than
5 MHz below its own request therefore needs the same full verification. The
core voltage must still show its fall to the recovery pair.

## Two goals, one set of protections

| Goal | How the planner chooses among eligible, reachable profiles | After arrival |
|---|---|---|
| Restore output | Highest conservative hashrate, then shortest median ramp, then least lost work | Verify the profile and hold it for production. |
| Resume tuning | Shortest median ramp reaching at least 95% of the last sustained rate, then least lost work | Verify the profile, then collect a fresh tuning baseline. |

The default for an Active worker is to resume tuning. Disable
`hypertune_recovery_resume_tuning` to hold after a verified restore.
The hold is local to that worker and can be released with **Resume
comparisons**. The default does not change a miner's operating mode.
The 95% cutoff guides selection. Actual recovery rates can vary.

Use a complete, representative hour of useful work before the interruption
as the reference. Use the registry's conservative recovery hashrate floor
for candidates. A momentary peak, an advertised rate or a clock setting
cannot establish either value. Report the selected floor and its gap to
the reference even when the highest eligible profile falls well short.

## Decision sequence

1. **Classify the interruption.** On the same uninterrupted miner boot,
   use the existing [checkpoint validation](./autotune.py#L1127). A
   verified reconnect keeps its settings. A missing checkpoint or unknown
   cause falls back to ordinary recovery. Never infer a healthy reboot
   from a network gap.
2. **Leave fault handling in charge.** A real reset or power interruption
   requires verified startup health. Preserve restart budgets, cooldowns,
   commissioning, fault containment and any lower runtime cap. An
   unexpected reset or crash also needs the failed point identified.
   An ongoing restore or verification takes precedence.
3. **Find eligible destinations.** [Preview the registry](./hardened_profiles.py#L1557)
   using its current restart qualification, age, weather, device, firmware
   and cooling checks. Exclude failed settings, including on the way up.
   The measured route requires Platinum even if a shorter ordinary restore
   policy is configured.
4. **Compare measured routes.** [The planner](./recovery_planner.py#L133)
   requires matching device, setup, environment, event type and verified
   sequence so far. It compares prefixes observed on at least two distinct
   earlier boots since the last failed attempt in that context. This
   minimum keeps an isolated success from becoming a reusable route.
   It never joins fragments from different boots. No matching history
   leaves ordinary recovery in charge.
5. **Recheck one step at a time.** Only one axis may increase per step.
   Apply the tighter of restoration and board-specific step limits.
   Check recovery authorization on every interval. Check projected power
   on the first move using the latest peak and slope. Retain measured
   output-current requirements wherever the board supports them.
   Future points remain estimates. The worker verifies both axes and
   waits for a fresh healthy window before reconsidering the next step.

## What the worker records

[RecoveryRoutes](./recovery_routes.py) starts from the existing restore
request after a detected crash or unexpected reset. Network reconnections
use the separate same-boot checks. A planned restart remains under the
existing test and verification path. The offline planner can model more
event types than the worker can positively identify.

- Use a complete hour ending no more than 30 minutes before the event as
  the reference. The journal begins learning only after startup,
  commissioning and the normal health gates permit optimization.
- A step includes the settings request, measured readback, settling and a
  complete observation. The journal records elapsed seconds, peak power
  and integrated work. Gaps longer than 12 seconds, missing telemetry,
  counter resets, rejected work, reversals and failed readbacks prevent
  reuse.
- A journal entry starts unverified. It can supply evidence only after
  a verified recovery soak or a normal return to a stable, independently
  measured anchor. A normal climb confers no restart accreditation. Only
  the existing [profile registry](./hardened_profiles.py) can supply an
  eligible destination. The route cannot overrule an ongoing restore.
- The setup includes policy, firmware, cooling and **Supply revision**.
  Increase `hypertune_supply_revision` for the affected board when its
  supply or wiring changes. Hardware replacement cannot be detected
  automatically. Limits still need to match the actual equipment.
- The environment uses 5 °C outdoor bands in addition to the registry's
  environmental tests. The journal estimates a boot from uptime and
  wall time and groups estimates within 30 seconds. It requires at
  least two independent boots with the same sequence after any failure.
  Unavailable evidence leaves ordinary guarded recovery in charge.
- Check measured ramp time, verification time and lost work against
  subsequent natural recoveries. Route evidence lives in the per-miner
  performance database. It cannot release a cooldown or quarantine.

## Measuring results

The Dec 22 controller restart on the 601 is a baseline case. The miner
stayed powered on. Its last complete hour delivered 2.16130 TH/s.
After a failed checkpoint check, the first full hour above 95% ended
5 h 01 min after startup. Matching the reference took 19 h 27 min.
Those elapsed times include the measurement hour and ongoing optimization.

Run [the history report](./replay_recovery.py#L22) on a closed, consistent
copy of one controller performance database with any SQLite write-ahead
log already incorporated. Use timezone-aware times and a prior hour ending
on a minute boundary. The filename below is illustrative.

```powershell
.\.venv\Scripts\python.exe replay_recovery.py .\logs\performance-copy.sqlite3 --prior-end 2026-12-22T01:40:00-07:00 --start 2026-12-22T01:41:11-07:00 --until 2026-12-22T22:10:00-07:00
```

The report scores the first complete post-event hours reaching 90%, 95%
and 100%. It ends at the next recorded reboot, planned restart or controller
boundary. Partial minutes and gaps count toward elapsed time and are
reported as unscored seconds. The net shortfall compares covered work with
the prior rate for the same covered duration. A negative value means the
covered interval delivered more than the reference. A missing milestone
means the recording cannot establish it.

The [synthetic two-goal test](./tests/test_recovery_planner.py) uses four
200-second steps to full output and three to a nearby profile. Both add
the same 1,800-second verification. This illustrates target selection.
The simulation alone cannot establish a speedup after a physical restart.

```powershell
.\.venv\Scripts\python.exe -m unittest tests.test_recovery_planner tests.test_replay_recovery -q
```

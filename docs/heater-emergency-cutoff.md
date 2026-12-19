# Heater emergency cutoff

Version 0.8.3 adds this opt-in native guard feature. Its new bindings are not valid
in 0.8.2 or earlier. Installing code does not select or arm a shared
cutoff automatically. Keep device commands disabled while commissioning wiring.

## Shutdown stages

The native heater guard remains independent of the comfort-enable switch:

1. Request the heater's native climate **Off** and require fresh mode/action
   feedback. A service returning successfully is not an Off acknowledgement.
2. If shutdown remains unconfirmed, cut the dedicated heater outlet when one is
   explicitly bound and still in the heater's physical power path.
3. If that stage is absent or fails to confirm shutdown, request the separately
   bound shared **AC output Off**, but only when its fallback flag is enabled.

Fresh heater-only current that contradicts Off prevents cached mode feedback
from counting as shutdown. Aggregate output alone cannot establish that the
heater remains on. A heater becoming unavailable after a confirmed outlet cut is
expected and does not by itself justify escalating to shared AC.

Shared AC can supply network equipment and other loads. Approve that collateral
outage and identify a local recovery path before enabling the fallback. An AC
output control is distinct from whole-station power, DC output and charging.
If the cut removes the command or feedback network, status remains **requested,
unconfirmed**; losing contact does not prove either success or failure.

### Supply evidence

The [auxiliary supply policy](auxiliary-supply-policy.md) replaces software input/output watt ceilings and the circuit exception with battery above 40% and verified AC supply. Input, circuit and phase voltage are diagnostic. Genuine stop failure, native-Off timing, optional physical cutoffs and aggregate-stop corroboration remain independent. Unsupported AC provenance safely inhibits auxiliary heat.

All dedicated restoration outside explicit commissioning now requires `house_climate.approve_heater_restore` approval. Existing verification deadlines below still apply. Explicit recovery reads physical Matter relay feedback without operating the relay or refreshing the HA cache. Other heads/fans can continue while the auxiliary obligation remains persisted separately.

## Private wiring

Merge these synthetic examples into `home_climate_bindings.json`; retain your
actual identities and every other section, including heads, rooms, fans,
windows and outdoor sources. This is not a replacement for the complete file.

```json
{
  "heater": "climate.auxiliary_heater",
  "power": {
    "heater_switch": null,
    "heater_current": null,
    "battery": "sensor.reserve_battery",
    "circuit_power": "sensor.shared_circuit_power",
    "input_power": "sensor.reserve_input_power",
    "output_power": "sensor.reserve_ac_output_power",
    "wall_phase_a_voltage": "sensor.supply_a_voltage",
    "wall_phase_b_voltage": "sensor.supply_b_voltage",
    "emergency_ac_switch": "switch.reserve_ac_output",
    "emergency_ac_fallback_enabled": false
  }
}
```

`null` explicitly means that the individual outlet or heater-current meter is
absent. Retire disconnected equipment from these roles: its Off state or old
reading is not evidence about the heater. A direct connection is supported
without requiring any particular smart-plug provider, but automatic auxiliary
Heat is inhibited until an available emergency AC path is explicitly enabled.
Supplying an AC entity without setting the boolean to `true` does not arm it.

When an approved dedicated outlet or meter is installed, bind its real
`switch.*` or current `sensor.*` entity instead of `null`. Current must be in A
or mA. Aggregate AC watts do not replace heater current, and an absent meter is
unknown rather than a fresh zero. Configured meters keep their existing
freshness checks. The dedicated and shared AC switches must be distinct.

### Dedicated load meter

**Available from 0.8.7; not accepted by 0.8.6:** a dedicated heater watt sensor can replace
the amp input through optional `power.heater_power`. Use an actual heater-only
sensor in W or kW, rather than aggregate battery output or wall power. Select
one meter; a configuration with both non-null `heater_power` and
`heater_current` is rejected explicitly.

```json
"heater_current": null,
"heater_power": "sensor.auxiliary_heater_power"
```

Existing amp configurations, absent/null watt bindings, switch-only wiring and
direct paths retain their existing meaning. Energized supervision and stop
corroboration require finite, nonnegative readings with trusted timestamps no
older than 180 seconds. There is no general startup or stale-low exemption;
bounded isolated recovery is described below. Unchanged HA reports can
renew `last_reported`; a Prometheus scrape alone cannot. HA entity report age
also does not prove the age of a physical device measurement.

The watt path uses **strictly below 100 W** as an operational low-load boundary,
allowing ordinary standby/fan load while distinguishing substantial heating.
It is not derived by converting the legacy 1 A bound to watts, a device rating,
or proof that electricity is physically isolated. Commission supported fan
modes and stop behavior before live use. The legacy amp boundary remains
strictly below 1 A; neither input implements a standalone RMS-overcurrent trip.

Fresh native **mode Off** remains mandatory for a requested stop. Trusted low
watts must be reported after that request to provide electrical corroboration;
pre-command, restored, assumed or expired readings do not qualify. Thermostat
idle is not mode Off. A valid native Off report can remain state-only while
asynchronous watt evidence arrives; this does not extend the five-second
native acknowledgement deadline or turn old high watts into a new sample.

Explicitly approved watt-based outlet restoration needs fresh low watts after the actual
Off request made during restoration. A stale zero is never electrical proof.
Switch-only wiring still requires manual verification instead of automatic
outlet restoration.

### One wall-meter report near Off

For an ordinary wall-relay stop, the guard can wait for one more meter
report if the first high reading may include pre-stop heating. At dispatch,
the relay must be On, the thermostat must report active heating, and a
trusted reading from the preceding three seconds must show at least 100 W.
The guard must be healthy and available for automated control.

1. Require a fresh thermostat Off report. Mode Off with action still heating
   is incomplete. The first qualifying Off fixes the timing reference.
2. A single post-command high report within 1.25 seconds of that reference
   can overlap the stop. This covers a roughly one-second report interval
   plus 250 ms of jitter. The guard shows `awaiting_meter_followup` and
   blocks new activation. Rechecking a cached sample consumes no report.
3. Require a trusted reading below 100 W after both Off and the high report.
   Allow at most **three seconds from the high report**, capped by the
   **original five-second deadline**. Neither clock restarts. A second
   high report, even at exactly the same wattage, triggers cutoff immediately.
   Invalid feedback, loss of Off, a relay transition or expiry also fails
   verification. A high reading after a confirmed stop still triggers cutoff.

This rule never applies during recovery or commissioning. Once physical relay
Off is verified, the meter can go silent. The guard does not require a new
zero, infer zero from silence, or resume automation on a timer after a
shutdown fault. Leave power Off until supervised recovery. After manual
restoration and verified acknowledgement, the 60-second stability wait and
any remaining trip cooldown apply.

### Recovery while the dedicated relay is isolated

From 0.8.8, an observed, guard-owned relay cutoff is separate from energized
meter supervision. Some dedicated meters stop reporting while the relay is Off;
their readings expire before the five-minute cooldown ends. For a matching,
trusted cutoff whose relay remains Off and available, explicit restoration
approval and fresh battery/verified supply can qualify the existing 60-second
safe interval and five-minute cooldown. The meter stays unknown, rather than
being replaced with zero. Advisory circuit telemetry cannot block this path;
fresh post-cut heater load still contradicts isolation.

This path does not apply to an unowned or manually changed outlet, restored or
assumed relay feedback, wiring mismatch, manual/shared emergency recovery,
pending service work or a missing meter binding. On/unavailable/removal events
invalidate the observed isolation even if later cached state says Off. A
restart or observation gap exceeding the freshness limit requires new trusted
relay-Off feedback and a new safe interval; stored ownership alone is not proof.

Before On, restoration intent is persisted and current ownership and external
safety are rechecked. The relay may boot the heater in its retained Heat mode,
so comfort stays inhibited through a single ten-second verification window for
On feedback, native Off and fresh post-request low-meter evidence. Failure,
contradictory feedback or cancellation recuts and retains inhibition. A manual
relay change during restoration quarantines automatic recovery; the guard never
automatically restores shared AC. Whether a physical heater reconnects within
that window remains a separate supervised commissioning check. No JSON changes
are required by this recovery policy.

Meter identity participates in persisted ownership. Adding or changing a watt
meter during a retained claim requires manual wiring recovery; unchanged
legacy bindings do not acquire a mismatch merely because the new optional
field is absent or null. Keep comfort control and live permission Off before
editing private bindings, explicitly reload the integration in Preview, then
verify units, freshness, ownership and any required acknowledgement before
coordinating live use. This feature never enables shared AC fallback or
automatically restores shared AC.

### Supervised recovery after the ordinary attempt limit

Use this separate maintenance action only after the three ordinary restore
attempts are exhausted and the guard still owns a matching, physically
verified Off dedicated relay. It does not require manually cycling the outlet
and does not change ordinary recovery. Keep the comfort controller stopped
and live protection enabled. Wait for the applicable cooldown, healthy supply,
a matching trusted dedicated watt meter, and no unresolved equipment jobs.
Shared AC fallback must already be disabled; the action does not change it.
Remain beside the heater for the entire session and have a reliable local
means to cut power immediately if it unexpectedly heats or you must leave.

```yaml
action: house_climate.supervised_heater_restore
data:
  confirm: true
  operator_present: true
  local_cutoff_available: true
```

Each field requires an explicit boolean true. Home Climate consumes a separate
one-shot grant durably before sending relay On. Interruption or restart does
not re-arm the grant or authorize another On. A failed attempt retains the
lockout and the history of exhausted ordinary attempts; it never restores shared AC.

The relay still has a short On acknowledgement deadline. After verified On,
the starter window is 70 seconds for a first fresh low-watt report (a full
one-minute reporting period plus margin). Observations are checked frequently,
but checking a cached state never makes it fresh. A zero from before On or
after cutoff cannot qualify. A slow meter cannot detect heat continuously:
the appliance may heat before the first reading or between readings. The
operator must be present, watching the unit and ready to cut power locally.

Only trusted, fresh dedicated draw strictly below 100 W permits the longer
native reconnect phase. The watt reports must keep arriving within their
cadence deadline. Observed heating, unsafe or invalid powered data, loss of
supply, or an interruption ends the attempt immediately. A missing report
alone is allowed only until its deadline. Home Climate requests native Off
after reconnect and requires a fresh Off acknowledgement and a new low-watt
report after Off dispatch. Successful service completion by itself proves
neither. Any failed phase requests a dedicated cutoff; if the cutoff itself
cannot be verified, use the local cutoff and verify the heater is off. Progress
and result are exposed as `supervised_recovery` on **Heater power guard**.
The action does not start heater demand or re-enable the comfort controller.

### Supervised dedicated-relay commissioning

The new `house_climate.commission_heater_relay` action is a deliberate physical
test; **0.8.8 does not expose this action**. Installing the change does not run a
test. It does not create an overload, alter telemetry or disable a protection.
Use it only when present beside the heater with a local means to stop it.

The action requires Controller enabled **Off**, live equipment commands
permitted, the heater guard **Ready**, and no retained equipment ownership,
recovery, uncertain commands or pending service work. The native heater must
already report trusted, fresh **Off** with fresh dedicated low-load evidence:
strictly below 100 W on the watt path or below 1 A on the current path. The
dedicated relay must report trusted On, and battery and verified AC supply must satisfy normal recovery eligibility.
Input/output totals and phase voltages impose no software ceiling. Switch-only/direct wiring
cannot run this test. Shared AC fallback must already be disabled; the action
does not change that setting and never commands shared AC output.

After checking those prerequisites, deliberately invoke it once from
**Developer Tools → Actions → YAML**:

```yaml
action: house_climate.commission_heater_relay
data:
  confirm: true
```

`confirm` must be the boolean `true`; omitted, false, numeric and string values
are rejected. The action persists its intent before cutting only the configured
dedicated outlet. Its successful return confirms that initial cut, **not** a
passed recovery test. Keep Controller enabled Off and watch the bounded
`commissioning` attributes on the Heater power guard sensor. Comfort control
cannot be enabled while the test is active or its actual command/cleanup work
is still pending, including after a failed test result.
Versions 0.8.9 and 0.8.10 kept this result internally but accidentally omitted
it from the sensor attributes. The corrected sensor exposes the bounded result
on the same entity; there is no separate commissioning entity to find.
The diagnostic records the current status/reason and bounded start/finish
timestamps. A completed result remains historical after restart, with invalid
or unavailable stored timestamps shown as null. Restarting an active test still
interrupts it and requires manual recovery; a previous `passed` result is not
current readiness or authorization to resume a test.
The overall commissioning authorization lasts at most 600 seconds,
including the five-minute cooldown and command or persistence waits. Expiry
requests dedicated relay Off and retains manual recovery; it cannot guarantee
when a wireless command or physical cutoff completes. A late On or a service
that ignores cancellation remains tracked, with comfort blocked while actual
command or cleanup work is pending, even beyond the authorization deadline.

The test uses actual guard-owned cutoff evidence and the ordinary 60-second
safe-load qualification plus five-minute cooldown; those periods overlap. It
then allows one guarded restoration attempt. In released 0.8.9, one ten-second
window covers relay-On feedback, a native Off request and fresh post-request
low-meter evidence; it is not extended for device boot or HA reconnection.

#### Staged watt-meter commissioning

Available in 0.8.10, the staged path applies only to this explicitly invoked,
supervised test when a dedicated **watt** meter is selected.
It does not change explicitly approved recovery, its ten-second verification
window and maximum of three attempts, or the existing amp-meter path. There is
no new JSON threshold or command parameter to enable the stages.

The staged watt path separates relay, load and native-control evidence:

1. Obtain trusted relay-On acknowledgement within the existing ten-second
   command window.
2. Obtain the first trusted dedicated reading **strictly below 100 W** within
   30 seconds of relay-On dispatch, the earliest possible energization. Its
   report timestamp must be strictly later than the actual trusted On feedback.
   The acknowledgement wait consumes part of those same 30 seconds; it does
   not start an additional window. This is an explicitly supervised period
   without new post-On load evidence; it is not an unattended startup grace.
   A cached zero from before power restoration cannot satisfy it.
3. Keep every observed dedicated reading trusted and below 100 W while waiting
   for native climate control to reconnect. The gap since the last accepted
   low-watt report must never exceed 30 seconds, independently of whether the
   native reconnect deadline has elapsed. Fresh native readiness has at most
   300 seconds from relay-On dispatch. A later low report cannot erase an intermediate
   high, invalid or missing report or restart a failed window.
4. Request native **Off**, then require its fresh acknowledgement within the
   existing ten-second command and acknowledgement budget, including queue or
   service waits. Thermostat idle or completion of the service call is not that
   acknowledgement.
5. Require a new trusted reading below 100 W strictly after actual native-Off
   dispatch, within 30 seconds of that dispatch. This meter deadline includes
   the native acknowledgement wait; it is not an extra 30 seconds after Off is
   acknowledged. Low readings from the preceding stages cannot substitute for
   this post-command evidence.

All stage deadlines are clipped by the same 600-second overall commissioning
limit; they are not added on after the cooldown or used to extend that limit.
The 300-second deadline covers attaining fresh native readiness; the final Off
acknowledgement and post-Off meter evidence have their own bounds above, still
clipped by the overall deadline.
The ordinary 180-second telemetry freshness policy remains unchanged. During
the energized staged test, the independent 30-second reporting-gap bound is
stricter. Report timestamps must advance; repeatedly reading one cached state
or receiving a fresh Prometheus scrape cannot supply missing load evidence.

A high reading at or above 100 W, invalid, stale, restored, assumed or out-of-order
feedback, a reporting gap, or a missed stage deadline fails the attempt. The
guard immediately requests dedicated relay Off and retains a manual recovery
hold. Requested Off is not proof of a completed physical cutoff. The
heater may retain Heat across power loss: the test neither requests Heat nor
allows comfort control before relay, fresh native Off and post-Off low-load
proof are complete. It never commands shared AC output.

The bounded `commissioning` diagnostic includes `phase`, `phase_started_at`,
`session_deadline_at` and `staged_watts`, with `meter_acquire_seconds: 30`,
`meter_report_gap_seconds: 30`, `native_reconnect_seconds: 300` and
`post_off_meter_seconds: 30` for this path. `restore_window_seconds: 10` remains
the relay/native acknowledgement budget; it is not the duration of the whole
staged restoration. `maximum_seconds: 600` remains the overall authorization
bound, not a promise that pending physical cleanup has finished by then.

Repeated invocation while active, manual relay changes, caller cancellation,
unload or restart cannot silently start another attempt. Interrupted tests
require manual recovery. Ten minutes is the overall supervision bound; an
observation interruption longer than the 180-second freshness limit or a clock
reversal also ends the test without licensing an automatic restart. These bounds
do not extend explicitly approved recovery or the amp path. Never clear storage,
fabricate sensor states, raise limits or repeatedly power-cycle the heater to
obtain a pass. The staged implementation still requires supervised hardware
validation; software tests do not establish physical reconnect timing, actual
meter measurement age or failure-free recutting. An explicit
`passed` result establishes only the observed recovery attempt under those
conditions; it is not electrical/fire safety certification or proof of future
connectivity. A normal manual thermostat Off test remains a separate check and
does not establish unapproved guard-owned restoration.

## Optional household alerts

Local persistent notifications remain the default. To additionally send
emergency-latch notices through an existing HA notify group, merge this property
into the `power` object:

```json
{
  "emergency_notify_service": "notify.household_alerts"
}
```

That name is synthetic. Intentionally select the group's recipients and delivery
channels in Home Assistant, then use its actual `notify.<service_name>` action.
This is a service name, not a device entity or a recipient list. Leaving the
field absent or `null` sends no group notification. Configuring a group does not
arm shared AC fallback, send a test message or alter cutoff ownership. Verify
delivery separately before relying on it; a notification cannot confirm a
physical shutdown or replace local recovery access.

## Optional aggregate corroboration

Aggregate confirmation is disabled unless `power.aggregate_stop_confirmation`
contains explicit calibration. It uses **AC output**, never grid input, net
battery flow or a presumed heater wattage. It requires a fresh baseline before
the stop, fresh native Off after the request, and distinct output reports after
Off. Re-reading one cached timestamp does not add samples.

The example below illustrates the schema, not validated load thresholds. Measure
ordinary non-heater loads and actual report cadence before choosing values:

```json
{
  "aggregate_stop_confirmation": {
    "minimum_drop_w": 700,
    "residual_ceiling_w": 350,
    "noise_margin_w": 30,
    "settle_seconds": 30,
    "timeout_seconds": 120,
    "max_age_seconds": 45,
    "minimum_samples": 3
  }
}
```

Merge that property into the existing `power` object. The three watt values are
required; no default load drop or residual ceiling is inferred. A qualifying
drop is at least `minimum_drop_w + noise_margin_w`, residual output is at most
`residual_ceiling_w + noise_margin_w`, and the post-Off range must remain within
the noise margin. If the baseline was already low, stable low output can instead
corroborate an already-idle heater, still requiring native Off.

Defaults are two distinct reports, a 10-second settling span, a 45-second window
and a 30-second maximum report age. Choose timings for the actual cadence: three
30-second reports need more than a 45-second window, with margin for latency.
Future, stale, out-of-order or noisy reports and missing native Off leave the
result pending or unknown. Changing inference workloads or other loads can
imitate a drop, so this is **operational corroboration**, not isolated electrical
proof. Inconclusive aggregate data alone does not trigger a shared AC cut when
fresh native Off is acknowledged and no heater-only reading contradicts it.

The Heater power guard diagnostic exposes `shutdown_active`, `shutdown_stage`,
`shutdown_confirmation`, `aggregate_stop` and the shared emergency-latch state.
`state_only` and `aggregate_corroborated` describe different evidence; neither
claims that a dedicated relay physically isolated the heater.
After a supported manual recovery acknowledgement, `manual_recovery_verified`
means that acknowledgement completed durably and its native Off and low dedicated
load evidence remain valid. It is not an acknowledgement of a newly sent Off
command or proof of relay isolation. The existing latch and stable-supply wait
can still keep `blocked` and `shutdown_active` true. If that recovery evidence
expires or is contradicted, the confirmation returns to `unconfirmed`; a new
stop command uses the ordinary command-confirmation states. Restart does not
restore this volatile proof. This display does not change recovery permissions,
deadlines or equipment commands.

Once all recovery holds and active stop work have cleared, the sensor shows
`shutdown_active: false`, `shutdown_stage: idle`,
`shutdown_confirmation: inactive` and `aggregate_stop: null`. The legacy
`electrical_stop_confirmed` boolean is false in that inactive context; it is not
a report of high heater power or a failed completed test. Read `commissioning`
for the historical test result and the original meter for current watts.
Pending, failed, latched or uncertain shutdown work retains its current
diagnostics. This display distinction does not discard evidence used by the
guard, change its safety gates or extend a recovery deadline.

### Relative drop option (0.8.4 or later)

The `relative_drop_enabled` option was introduced in 0.8.4 and is not accepted by
0.8.3. Leave it absent on that older version. It defaults to `false`, preserving the absolute
low-output behavior above. Setting it to `true`
also permits a qualified relative drop even when other shared loads remain above
the absolute ceiling:

```json
{
  "aggregate_stop_confirmation": {
    "minimum_drop_w": 1000,
    "residual_ceiling_w": 160,
    "noise_margin_w": 20,
    "settle_seconds": 30,
    "timeout_seconds": 180,
    "max_age_seconds": 90,
    "minimum_samples": 3,
    "relative_drop_enabled": true
  }
}
```

This is a schema example, not validated calibration for an installation. All
three watt fields remain required. In relative mode the residual ceiling is
used only for the separate `already_low` path; the relative-drop path does not
require the final output to be below it. With these example values a qualifying
drop is at least **1,020 W**, including the noise margin. Other loads could
therefore remain at 800 W if the qualified pre-stop output was at least 1,820 W.

The relative path requires a recent stable pre-command window as well as stable
post-Off evidence. Each window needs at least `minimum_samples` distinct reports
spanning `settle_seconds`, with its power range no greater than
`noise_margin_w`. Pre-stop collection requires fresh native Heat mode with a
`heating` action, excluding restored or assumed feedback; an interruption clears
the collected window. The baseline uses the lowest qualified pre-stop reading,
not a historical maximum or a transient peak; the highest post-stop reading
must still satisfy the required drop. Reports must meet `max_age_seconds` and
the existing ordering, gap and freshness checks. The pre-stop buffer is bounded
to 128 reports; if the retained reports cannot establish the required window,
the relative path remains unknown. Relative-mode configurations reject more
than 128 required samples or a settling span longer than the maximum report
age. Relative mode also requires `minimum_samples` of at least three; the legacy
default of two remains unchanged when `relative_drop_enabled` is `false`.
Taking the baseline snapshot never delays sending Off.

A fresh native mode-Off report after the request is mandatory for both paths.
A thermostatically idle heater may have no large drop: only qualified absolute
low output can then corroborate an `already_low` result. If the baseline is
unknown or the unchanged output is above the low-output ceiling, fresh native
Off remains `state_only`; neither condition proves continued heating.
Unrelated AI, TV or other load changes can imitate or obscure a drop even when
both windows are stable. Relative corroboration is still operational evidence,
not heater-only current measurement or proof of electrical isolation.

Aggregate acquisition remains asynchronous. The example's 180-second window
does not extend the separate **five-second native-Off acknowledgement** deadline
or postpone emergency escalation when that acknowledgement is absent. Fresh
heater-only current contradicting Off remains a shutdown failure; stale,
missing or inconclusive aggregate data alone does not request a shared AC cut.
Corroboration is revoked when the required current evidence is lost. The
top-level confirmation label follows that loss instead of retaining a stale
aggregate-corroborated headline; this display correction does not clear a
physical-cut confirmation or a recovery latch.

## Latches and manual recovery

A shared AC emergency is persisted, blocks new heater starts and is not a
power-cycle loop. The guard never sends shared AC **On**, including after HA
restart or battery recovery. A returned or cancelled caller cannot hide a
still-running device service job. Delayed or unavailable feedback remains
unconfirmed, and acknowledgement is refused while relevant jobs are pending.

After resolving the cause, manually restore AC if it is Off and verify the
heater is Off.
The **Acknowledge heater power recovery** button requires fresh AC-On feedback
for a shared emergency, a fresh native heater-Off report after recovery, fresh
safe electrical readings, battery above 40%, no pending service/cleanup work,
live-command permission and successful persistence. A configured heater meter
must also report fresh low current. The button acknowledges manual, wiring and
shared-emergency recovery without energizing equipment or restoring old outlet
ownership. Ordinary cooldown and safe-load qualification still apply.
Acknowledgement can also let a deferred unload finish after actual jobs drain;
it does not permit new activation during shutdown.

Enabling live commands starts the independent protection guard even if
**Controller enabled** remains Off. Do not turn live permission on merely to
clear a warning before verifying the wiring and recovery prerequisites. Saving
that permission reloads the integration, so a fresh native Off report after the
reload is required for recovery. Thermostat Heat/idle is not mode Off.

### Restart recovery correction (0.8.5 or later)

After a restarted acknowledgement, verified manual Off supplies its own
runtime-only freshness boundary. It does not fabricate an actual Off command,
restore outlet ownership or enable comfort control. The ordinary latch still
requires 60 seconds of continuously safe load and the remaining five-minute
trip cooldown before normal demand becomes eligible. New reports must stay
valid; restarting again does not retain that manual evidence as fresh proof.

Acknowledgement rechecks evidence and pending work after its durable write.
If recovery changed, data expired or cleanup began while storage was waiting,
the guard retains inhibition in memory and storage and rejects the old
acknowledgement. No shared-AC On command is issued by this process.

### Supervised wall-relay recovery

A wall relay with a latched shutdown fault may need time for a cold-starting
thermostat and meter to report. The regular shutdown retry otherwise recuts the
relay before either startup report arrives. With the operator beside the heater
and able to cut it locally, use **Run one supervised heater recovery from
lockout**. Start with the dedicated relay locally verified Off and no running
or queued auxiliary jobs. A saved uncertain command can remain quarantined.
It must refer to the same heater and stay unchanged throughout the attempt.
Do not treat a lamp-only test as proof of heater Off.

The three-minute window starts when the guard begins arming. It includes
manual restoration, Wi-Fi startup, provider setup and acknowledgement.
The action leaves the relay Off and never requests heat. Wait for **Heater
power guard** to report `supervised_recovery.status: armed` before restoring
the relay locally. After a trusted manual Off-to-On transition, the guard
requires fresh native mode Off and fresh dedicated power below 100 W.
Press **Acknowledge heater power recovery** only at `ready` and before the
three minutes expire. The separate 60 seconds of safe readings follow
acknowledgement. Any remaining five-minute trip cooldown still applies.

High draw, active heating, contradictory relay feedback, loss of verified
evidence, or timeout keeps the latch and requests dedicated relay Off where
needed. Restart never restores the window. Software cannot guarantee the relay
cut during a power or network failure, so local supervision is required. This
path does not power-cycle a battery or use shared AC.

#### Before inviting the operator to the heater

1. Confirm Home Climate v0.9.53 or later is loaded, live commands are enabled
   and auxiliary maintenance mode is off. Confirm the correct heater, dedicated
   relay and watt meter. Resolve the original shutdown cause first.
2. Check that the guard is blocked with a shutdown fault, a manual recovery
   requirement, fresh trusted relay Off feedback and no contradictory draw.
   No reload, takeover, service, restore or compensating cut may be in progress.
   A running controller needs a healthy heartbeat. Check current and upcoming
   room demand because normal automation can resume after the safety waits.
3. Check the provider's connection and setup retry timing. If it is retrying,
   plan for a retry after Wi-Fi boot with time left for both reports and
   acknowledgement. If the next retry falls outside that interval, postpone
   arming. Start the optional [read-only trial](dyson-frame-shadow.md#observing-a-supervised-wall-relay-recovery)
   after any reload. The trial has no control authority.
4. Prepare the guard status and acknowledgement button in advance. Confirm a
   present operator and immediate local cutoff before running the action.
   Use one local toggle only after `armed`. Record the arming time.

#### What to do if recovery stalls

| Observation | Response |
| --- | --- |
| Reload waits at `device_handoff` with a pending heater | Keep the relay physically isolated. Check for actual jobs first. If only a retained command blocks the old version, plan an attended, graceful Core restart after approval. This interrupts all integrations. Verify version, controller status, retained lockout and fresh relay feedback after restart. Never edit the ownership or guard records. |
| Refusal, `preparing`, or no confirmed `armed` | Do not operate the relay. Check the reported blocker, maintenance setting, ownership, storage and relay feedback. |
| `observing` with one or both reports missing | Stay beside the heater. The guard needs both reports after the same On transition. A provider connection, MQTT event or zero reading from before startup cannot replace them. Never extend the window or toggle again. |
| `ready` | Verify safe local conditions and acknowledge once inside the original three minutes. Acknowledgement rechecks evidence and storage. Wait for `passed` before treating the manual lockout as cleared. |
| `passed` but still blocked | Check the 60 seconds of continuous safe readings and remaining trip cooldown. Verify the pending heater is reclaimed and the uncertainty cleared. Heat still requires current demand and fresh authorization. |
| Failed, expired, relay drops out, unexpected heat, or loss of supervision or telemetry | Use the local cutoff immediately if power may be present. Confirm physical isolation. Do not retry or acknowledge late reports. Capture the failure code and diagnostics before a reload. Investigate the cause before scheduling a new supervised attempt. |

The worker and watchdog defer only routine retries during verified isolation
or an eligible window. A real shutdown request still wins. A repeated On
attribute report preserves the original transition. An Off–On cycle ends the
attempt. A failed recovery cannot be acknowledged using later readings.
If Home Assistant cannot confirm the cutoff, treat the heater as powered.

For diagnosis, record `supervised_recovery.status`, `failure_code` and
`reason`, and the order of relay, native mode and watt reports. Compare
`auxiliary_observations.recent_events` with `shutdown_observations.recent_events`
in downloaded diagnostics. These histories are bounded and reset on reload.
Keep raw exports private. The [runtime tests](../tests_homeassistant/test_wall_recovery_runtime.py)
replay the interactions with synthetic devices.

### Dedicated outlet recovery

If a saved dedicated cutoff claim survives a restart while its relay is already
On, the ordinary latch cannot use that claim as proof of isolation. Waiting
alone does not resolve it. The **Acknowledge heater power recovery** button is
available whenever a dedicated relay is configured, including when its first
report arrives after startup. `retained_cut_recovery_pending: true` identifies
this specific recovery path; it does not mean the evidence is ready.

For this already-On retained claim:

1. Keep **Controller enabled** and **Allow live commands** Off. Leave the
   already-On relay as it is and verify the native heater is in mode Off.
2. Wait for trusted reports received after the integration restart/reload:
   native Off and dedicated power below 100 W (or the configured
   legacy current meter below 1 A). The acknowledgement obtains physical relay-On
   evidence from a supported source snapshot or read-only Matter attribute read. Native Off and low-load reports must also
   follow the relay's latest state change. These reports must be at most
   180 seconds old. Battery must be above 40%, and the existing electrical
   recovery requirements must pass, including AC output enabled with current
   supply corroboration. This ordinary supply check is separate from the
   stronger physical relay evidence used to release the saved cutoff claim.
3. Press **Acknowledge heater power recovery**. It requires matching saved
   heater/relay/meter bindings, stopped auxiliary work, no pending
   commands or cleanup, and working durable storage. It sends no equipment
   commands. A successful acknowledgement writes the released claim before
   relinquishing ownership in memory and survives another Preview reload.
4. Verify `switch_cut_owned: false` and `retained_cut_recovery_pending: false`.
   The ordinary latch remains until live protection verifies current native
   Off and low load and completes the safe-load interval and remaining
   cooldown. Enable live commands and comfort control only as part of a
   separately intended return to operation; saving live permission reloads
   the integration and may send a native Off command even with Controller Off.

If acknowledgement refuses evidence or storage, leave the controls Off and
resolve the reported prerequisite. Reloading alone neither releases ownership
nor carries fresh Off evidence forward. This Preview acknowledgement is only
for a matching retained dedicated claim with the relay already On; shared AC,
changed wiring and interrupted commissioning retain their existing manual
recovery requirements. It does not power-cycle the relay, repeat commissioning,
clear shared emergencies or bypass a latch. A failed storage write keeps the
running guard inhibited; changed evidence during a write restores the held
claim in storage before reporting refusal.

Dedicated-outlet restoration requires explicit `house_climate.approve_heater_restore`
approval, verified supply, a dedicated meter, stable safe load and cooldown. It
can restore only matching guard-owned power. See the [approval procedure](auxiliary-supply-policy.md#shutdown-and-explicit-recovery); shared AC is never restored.

During an approved restore, saving the restoration intent does not itself
energize the plug. The native watchdog can retain fresh physical dedicated-Off
evidence during this preparation phase without declaring the whole shutdown
transaction complete. That evidence is withdrawn before any relay-On command
is queued. Once On may execute, the active recovery owns the bounded native-Off
sequence; only routine owned heartbeat-watchdog Off requests defer without
being acknowledged. Unsafe-probe stops after On, takeover, ownership cleanup,
manual paths and pending auxiliaries are not deferred. The
watchdog still records an expired heating lease and inhibits new heating.
Controller shutdown, an expired recovery deadline/approval, lost supply,
contradictory load or uncertain cleanup do not gain this deferral. Fresh native
Off and low dedicated load after power returns remain mandatory; failure still
recuts and retains the lockout. No clock or cooldown is extended.

Stored cutoff claims are tied to heater/cutoff/meter identities. An old claim
without matching identity is quarantined for manual acknowledgement rather than
transferred to new equipment. Disabling the shared fallback in JSON does not
erase an existing emergency latch. Do not clear recovery by editing `.storage`.

These checks preserve the existing temperature and electrical limits. They are
software controls dependent on device reports and communication, not a fire
protection guarantee. Manufacturer load suitability, independent device
protection, actual isolation and recovery behavior require commissioning.

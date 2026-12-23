# Auxiliary supply, ownership and recovery

Automated auxiliary heat requires a valid battery report **above 40%**, an available AC-output On state, current aggregate-output telemetry and an available heater that acknowledges its commands. Battery reports expire after 900 seconds; output reports after 180 seconds. Invalid required evidence inhibits automated heat. Queued activation and relay restoration recheck current evidence at dispatch.

Input, circuit, phase-voltage and aggregate-output totals have **no software watt ceilings**. The previous Emporia exception is removed. Positive output corroborates supplying loads; zero before startup remains inconclusive. Manufacturer protection, temperature protection and real shutdown-failure handling remain in force.

## Supply evidence

The optional power.ac_output_switch binding identifies the AC-output state independently of permission to cut shared AC. Without it, the existing power.emergency_ac_switch is the read binding. Binding a switch does not enable emergency cutoff.

Ordinary admission accepts corroborating signals rather than requiring a separate physical AC read. A valid, available unchanged On state can remain useful while fresh battery and output reports demonstrate telemetry continuity. Home Climate does not rewrite that switch's timestamp, command it to obtain freshness, or describe this combination as a physical read. Current physical feedback, if provided, must not contradict the reported state. Diagnostics distinguish device_report, corroborating_reports, reported_off, contradictory and unverified evidence. A cache write alone cannot replace missing battery or output telemetry.

This contract does not require selecting Bluetooth versus cloud control just to use ordinary corroborating signals. It does not claim either transport guarantees current physical state. Numeric report timestamps remain HA receipt evidence unless the source exposes acquisition time.

## Heating, circulation and manual ownership

The heat pump serving the auxiliary-heated room participates normally in shared-system arbitration. The auxiliary supplements eligible demand or provides local heat while other rooms cool, subject to configured peak/off-peak rules and device timers. The automated appliance thermostat ceiling is 80°F, distinct from the room target. Native HA control selects the highest supported native step at or below that ceiling. A whole-Celsius device selects 26°C (78.8°F, shown as 79°F in HA), not 27°C (80.6°F, shown as 81°F). Heat mode can mean idle. Dedicated watts distinguish a substantial load, low-load idle and unknown evidence; aggregate battery output is not heater-only power.

Low battery inhibits the entire automated Dyson, including circulation. With adequate supply and reserve, heater-only comfort restrictions need not stop eligible fan-only circulation. During an ordinary 60-second heat recovery hold, circulation requires a previously proved native Off, fresh low dedicated load, available supply and no actual fault, cutoff ownership or uncertain work. Low-load evidence must remain current while circulating; lost evidence or supply requests a new native Off. Failed-shutdown, retained ownership and legacy cooldown obligations remain blocking. Critical low-battery notifications remain active during manual ownership.

When Home Climate has observed missing or untrusted battery telemetry, a
returning low reading does not by itself send a critical low-battery alert.
Two consecutive, distinct fresh Home Assistant battery reports at or below
40% qualify the reconnect; one fresh report above 40% resolves the episode
without a new low-battery alert. A repeated poll of the same timestamp does
not confirm it, and an intervening invalid report breaks confirmation. If
telemetry does not qualify within three minutes, Home Climate logs one
warning per unresolved episode and exposes the fault in guard diagnostics.
The telemetry fault does not create a notification. A previously confirmed low-battery alert
stays active until a fresh healthy report. A low reading without an observed
telemetry interruption still alerts immediately, even if AC turns Off.

This filter only affects notices. It does not change the 40% safety threshold,
the existing 75-second isolated SOC-dropout grace, or the shutdown and power
proof rules.

Explicit **Dyson manual takeover** transfers only the auxiliary to the user. It persists across schedules and restarts until explicitly returned; other heads and fans remain automated. During takeover Home Climate does not apply its reserve cutoff or fallback preset to deliberate manual operation. Ordinary app changes do not silently grant takeover. Outstanding jobs and genuine shutdown faults require reconciliation, and takeover never clears saved cut ownership. Return requires supported stop/readiness checks; low reserve can then keep automated heat inhibited without preventing ownership return.

## Auxiliary startup and target acknowledgement

The native adapter obtains the climate entity's native temperature unit, range, step and display precision on HA's event loop. HA converts and rounds displayed temperatures but leaves `target_temp_step` in native units; the state attributes alone therefore cannot define a converted target grid. The advertised native minimum anchors the step grid. Missing, invalid or unsupported native capability metadata inhibits the auxiliary with a local diagnostic; independent heat pumps continue under their own checks.

Startup first programs the selected target, waits for a fresh trusted report matching HA's exact rendering and the entity's unrounded native target, then sends explicit Heat. The same existing activation deadline covers both stages. Entity identity, units, range, step and precision are rechecked immediately before each queued positive command. A changed target at explicit Heat dispatch also defers activation. Capability changes during startup and failed acknowledgements retain the existing Off and actual-command cleanup requirements. No broad temperature tolerance, new watt ceiling, or relaxed shutdown acknowledgement is introduced.

Native target readback and HA report timestamps remain integration-reported evidence, not proof of physical heating or source acquisition time. Device integrations can report targets optimistically; dedicated watts remain the evidence of actual load. The whole-Celsius regression uses a synthetic real-HA climate provider reproducing the public hass-dyson v0.38.0 contract. Installed integration metadata must still be verified during supervised acceptance; this regression does not establish a particular installation's version or physical behaviour.

## Shutdown evidence

[Native auxiliary diagnostics](auxiliary-diagnostics.md) provide direct Recorder/Prometheus values for authorization, command lifetimes and accepted stop evidence without helpers.

The native Off deadline is **five seconds**. The wall-relay profile requires
both fresh Off and low dedicated watts inside that same budget. Other profiles
retain their own state-only and electrical confirmation rules. Dedicated low
load means below **100 W**, or below **1 A** for an explicitly bound current meter.

Diagnostics distinguish:

- **corroborated_off:** native Off with qualifying low dedicated load, or verified isolation without contradictory load evidence.
- **reported_off_unverified:** native Off but no qualifying electrical evidence.
- **awaiting_meter_followup** means one wall-meter reading could overlap the stop. Heat and circulation remain inhibited.
- **contradictory:** accepted dedicated-load evidence contradicts the requested stop.
- **not_observed:** the required Off evidence has not been observed.

An HA timestamp tells us when a reading arrived. Its acquisition or averaging
interval may include heating before the command. The [wall-relay follow-up
rule](heater-emergency-cutoff.md#one-wall-meter-report-near-off) covers only
that transition. A later contradiction after a confirmed stop still triggers
the cutoff immediately. Missing data remains unknown.

### Meter silence during dedicated isolation

A current physical report confirming the dedicated heater relay Off can make a
missing or expired dedicated meter report expected: the meter may lose power or
stop reporting with the relay Off. Diagnostics expose
`heater_meter_silence_expected` and `isolated_meter_silent` draw status, retaining
`heater_meter_raw_issue` for investigation. This does not synthesize zero watts
or meter-confirmed electrical stop. Cached, assumed, restored, expired or
identity-mismatched relay reports, shared AC isolation alone, and current
contradictory high load do not qualify. After relay power returns, fresh low
dedicated load and native Off are still required by the existing recovery flow.
This display change neither clears a latch nor grants restoration permission.

## Explicit recovery and migration

A reserve/supply hold with successful native Off can recover after 60 seconds of continuously safe evidence. Genuine failed shutdown requires explicit approval; its five-minute cooldown remains, as do legacy persisted cooldowns. Installation does not discard ownership, latches, pending work or recovery obligations.

- **Relay already On:** after manual heating is stopped, use **Acknowledge heater power recovery**. Matching saved wiring, fresh native Off and low dedicated load after the recovery boundary, qualified supply, no pending auxiliary work and durable storage are required. A retained already-On claim can be acknowledged in Preview. Acknowledgement sends no activation command and does not immediately clear every safe-interval/cooldown hold.
- **Guard-owned relay Off:** explicitly call house_climate.approve_heater_restore with confirm true after resolving the cause. Live permission, matching ownership, the applicable cooldown, a dedicated meter and fresh physical relay-Off evidence are required. Approval lasts 120 seconds and is not restored from storage. One bounded restoration attempt uses the existing ten-second relay-On/native-Off verification window. Failure recuts and requires renewed approval; the overall restore-attempt cap remains three.
- **Ordinary attempts exhausted:** the separate [supervised recovery action](heater-emergency-cutoff.md#supervised-recovery-after-the-ordinary-attempt-limit) can attempt one guarded restoration from verified dedicated isolation, without a manual power cycle. It requires an on-site operator and an independent local cutoff. It does not extend the ordinary recovery deadline or reset its retry counter on failure.

For supported Matter dedicated switches, recovery performs one read-only OnOff attribute request and uses the returned device value, including unchanged On or Off. It does not cycle power, re-interview the device or fabricate a HA report. Wrong identity, endpoint, disconnection or failed reads fail closed. Other relay sources require the explicit physical snapshot contract. This stronger recovery proof is distinct from ordinary AC supply corroboration.

Auxiliary recovery ownership remains independent of other comfort ownership. Other heads and fans can continue once their own barriers clear. On ordinary exit, restart or fault, configured recovery handoff applies to devices Home Climate owns; a manually owned Dyson is excluded. Genuine unresolved faults can prevent parts of the handoff and require a critical alert rather than false success. A stopped HA process cannot issue commands until service resumes.

See [release acceptance](release-baseline-acceptance.md) and the separately armed [thermal experiment series](thermal-experiment-series.md). Neither installing the integration nor reading those protocols starts an experiment.

### Parking auxiliary equipment

Add two top-level fields to the private Home Climate bindings and reload the
integration through its managed lifecycle:

```json
{
  "auxiliary_disabled": true,
  "auxiliary_identity_entity": "fan.example_heater_identity"
}
```

The example is a fragment. The identity entity must be the parked heater's own
registered fan sibling, not a room purifier or the outlet. It supplies
physical-device separation evidence when the heater's climate entity is missing;
it is never commanded. A known shared device is still rejected. No automatic
heater heat, heater fan-only, or positive relay recovery is permitted while parked.
The auxiliary power guard, including its recovery latch, is inactive while
parked. Outstanding auxiliary faults and shutdown records are kept, not
acknowledged or treated as proof of Off. They do not gate the heat pumps'
own startup, operation, or handoff checks. Home Climate does not send a
final Off, restore power, or respond to manual use of the heater. The flag
does not turn anything on or change the equipment's built-in protections.
Wait for the reload to finish: a command already dispatched before the
handoff cannot be recalled. Remove any separately installed legacy watchdog
before using the native integration.
Re-enable only when ready to complete normal auxiliary power-guard recovery.

### Optional dedicated-meter supply profile

The default remains `power.supply_profile: "bluetti_output"`. The alternate
`"shelly_meter"` profile is a private bindings setting read at configuration
load, not a service or live toggle. It requires a dedicated heater relay and
watt sensor, an explicitly enabled shared AC fallback, and no aggregate stop
policy. Keep the legacy bindings to allow rollback. The meter must measure the
heater alone over a path independent of BLUETTI; distinct entity IDs alone
cannot establish that. Selecting this profile does not unpark the heater.

In this profile, BLUETTI input and output watts are ignored. Fresh battery
percentage above 40%, available AC On, and a fresh dedicated meter report
are required. The 75-second isolated battery-dropout grace retains its other
running-heat and line-voltage conditions and uses positive dedicated heater draw
instead of BLUETTI output watts.

The guard requests native Off first, then uses the dedicated relay if needed.
A fresh, post-action dedicated reading below the existing 100 W threshold
is required for load confirmation. If the dedicated relay opens and its meter
stops reporting, fresh device-confirmed relay Off is isolation, not a 0 W
measurement. Home Assistant's cached Off and an accepted command are not
enough. A fresh post-cut report of 100 W or more contradicts isolation.
If dedicated isolation remains unverified
within the bounded stop windows, the guard tries BLUETTI AC Off once and latches
manual recovery. A reported BLUETTI Off alone never proves that the heater
stopped. If the dedicated relay loses power or communications, the cutoff remains
unverified, and the operator must check locally. A late low report confirms
low heater draw, not the state of other loads on shared AC. A restart retains
the latch and does not rely on historical cutoff proof. Shared AC is never
automatically turned back on. Verify actual reporting cadence and recovery
behavior with supervised, load-safe commissioning before live use.

### Wall-fed dedicated relay profile

For a wall-fed, dedicated heater relay, Home Climate continues to own the
thermostat and sends normal Heat and Off commands. Replace the private
`power` block with this profile; keep the existing top-level `heater`
binding. Do not install a second automation that writes heater modes.

```json
{
  "heater_switch": "switch.example_dedicated_heater_relay",
  "heater_power": "sensor.example_dedicated_heater_watts"
}
```

Bind one switch and one power sensor for the heater path. They may belong to
different devices and integrations; neither brand nor protocol is specified.
An existing explicit `"supply_profile": "wall_relay"` remains valid.
Source-confirmed relay feedback, when available, can prove physical isolation;
it is not required to configure or command the switch. The profile
does not accept a battery sensor or shared AC bindings and never dispatches
a shared cutoff. Any external battery reserve rule is outside this profile.

The ordinary stop path sends thermostat Off first. A missing fresh native
Off acknowledgement or missing/contradictory dedicated low-load evidence
within the existing five-second stop window requests the dedicated relay Off. The same
path handles watchdog stops. Only fresh physical relay-Off proof without
contradictory dedicated load confirms isolation; a silent meter does not
become a fabricated 0 W reading. If isolation cannot be confirmed, the
guard keeps the fault latched and asks for local verification.

Relay restoration is manual in this profile. With auxiliary work stopped
and the cause resolved, recovery accepts a fresh observed manual relay Off
→ On transition or a fresh source-confirmed On reading. A reconnect or
initial publication of On is not a transition from Off. Both paths require a fresh native
thermostat Off report and fresh low dedicated watts after restoration. The acknowledgement sends no On command. A legacy saved
cutoff or wiring mismatch is not erased on installation; this same evidence
is required to acknowledge it after an intentional wiring change.

Before cutover, verify the relay and meter identify the actual dedicated
heater path. Verify a normal Off acknowledgement and a bounded failed-Off
cutoff in a supervised non-heating test; then verify the normal controller
state and independent heat-pump operation. No live migration is performed by
selecting this example in documentation.

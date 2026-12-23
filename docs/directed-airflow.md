# Demand-directed airflow

The house policy uses supported named sweeps for each explicitly bound purifier.
Room-facing aim is separate from the fan's `forward`/`reverse` outlet setting.
This feature provides comfort airflow and conditional transfer assistance. It
does not claim that fan-only circulation cools a room, satisfy temperature demand,
or remove heat-pump calls. No occupancy or instantaneous motor-bearing sensor is
inferred.

Each profile describes a supported sweep and its evidence status. Treat aim and calibration values as installation-specific: measure them at the bound device, retain provisional status where evidence is incomplete, and do not infer a transfer route from a local circulation sweep. An outlet direction or a nominal 180° inversion does not prove the physical sweep. The built-in policy exposes its known profiles in Configure; inspect and independently verify those before enabling directional operation. The controller does not issue reverse commands.

## Selection and speed

During comfort periods the existing room temperature and target can guide aim
even inside the HVAC deadband: a deviation over 0.5°F starts a comfort preference,
with 0.25°F retention. Cool comfort alone can aim at the purifier minimum without
an operating head or useful temperature gradient. Heating aim requires useful
source warmth or compatible selected shared-head output. Limits-only periods
use their existing active boundary demand and inward stop target; ordinary
nominal-target deviation does not invent comfort demand.

A compatible selected shared-head call or useful ambient gradient can retain the
existing configured boost. Ambient transfer uses a 0.75°F start / 0.25°F retention
gradient. Source/HVAC guards, stale-probe guards, and protection limits still
apply. These are reasons to try airflow, not measurements of its thermal benefit.
Room measurements still govern HVAC independently.

A cooling transfer cannot aim air from a warmer room into a cooler room,
even during a compatible shared-head call. Among eligible cooling routes,
an active cooling call takes precedence over comfort-only aim.

If multiple destinations are still plausible, retain a still-valid selected profile;
otherwise stay at the purifier minimum. Direction changes require 120 seconds
of continuous candidate eligibility and 300 seconds since the last selected
direction. Invalid or opposing intents lose their boost immediately, including
during dwell. Fast maintenance may reduce a cached speed but cannot increase it
or start a different route before the next comfort decision.

With no supported direction demand, leave the physical angle unchanged at the
purifier minimum. Restart likewise retains the device's existing angle until a
new supported intent is selected. This baseline is **not thermally neutral**.
The existing terminal fallback speed and mandatory Off cleanup remain in force.

## Native dispatch and reported evidence

Direction-dependent operation requires the native Home Climate adapter and an
explicitly registered, independent `hass_dyson` purifier fan. Both outlet modes
require speed and oscillation capability, the atomic
`hass_dyson.set_oscillation_angles` service, and fresh angle/oscillation feedback.
A `switchable` outlet requires direction capability, `fan.set_direction`, and a real
Forward acknowledgement. A `calibrated_fixed` exception is allowed only for an explicitly accepted local sweep. It does not require or
send an outlet-direction command, and a synthetic `direction: forward` attribute
is never treated as physical evidence. Missing direction capability alone never
enables this exception. Heater aliases and duplicate physical bindings are rejected.

The executor reduces to the supported purifier minimum. For a switchable outlet
it requests Forward and waits for a newer matching outlet report. Both modes
then send one atomic lower/upper pair and wait for a newer matching settings
report. With a zero minimum, the
reduction is Off; acknowledgement may occur while Off only if the device actually
reports the required settings. Subsequent boost explicitly powers on the fan.
An integration that does not report those settings while Off safely withholds
the boost; select a positive purifier minimum if powered acknowledgement is needed.

The angle service sets custom oscillation **and enables oscillation**, despite
its preservation docstring. The switchable adapter requires final Forward;
both modes require
`oscillating=true` and the product-state-backed `oscillation_enabled=true`.
Matching stored bounds, service acceptance, restored/assumed state, or an older
report alone cannot complete the handshake. HA settings feedback cannot prove
physical motor arrival, obstruction-free movement, or actual room airflow.

The final device-targeted service remains attributed to the configured fan for
ownership, heater-alias checks, live/shadow permission, stop/reload generation,
repair epochs, dispatch deadlines and actual in-flight lifetime. Before dispatch,
the adapter resolves its current registered identity and recomputes current room
need/source compatibility. It also rechecks the original and current speed
entitlement before boost. A late profile completion cannot issue its old boost.
Direction and speed have separate pending queues. Capability failures retain
ordinary purification where allowed, expose a reason, and use per-device retry
backoff capped at five minutes. No raw device service bypass is provided.

`Controller status` includes `fan_airflow`: selected destination/profile,
reason, provisional status and known route limitation; requested angles/outlet,
requested and effective speed; reported settings; pending/error state; and last
verified settings command. The flags explicitly distinguish settings evidence
from physical bearing and thermal benefit.
For a fixed outlet, diagnostics explicitly mark direction telemetry inapplicable
and distinguish accepted physical calibration from runtime settings feedback.

The adapter contract was inspected against
[hass-dyson services at 0.38.0](https://github.com/cmgrayb/hass-dyson/blob/da351525e1650a40abd25bd9cc3d857fb5abdd7c/custom_components/hass_dyson/services.py#L151-L162),
[the atomic angle implementation](https://github.com/cmgrayb/hass-dyson/blob/da351525e1650a40abd25bd9cc3d857fb5abdd7c/custom_components/hass_dyson/device.py#L3484-L3539),
and [its fan feedback attributes](https://github.com/cmgrayb/hass-dyson/blob/da351525e1650a40abd25bd9cc3d857fb5abdd7c/custom_components/hass_dyson/fan.py#L683-L740).
Integer endpoint validation supports compatible device feedback even when an integration's UI uses coarser increments.

## Configuration and migration

Room [speed overrides](configuration.md#room-speed-overrides) replace the
purifier's ordinary baseline and automatic speed request while retaining these
profile-selection, dwell, identity and acknowledgement rules. A positive
override is independent purification, so it remains available without a useful
thermal route; aim changes are staged at that overridden baseline. Zero holds
Off without new aim commands. Clearing the override restores the original
minimum and direction-dependent boosts.

The built-in policy migrates supported fixed transfer rules to named profiles. Purifier minimums, configured boosts, unrelated fan rules, auxiliary policy, HVAC policy, and protection settings are preserved.
No new physical IDs are inferred and no private bindings need to be published.

Generic schema-v2 users opt in per fan with `strategy: "directed"` and an
`airflow` object containing named `profiles`. Each profile specifies `source`,
`destination`, `purpose` (`transfer` or same-room `circulation`), `lower_angle`,
`upper_angle`, and `calibration` (`verified` or explicitly accepted
`provisional`). Switchable Forward/On sweeps are the default. A fixed outlet
requires explicit `outlet: "calibrated_fixed"`, a unique per-device
`calibration_key`, and verified same-room circulation profiles with
`direction: null`; provisional or transfer profiles cannot use that exception.
Optional
`minimum_dwell_seconds` and `confirmation_seconds` default to 300 and 120.
Existing generic and legacy fan configurations keep their old rules unless
explicitly migrated. The CLI/add-on backend lacks the native guarded adapter:
directed configurations there retain minimum purification and report an
actionable unsupported-capability issue, with no direction-dependent boost.

At native setup, an explicitly declared fixed calibration is pinned once to the
bound purifier's physical registry identity in private HA storage. The durable
pin must be saved before directional control is permitted, survives reloads,
and is never overwritten when a device is replaced. A changed identity,
unexpected outlet capability, corrupt/unwritable storage, or absent commissioning
withholds directional control and leaves ordinary purification available.
An independent durable commissioning ledger is saved before the pin; losing
either record cannot silently recommission an existing key.
The built-in policy exposes its fixed-outlet declaration; generic users must supply their own verified declaration. Private physical identifiers
are not included in examples or airflow diagnostics. Preserve both HA calibration
records when restoring an installation. Losing both records is indistinguishable
from first commissioning even if other HA data remains, and discards these
identity protections; deleting them is not a repair. A crash or failed pin save
after the ledger save likewise requires restoring consistent records before
directional control can resume.
After a replacement or physical recalibration, explicitly verify the sweep and
choose a new calibration key. For the built-in policy, edit the known fixed-outlet profile in `airflow_profiles` and assign a new unique key. Changing the key is
a commissioning declaration, not an automatic recovery action.

After later physical calibration, adjust only known profile endpoints/status
through Configure → purifier settings. This is a synthetic schema example, not a recommended or measured sweep:

```json
{
  "minimum_percentage": 20,
  "living_percentage": 100,
  "airflow_profiles": {
    "office": {
      "toward_office": {
        "lower_angle": 90,
        "upper_angle": 160,
        "calibration": "provisional"
      }
    }
  }
}
```

Change `calibration` to `verified` only after checking physical aim. Unspecified
known endpoints retain their accepted defaults. This editor cannot fabricate an additional transfer route or change device wiring.

## Later rollout

Installing a release does not authorize equipment experiments. First inspect the shadow plan
and profile metadata, confirm each bound fan's independent registry identity,
then supervise minimum-speed sweep acknowledgement (and switchable-outlet feedback) before allowing a
direction-dependent boost. Check each sweep physically, especially provisional sectors, and recheck a device after moving its base.
Keep HVAC demand visible during comfort airflow, and use ordinary room outcomes
to assess benefit rather than treating an acknowledged angle as proof of cooling.

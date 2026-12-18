# Passive Dyson frame observer

Home Climate can listen to the existing local MQTT session using
[`add_message_callback`](https://github.com/cmgrayb/hass-dyson/blob/8b243a9a5ac1742e3221a7ed5601d14f238b161f/custom_components/hass_dyson/device.py#L1921-L1933).
The observer opens no connection, changes no subscription and sends no request.
The [30-second heartbeat](https://github.com/cmgrayb/hass-dyson/blob/8b243a9a5ac1742e3221a7ed5601d14f238b161f/custom_components/hass_dyson/device.py#L1425-L1445)
uses the provider's existing client. With [`local_only`](https://github.com/cmgrayb/hass-dyson/blob/8b243a9a5ac1742e3221a7ed5601d14f238b161f/custom_components/hass_dyson/device.py#L653-L657)
the device connection goes directly to the heater over the LAN.

## Run a temporary trial

Starting in Home Climate 0.9.52, an administrator can run a read-only trial
using `hass_dyson` 0.40.1, a local-only 527K HP2 De-NOx and a dedicated
heater watt sensor. The trial uses the existing house bindings. Installation
leaves it off. The controller retains its own live settings and remains the
sole command owner.

In **Developer Tools → Actions**, select **Home Climate → Observe Dyson heater
in shadow mode** and run **Start** directly as an administrator. You can
also use YAML.

```yaml
action: house_climate.dyson_shadow_trial
data:
  operation: start
```

Use `operation: status` to inspect the trial and `operation: stop` to detach
and discard the capture. Starting an active trial keeps the original
deadline. The 24 hours include time spent waiting for power or a connection.
Reloading either entry, restarting Home Assistant or replacing a binding ends
the trial. A normal connection retry on the same entry can continue it.
The trial keeps no settings or samples on disk.

### Read the response

- `waiting_for_provider` means the trial is active but the heater's entry
  has not loaded. This is expected during a power cutoff. The trial waits for
  Home Assistant's own setup retries without requesting a reconnect.
- `listening` means the callback is registered. Check `latest` for fresh
  evidence. A missing report or unavailable watt reading remains unknown.
- `last_provider_setup_attempt_at` shows the last attempt observed during the
  trial. `last_startup` measures the first low watt report, provider load,
  local callback, HA mode/action Off and any subsequent relay Off from an
  observed relay Off-to-On transition. These are diagnostic receipt times.
  A field stays absent if no qualifying event was observed.
- `recent` retains up to 12 sanitized snapshots in memory. `updates` counts
  coalesced wakeups, including disconnects. It cannot measure packet count.
  The trial uses 35 seconds as a diagnostic freshness limit, independent of
  all guard deadlines.
- `guard_latched`, `guard_blocked`, `power_cut_confirmed`,
  `manual_recovery_required` and `supervised_recovery` mirror the controller's
  published status. Use **Heater power guard** for the recovery decision.

### Observing a supervised wall-relay recovery

Start the trial while the heater remains isolated. Verify `active: true`
and check that the latch and relay status are unchanged. Starting the trial
does not authorize a restoration. Keep the relay off if the cause of the
shutdown is unresolved or the operator cannot supervise the entire procedure.

Use the [existing recovery procedure](heater-emergency-cutoff.md#supervised-wall-relay-recovery)
only during a separately authorized, locally attended session. The clocks
are independent.

| Interval | Starts | What must happen |
| --- | --- | --- |
| 3-minute supervised window | When the guard begins arming | Wait for `armed` before local restoration. The guard needs a trusted relay transition, a fresh heater Off report in HA and fresh dedicated watts below 100 W after the transition. Acknowledge only at `ready`, before the window closes. |
| 60 seconds of safe evidence | After verified acknowledgement, once safety conditions hold | Keep the heater Off and readings valid. The manual lockout can clear while the ordinary latch remains set. Any remaining five-minute trip cooldown still applies. |
| 24-hour observation | Trial Start | Collect feedback only. Neither the observation period nor an MQTT event changes the other clocks. |

The three minutes include device boot, Wi-Fi, provider setup and operator
response. This guard deadline applies even when the trial is off. A relay
transition or a new report cannot restart the clock.
Home Assistant setup retries can be many minutes apart. If a timely reconnect
is unlikely, leave the heater isolated. A timeout can trigger a dedicated
cutoff even at low watts. Do not repeatedly cycle the relay or bypass a
lockout. Once the guard releases the ordinary latch, existing live room demand
can again request heat. The trial itself never requests heat.

## What the callback can tell us

[DysonShadow](../custom_components/house_climate/dyson_shadow.py) provides the
reader. The [trial](../custom_components/house_climate/dyson_trial.py) owns the
deadline, lifecycle listeners and one asynchronous consumer.

In a harness, construct `DysonShadow(hass, entry, power_bindings, max_age=35, enabled=True)`
once on the HA loop after the provider has loaded. The age in seconds is a
diagnostic choice for the fixture. The observer checks the registered climate
entity, provider identity, model, local-only configuration and distinct dedicated
power sensor. Unloading either entry closes the reader. A changed binding retires
the observer and requires a new instance.

Use `await observer.next_snapshot(timeout=5)` on the HA loop to wait for an
update or disconnect. A burst wakes one consumer with the latest observation.
Timeout and cancellation propagate. Unload wakes the waiter with `None`.
The synchronous `snapshot()` reads available evidence immediately. An event
wakes the observer even when it carries no qualifying native frame.

- **Stock provider.** The callback sees parsed topic and data. It can show the
  latest `STATE-CHANGE` or `CURRENT-STATE` in `snapshot().unverified_event`.
  Only the three whitelisted power and heat values survive. Partial changes
  remain partial. The [full-state handler](https://github.com/cmgrayb/hass-dyson/blob/8b243a9a5ac1742e3221a7ed5601d14f238b161f/custom_components/hass_dyson/device.py#L1788-L1821)
  and [outer dispatcher](https://github.com/cmgrayb/hass-dyson/blob/8b243a9a5ac1742e3221a7ed5601d14f238b161f/custom_components/hass_dyson/device.py#L1731-L1732)
  both notify listeners. Two deliveries can describe one packet. Neither
  delivery carries retain, duplicate or client generation metadata. Native
  evidence remains absent even when HA and the callback agree.
- **Proposed provider hook.** The [offline patch](provider/hass-dyson-0.40.1.patch)
  adds an optional one-slot reader at the
  [Paho receive boundary](https://github.com/cmgrayb/hass-dyson/blob/8b243a9a5ac1742e3221a7ed5601d14f238b161f/custom_components/hass_dyson/device.py#L1623-L1658).
  It timestamps a packet before waiting for the callback lock and only accepts
  the current local TCP client, exact status topic, explicit false retain and
  duplicate flags and complete full-state fields. Reconnects rotate generation
  even with the same client. Reads during a busy callback return no sample.
  The HA loop pulls the latest immutable projection. Intervening reports can
  be overwritten, so this reader cannot establish delivery counts or latency
  distributions. The patch stays outside the integration ZIP.

Neither source writes logs, raw payloads, identifiers or topics to storage.
Leave provider debug logging disabled during any future capture.

## Offline comparison

The synthetic fixtures use the provider's mode and action conventions.

| Fan power | Heat mode | Heat status | HA mode | HA action |
| --- | --- | --- | --- | --- |
| OFF | OFF | OFF | off | off |
| ON | OFF | OFF | fan_only | fan |
| ON | HEAT | OFF | heat | idle |
| ON | HEAT | HEAT | heat | heating |

Other combinations remain unknown. A repeated valid full report can advance
receipt time. Reading a cached sample preserves its age. Compare climate mode
and action together. The dedicated load comparison uses the guard's 100 W
threshold for heating. Low watts alone cannot distinguish idle heat, fan or Off.

For replay, pass the actual dispatch time to `snapshot(dispatched_at=...)`.
Frame, HA and meter timestamps are classified separately against the guard's
five-second window. Only a report strictly after dispatch can fall in that
window. Value agreement can coexist with a timing mismatch. The fixture
demonstrates fresh HA Off and low watts while the native report is still missing.
A heartbeat reply may describe an earlier state even if it arrives in time.
The observer returns no command outcome and must never serve as a verified
reader for `request_off`.

## Guard replay

The [six-case replay](../tests_homeassistant/test_dyson_shadow.py) runs
`HeaterPowerGuard._off_ack` with a synthetic dedicated meter and mocked HA
service. The guard matches v0.9.49. Each scenario has exactly one Off service
call from that guard. The observer never calls a service.

| Synthetic reports | Guard accepts Off | Shadow observation |
| --- | --- | --- |
| Off, low watts, full report at +1 s | Yes | Mode, action and load agree |
| Off and low watts, no full report | Yes | Native evidence missing |
| No reports | No | Timeout |
| All three reports arrive at +6 s | No | Late frame, guard result unchanged |
| Full Off and HA Off with 1200 W | No | Load contradicts Off |
| Observer unload during the attempt | Yes, given fresh HA Off and low watts | Reader detached |

The missing-frame case exposes a difference in evidence requirements. A
migration requiring correlated native proof could trigger a cutoff when the
current guard accepts Off. No cutover is proposed. The replay exercises the
acknowledgement decision only. Existing guard tests cover relay escalation and
manual recovery.

## Reproduce without hardware

Run the [native tests](../tests_homeassistant/test_dyson_shadow.py) in the
[HA test environment](../CONTRIBUTING.md). To exercise the proposed provider
change, use a disposable source directory containing only `device.py`,
`device_utils.py` and `const.py` under `custom_components/hass_dyson/` from
[8b243a9](https://github.com/cmgrayb/hass-dyson/tree/8b243a9a5ac1742e3221a7ed5601d14f238b161f/custom_components/hass_dyson)
([MIT license](provider/LICENSE.hass-dyson)). Set PROVIDER to that directory.
The test uses Paho 2.1.0 with synthetic packets and a mock network client.

```sh
python -m unittest tests_homeassistant.test_dyson_shadow -v
python -m pip install paho-mqtt==2.1.0
python -c 'from pathlib import Path; import sys; p = Path(sys.argv[1]); p.write_text(p.read_text())' "$PROVIDER/custom_components/hass_dyson/device.py"
git -C "$PROVIDER" apply "$PWD/docs/provider/hass-dyson-0.40.1.patch"
PYTHONPATH="$PROVIDER" python docs/provider/check_heater_frames.py -v
```

## Remaining evidence

A separately authorized powered session is needed to
compare attributable sanitized 527K reports, HA and independent watts in all
four modes and across reconnect. Verify command correlation, delayed replies,
the journal failure path and guard parity before reviewing any handoff. The
existing controller remains the sole command owner.

## Upstream release checks

[Dyson provider compatibility](../.github/workflows/dyson-provider.yml)
checks the reviewed version on pull requests that touch the observer or its
test harness. Once merged into the default branch it also reads upstream
release metadata daily at 10:23 UTC. It starts the container tests for each
previously unseen stable version newer than the reviewed baseline. Drafts,
prereleases and already tracked versions do not start scheduled tests.

The workflow verifies the tag's commit and integration manifest. It extracts
only the three provider modules and manifest into a temporary directory.
It runs the stock callback test before applying the proposed patch and
repeating the test with the frame checks. The provider runs as an unprivileged
user with no network or GitHub credentials. A failed stock test indicates a
possible callback or dependency change. A failed patch application requires
reviewing the receive boundary against the upstream diff.

A separate scheduled job opens one review issue per version on success or
failure, linking the comparison and run. It uses a marker in the issue body
to recognize previous checks, including closed issues. Keep that first line
when editing the issue. Manual and pull request runs never open issues.

To retry a release or check a published beta, choose **Actions → Dyson provider
compatibility → Run workflow** and enter the exact upstream tag. Leave the tag
blank to check the reviewed baseline. Review any changes to the provider and
tests before updating the tag and SHA in [the release selector](../scripts/dyson_releases.cjs).
A passing run does not update the installed provider, enable the observer or
change equipment control.

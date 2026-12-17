# Device I/O prototype: auxiliary shutdown

These interfaces are not wired into the live coordinator. They do not change
the existing guard, lockout, relay ownership, or recovery conditions.

- `ReadableDevice.observe` preserves observation age and provenance. Watts,
  switch feedback and climate mode use distinct value validation. A numeric
  zero is legitimate only as a valid, fresh report. Cached readings may be
  retained for display; they are not control proof.
- `ClimateDevice` and `CutoffSwitch` expose `request_off` only. The Home Assistant
  service receipt means only that Home Assistant completed the call. To
  confirm Off, the caller supplies independent device feedback observed after
  the command starts; an optimistic or cached entity state cannot confirm it.
- An unavailable service can be classified before entry. Once a dispatch may
  have reached the transport, expiry or error remains `SENT_UNCONFIRMED`.
  Cancellation by the caller propagates and is not a no-send receipt. Off
  operations are serialized per adapter instance; only fresh native evidence
  of a non-Off state can trigger an additional bounded Off attempt.
- The coordinator will own inter-device policy: which failure triggers cutoff,
  whether power evidence satisfies a guard, and whether recovery may proceed.
  No On or rearm action is provided by this prototype. A meter report is
  labelled as an entity report, not native device confirmation.
- The Matter adapter uses a physical attribute read, including an unchanged
  result. An auxiliary heater needs its own verified feedback adapter before
  production migration; a Home Assistant climate state alone is not enough.
  Neither the wattmeter nor the switch inherits BLE-specific freshness logic.

## Next steps and release gates

1. **Offline Dyson evidence.** The [upstream HA climate entity](https://github.com/libdyson-wg/ha-dyson/blob/41c33383fa0dde1a9b80929ddb7ef96b5ad76474/custom_components/dyson_local/climate.py#L51-L77)
   projects fan power, heat mode and active heat separately. The
   [pinned library](https://pypi.org/project/libdyson-neon/1.6.0/) derives them
   from `fpwr`, `hmod` and `hsta`. Its state callbacks also run on connect
   and disconnect and do not expose the original MQTT frame. Do not treat that
   callback or a refreshed HA timestamp as fresh native proof.
   The isolated decoder requires a complete non-retained, non-duplicate
   `CURRENT-STATE` frame on the bound device topic, timestamped on receipt.
   It requires explicit all-Off fields for Off and treats heat-enabled idle as
   Heat. Unknown combinations remain unverified pending model-specific capture.
2. **Read-only transport and shadow comparison.** The target 527K uses
   `hass_dyson` 0.40.1. The [local observer](dyson-frame-shadow.md) separates
   unverified callback events from qualified full reports. Its synthetic
   comparisons cover mode, action, timing and independent watts. Attributable
   device evidence and command correlation remain open.
3. **Journal before control migration.** Persist one action row and one
   response row per attempt, correlated by action/attempt ID; append late
   confirmations. Audit I/O cannot delay emergency Off. Track an explicit
   journal gap at storage cap or failure, and keep verbose interface logs opt-in.
4. **Move only the auxiliary Off coordinator path first.** Compare timeout,
   missing native proof, reload, late ack and meter contradiction against the
   v0.9.49 guard in tests. Keep exactly one command owner; no dual writers,
   no automatic On/rearm, no changes to switch and power bindings. Review a
   supervised pilot separately after these gates pass. Generalize the sensor
   adapters and migrate comfort policy later; the rules engine will not own
   electrical cutoffs or lockout recovery.

## Offline Off journal

Pass a single [ActionJournal](../custom_components/house_climate/controller/action_journal.py)
to the prototype's async `request_off` calls. Create it before dispatch and call
`await journal.aclose(timeout=2)` during teardown. No live runtime creates one.

- A request that reaches an attempt returns an `action_id`. Its one-based
  `attempt_id` identifies the retry within that action. Each attempt queues
  an `off` row before entering transport and a separate `response` with its
  own outcome and issue codes. The action row records intent. A crash can
  leave it without a response. An expired lock waiter has no attempt.
- If a retry is rejected after an uncertain attempt, its row records
  `REJECTED`. The overall result remains `SENT_UNCONFIRMED`. Cancellation
  propagates to the caller and leaves an in-flight attempt unconfirmed.
- Only a caller with independent command correlation can submit a device Off
  observation via `late_ack(action_id, attempt_id, proof)`. The writer checks
  for the original attempt and a preceding unconfirmed response. It appends
  a third row, preserving the timeout. No shadow event calls this method.
- A dedicated thread owns SQLite. The default queue holds 256 records and the
  database stops at 100,000 rows. No automatic deletion or rotation occurs.
  `diagnostics` exposes a sticky gap flag and dropped counts by reason for the
  writer's lifetime. Check those counters and the drain result before using the
  history. A failed drain can leave writes pending. Queued records and gap
  counters can be lost on process exit.
- Rows store UTC timestamps, generated IDs, device class, outcome and issue
  codes. Optional `debug=True` also saves the last validated mode or switch
  value per attempt. Keep it off outside targeted tests.

The [journal tests](../tests/test_action_journal.py) stall the writer, fill the
queue, exhaust the row budget, fail database open, and replay a late reply after
restart. A blocked journal never participates in the Off deadline.

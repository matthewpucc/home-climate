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
2. **Read-only transport and shadow comparison.** Verify the installed
   Dyson model and integration version and obtain a frame-bound hook in the
   existing authenticated session, without adding another device connection.
   Clear observations on disconnect, rebinding and reload. Compare native Off,
   heat-enabled idle, fan-only, timeout, and reconnect against the HA entity
   and dedicated watt meter. Log differences; no commands from the shadow path.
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

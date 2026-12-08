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

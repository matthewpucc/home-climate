# Passive Dyson frame observer

This is a shadow-only design, not a change to command dispatch, recovery or live ownership.

## Target and transport

The verified provider is [cmgrayb/hass-dyson v0.40.1](https://github.com/cmgrayb/hass-dyson/tree/v0.40.1), with a 527K heat-capable HP2 De-NOx. It is not the dyson_local/libdyson-neon callback API. The provider already [requests full state roughly every 30 seconds](https://github.com/cmgrayb/hass-dyson/blob/8b243a9a5ac1742e3221a7ed5601d14f238b161f/custom_components/hass_dyson/device.py#L1425-L1445) while connected. The tap sends no additional requests and opens no second MQTT connection.

Use a provider-owned observer at the [Paho receive boundary](https://github.com/cmgrayb/hass-dyson/blob/8b243a9a5ac1742e3221a7ed5601d14f238b161f/custom_components/hass_dyson/device.py#L1623-L1658), not a foreign monkeypatch. The existing topic/data callback drops retain and duplicate flags. Debug output and merged HA state cannot replace frame metadata.

1. Under the current-client boundary, verify the exact bound device topic. Capture receipt time, client generation, retain/duplicate flags, and only the protocol message type and candidate power/heat fields. Hand off to the HA loop without blocking dispatch; isolate observer errors.
2. Invalidate on disconnect, reconnect, local/cloud route change, device rebinding and unload. Discard queued old-generation frames. Missing metadata is unknown. Confirm each route separately. Do not persist topics, identifiers, credentials or raw frames.
3. With a startup-only setting defaulting to off, compare native observations with HA climate state and separate watts. Track freshness and disagreement, report through bounded diagnostics, and never emit commands or write guard state. Repeated full frames may refresh observation age without changing the value.

## Acceptance

Collect attributable sanitized HP2 fixtures in an already-authorized powered session: standby, heat-enabled idle, actual heating, fan-only, and reconnect. Verify wrong topics, old sessions, missing fields, retained/duplicate frames and unrelated events cannot qualify. A newly received heartbeat reply can still represent an earlier state; receipt after dispatch alone does not prove acknowledgement, and a 30-second heartbeat cannot be assumed to meet an Off deadline. Prove correlation and guard/meter parity separately before any Off-only pilot. Shadow output never authorizes heat or clears the guard.

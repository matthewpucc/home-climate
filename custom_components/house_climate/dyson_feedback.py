"""Offline decoder for a bound Dyson heat-capable device's full native report.

Transport ownership and device identity verification belong to the caller.
This module does not connect, subscribe, request state, or dispatch equipment.
"""
from collections.abc import Mapping
from datetime import datetime

from .controller.device_io import Observation, Source


def decode_heater_report(
    payload: Mapping, *, topic: str, bound_status_topic: str,
    received_at: datetime, retained: bool, duplicate: bool,
) -> Observation[str] | None:
    """Project an unretained full report into conservative climate evidence.

    The receive time comes from the authenticated device connection, not the
    device wall clock or the time a cached observation is read by HA.
    """
    if (not bound_status_topic or topic != bound_status_topic
            or retained is not False or duplicate is not False
            or not isinstance(received_at, datetime) or received_at.utcoffset() is None
            or not isinstance(payload, Mapping) or payload.get("msg") != "CURRENT-STATE"):
        return None
    state = payload.get("product-state")
    if not isinstance(state, Mapping):
        return None
    fan_power, heat_mode, heat_action = (state.get(key) for key in ("fpwr", "hmod", "hsta"))
    if (fan_power not in ("ON", "OFF") or heat_mode not in ("HEAT", "OFF")
            or heat_action not in ("HEAT", "OFF")):
        return None
    if fan_power == "OFF":
        if heat_mode != "OFF" or heat_action != "OFF":
            return None
        mode = "off"
    elif heat_mode == "HEAT":
        mode = "heat"  # Idle-but-enabled is not Off.
    elif heat_action == "OFF":
        mode = "cool"  # Fan-only operation still has power on.
    else:
        return None
    return Observation(mode, received_at, Source.DEVICE)

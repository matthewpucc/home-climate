"""Offline decoder for a bound Dyson heat-capable device's full native report.

Transport ownership and device identity verification belong to the caller.
This module does not connect, subscribe, request state, or dispatch equipment.
"""
from collections.abc import Mapping
from datetime import datetime

from .device_io import Observation, Source


def heater_state(fan_power: str, heat_mode: str, heat_action: str) -> tuple[str, str] | None:
    """Return the hass_dyson mode and action for an explicit, consistent triple."""
    if fan_power == "OFF" and heat_mode == heat_action == "OFF":
        return "off", "off"
    if fan_power == "ON":
        if heat_mode == heat_action == "OFF":
            return "fan_only", "fan"
        if heat_mode == "HEAT" and heat_action in ("HEAT", "OFF"):
            return "heat", "heating" if heat_action == "HEAT" else "idle"
    return None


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
    decoded = heater_state(state.get("fpwr"), state.get("hmod"), state.get("hsta"))
    if decoded is None:
        return None
    # Preserve the original offline decoder's fan mode for existing callers.
    mode = "cool" if decoded[0] == "fan_only" else decoded[0]
    return Observation(mode, received_at, Source.DEVICE)

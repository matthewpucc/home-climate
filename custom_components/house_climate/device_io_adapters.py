"""Home Assistant adapter factories. The live coordinator does not use these yet."""
from datetime import datetime
import re

from .controller.device_io import (
    ClimateDevice, CutoffSwitch, Observation, PowerMeter, Source, Submission, utcnow,
)
from .device_feedback import async_read_matter_switch


def _require_domain(entity_id, domain):
    if not isinstance(entity_id, str) or not re.fullmatch(domain + r"\.[a-z0-9_]+", entity_id):
        raise ValueError(f"Expected a bound {domain} entity")


def _off_service(hass, entity_id, domain, service, **arguments):
    async def submit():
        if not hass.services.has_service(domain, service):
            return Submission.NOT_DISPATCHED
        # A failed/raising service call remains possibly dispatched. Only an
        # absent service before entry is classified as definitively not sent.
        await hass.services.async_call(domain, service, {"entity_id": entity_id, **arguments},
                                       blocking=True)
        return Submission.ACCEPTED
    return submit


def climate_device(hass, entity_id, *, verified_reader, max_age, retry_interval=0.25,
                   now=utcnow):
    """No fallback to HA climate state, which can echo the requested mode."""
    _require_domain(entity_id, "climate")
    return ClimateDevice(
        verified_reader, _off_service(hass, entity_id, "climate", "set_hvac_mode", hvac_mode="off"),
        max_age=max_age, retry_interval=retry_interval, now=now,
    )


def cutoff_switch(hass, entity_id, *, max_age, verified_reader=None, retry_interval=0.25,
                  now=utcnow):
    """Only the built-in Matter path defaults to a native read, never cache."""
    _require_domain(entity_id, "switch")

    async def read_matter():
        value = await async_read_matter_switch(hass, entity_id)
        return None if value is None else Observation(value, now(), Source.DEVICE)

    return CutoffSwitch(
        read_matter if verified_reader is None else verified_reader,
        _off_service(hass, entity_id, "switch", "turn_off"),
        max_age=max_age, retry_interval=retry_interval, now=now,
    )


def power_observation(state):
    """Convert a single HA meter state without changing its provenance."""
    if state is None or state.state in ("unavailable", "unknown"):
        return None
    reported = getattr(state, "last_reported", None)
    changed = getattr(state, "last_changed", None)
    # Preserve the invalid reading as an invalid observation for the base
    # to classify. Don't synthesize a report timestamp or convert unknown units.
    value = float("nan")
    scale = {"W": 1, "kW": 1000}.get(state.attributes.get("unit_of_measurement"))
    if scale is not None:
        try:
            if type(state.state) in (int, float, str):
                value = float(state.state) * scale
        except (TypeError, ValueError, OverflowError):
            pass
    return Observation(value, reported, Source.ENTITY_REPORT,
                       changed if isinstance(changed, datetime) else None)


def power_meter(hass, entity_id, *, max_age, now=utcnow):
    """Read a watt report with its original timestamp, not the lookup time."""
    _require_domain(entity_id, "sensor")

    async def read():
        return power_observation(hass.states.get(entity_id))

    return PowerMeter(read, max_age=max_age, now=now)

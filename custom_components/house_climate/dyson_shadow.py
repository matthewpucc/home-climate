"""Opt-in local MQTT diagnostics. Never supply this reader to a command adapter."""
from __future__ import annotations

import asyncio
from contextlib import ExitStack
from dataclasses import dataclass
from datetime import datetime
from math import isfinite

from homeassistant.config_entries import ConfigEntryState
from homeassistant.core import callback
from homeassistant.helpers import device_registry as dr, entity_registry as er

from .controller.device_io import utcnow
from .controller.dyson_feedback import heater_state
from .device_io_adapters import power_observation
from .power_guard import HEATER_OFF_MAX_W, OFF_ACK_SECONDS


@dataclass(frozen=True)
class UnverifiedEvent:
    """Provider callback data has no MQTT retain, duplicate or session metadata."""

    kind: str
    fpwr: str | None
    hmod: str | None
    hsta: str | None


@dataclass
class _Inbox:
    # The provider serializes MQTT callbacks. Replacing this object on disconnect
    # fences a callback still running on the previous connection.
    latest: tuple[datetime, UnverifiedEvent] | None = None
    wake_pending: bool = False


@dataclass(frozen=True)
class ShadowComparison:
    """One diagnostic sample, with independent clocks and no command result."""

    generation: int | None
    unverified_event: UnverifiedEvent | None
    native: tuple[str, str] | None
    climate: tuple[str, str] | None
    watts: float | None
    native_age: float | None
    climate_age: float | None
    meter_age: float | None
    frame_timing: str | None
    climate_timing: str | None
    meter_timing: str | None
    event_age: float | None = None

    @property
    def climate_matches(self) -> bool | None:
        if self.native is None or self.climate is None:
            return None
        return self.native == self.climate

    @property
    def load_matches(self) -> bool | None:
        if self.native is None or self.watts is None:
            return None
        return (self.native[1] == "heating") == (self.watts >= HEATER_OFF_MAX_W)


def _age(now, stamp):
    if isinstance(stamp, datetime) and stamp.utcoffset() is not None:
        return (now - stamp).total_seconds()
    return None


def _report_age(now, state):
    if state is None or state.attributes.get("restored") or state.attributes.get("assumed_state"):
        return None
    return _age(now, state.last_reported)


def _timing(now, received, dispatched):
    """Classify receipt timing only. Even an in-window report can predate the request."""
    if dispatched is None:
        return None
    elapsed = _age(now, dispatched)
    if elapsed is None or elapsed < 0:
        return "invalid_boundary"
    if received is None or received <= dispatched:
        return "timeout" if elapsed >= OFF_ACK_SECONDS else "pending"
    return "late" if (received - dispatched).total_seconds() > OFF_ACK_SECONDS else "in_window"


def registered_binding(hass, heater, meter):
    """Pin the registry identities even if the unpowered provider is retrying."""
    registry = er.async_get(hass)
    climate = registry.async_get(heater)
    power = registry.async_get(meter)
    if (climate is None or climate.disabled or not climate.config_entry_id
            or climate.platform != "hass_dyson" or not climate.device_id
            or power is None or power.disabled or not power.device_id
            or power.device_id == climate.device_id or power.platform == "hass_dyson"):
        return None
    device = dr.async_get(hass).async_get(climate.device_id)
    entry = hass.config_entries.async_get_entry(climate.config_entry_id)
    if (entry is None or entry.domain != "hass_dyson"
            or device is None or device.model != "527K"):
        return None
    return (entry, climate.id, climate.device_id, climate.unique_id,
            power.id, power.device_id, power.config_entry_id, power.unique_id)


def _binding(hass, heater, meter):
    registered = registered_binding(hass, heater, meter)
    if registered is None or registered[0].state != ConfigEntryState.LOADED:
        return None
    entry, _, device_id, unique_id, *_ = registered
    device = dr.async_get(hass).async_get(device_id)
    coordinator = hass.data.get("hass_dyson", {}).get(entry.entry_id)
    provider = getattr(coordinator, "device", None)
    if (provider is None or getattr(provider, "connection_type", None) != "local_only"
            or not provider.serial_number or not provider.mqtt_prefix
            or ("hass_dyson", provider.serial_number) not in device.identifiers
            or unique_id != f"{provider.serial_number}_climate"):
        return None
    return (provider, *registered, provider.mqtt_prefix)


def _field(value, allowed):
    if isinstance(value, list) and len(value) == 2:
        value = value[1]
    return value if value in allowed else None


class DysonShadow:
    """One startup binding. The guard and command adapters never read this object."""

    def __init__(self, hass, entry, bindings, *, max_age, enabled=False):
        self._hass = hass
        self._max_age = max_age
        self._binding = self._read = None
        self._inbox = _Inbox()
        self._ready = asyncio.Event()
        self._cleanup = ExitStack()
        if enabled is not True or not bindings.heater_power:
            return
        if not isfinite(max_age) or max_age <= 0:
            raise ValueError("Expected a positive and finite comparison age")
        self._heater = bindings.heater
        self._meter = bindings.heater_power
        binding = _binding(hass, self._heater, self._meter)
        if binding is None:
            return
        provider, owner = binding[:2]
        self._binding = binding
        try:
            provider.add_message_callback(self._message)
            self._cleanup.callback(provider.remove_message_callback, self._message)
            provider.add_connection_callback(self._reset)
            self._cleanup.callback(provider.remove_connection_callback, self._reset)
            # Only the proposed provider hook can supply frame-level metadata.
            open_frames = getattr(provider, "open_heater_frames", None)
            if open_frames is not None:
                self._read, close = open_frames()
                self._cleanup.callback(close)
            # A timed trial owns both lifecycle listeners itself. Registering a
            # new permanent unload callback on every Start would retain readers.
            if entry is not None:
                owner.async_on_unload(self.close)
                entry.async_on_unload(self.close)
        except Exception:
            self.close()

    @callback
    def _reset(self):
        self._inbox = _Inbox()
        self._ready.set()

    @callback
    def _wake(self, inbox):
        if self._inbox is inbox:
            self._ready.set()

    def _message(self, topic, data):
        """On the provider thread, replace one immutable hint. No HA or device I/O."""
        inbox = self._inbox
        binding = self._binding
        if binding is None:
            return
        provider = binding[0]
        if (provider.connection_status != "Local" or provider.connection_type != "local_only"
                or topic != f"{provider.mqtt_prefix}/{provider.serial_number}/status/current"
                or not isinstance(data, dict)):
            return
        kind = data.get("msg")
        state = data.get("product-state")
        if kind not in ("CURRENT-STATE", "STATE-CHANGE") or not isinstance(state, dict):
            return
        event = UnverifiedEvent(kind, _field(state.get("fpwr"), ("ON", "OFF")),
                                _field(state.get("hmod"), ("HEAT", "OFF")),
                                _field(state.get("hsta"), ("HEAT", "OFF")))
        if any((event.fpwr, event.hmod, event.hsta)):
            inbox.latest = (utcnow(), event)
            if not inbox.wake_pending:
                inbox.wake_pending = True
                self._hass.loop.call_soon_threadsafe(self._wake, inbox)

    @callback
    def close(self):
        self._binding = self._read = None
        self._reset()
        self._cleanup.close()

    async def next_snapshot(self, *, timeout: float, dispatched_at=None) -> ShadowComparison | None:
        """Await a coalesced update or disconnect. Timeout and cancellation propagate."""
        if self._binding is None:
            return None
        if not isfinite(timeout) or timeout <= 0:
            raise ValueError("Expected a positive and finite wait timeout")
        async with asyncio.timeout(timeout):
            await self._ready.wait()
        self._ready.clear()
        self._inbox.wake_pending = False
        return self.snapshot(dispatched_at=dispatched_at)

    def snapshot(self, *, dispatched_at=None, now=None) -> ShadowComparison | None:
        """Read on the HA loop. Never queue a previously read frame for later use."""
        if self._binding is None:
            return None
        binding = _binding(self._hass, self._heater, self._meter)
        if (binding is None or binding[0] is not self._binding[0]
                or binding[1:] != self._binding[1:]):
            self.close()
            return None

        climate = self._hass.states.get(self._heater)
        meter = self._hass.states.get(self._meter)
        local = binding[0].connection_status == "Local"
        if not local:
            self._inbox = _Inbox()
        event = self._inbox.latest
        frame = self._read() if local and self._read else None
        now = now or utcnow()

        def fresh(age):
            return age is not None and 0 <= age <= self._max_age

        native = generation = native_age = received = None
        if frame is not None:
            session, route, stamp, fan, mode, action = frame
            if route == "Local":
                generation = session
                native_age = _age(now, stamp)
                if fresh(native_age):
                    native = heater_state(fan, mode, action)
                    if native is not None:
                        received = stamp

        climate_age = _report_age(now, climate)
        reported = None
        if fresh(climate_age):
            action = climate.attributes.get("hvac_action")
            if (climate.state in ("off", "fan_only", "heat")
                    and action in ("off", "idle", "fan", "heating", "cooling")):
                reported = climate.state, action

        meter_age = _report_age(now, meter)
        power = power_observation(meter) if fresh(meter_age) else None
        watts = (power.value if power and isfinite(power.value) and power.value >= 0 else None)
        event_age = _age(now, event[0]) if event else None
        return ShadowComparison(
            generation=generation,
            unverified_event=event[1] if fresh(event_age) else None,
            event_age=event_age,
            native=native, climate=reported, watts=watts,
            native_age=native_age, climate_age=climate_age, meter_age=meter_age,
            frame_timing=_timing(now, received, dispatched_at),
            climate_timing=_timing(now, climate.last_reported if reported else None, dispatched_at),
            meter_timing=_timing(now, power.observed_at if watts is not None else None, dispatched_at),
        )

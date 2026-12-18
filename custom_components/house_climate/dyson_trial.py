"""One explicit, in-memory trial on the existing local Dyson connection."""
from __future__ import annotations

from collections import deque
from contextlib import ExitStack
from dataclasses import asdict
from datetime import timedelta

import voluptuous as vol

from homeassistant.config_entries import ConfigEntryState
from homeassistant.const import EVENT_HOMEASSISTANT_STOP
from homeassistant.core import SupportsResponse, callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.event import (
    async_track_entity_registry_updated_event, async_track_state_change_event,
    async_track_state_report_event,
)
from homeassistant.loader import IntegrationNotLoaded, async_get_loaded_integration

from .const import DOMAIN
from .controller.device_io import utcnow
from .device_io_adapters import power_observation
from .dyson_shadow import DysonShadow, registered_binding
from .power_guard import HEATER_OFF_MAX_W

SERVICE = "dyson_shadow_trial"
TRIAL_SECONDS = 24 * 60 * 60
MAX_AGE = 35
RECENT_LIMIT = 12
WAITING = (ConfigEntryState.SETUP_RETRY, ConfigEntryState.SETUP_IN_PROGRESS)


def _sample(snapshot):
    """Keep the stock callback explicitly separate from native evidence."""
    return {
        "unverified_event": asdict(snapshot.unverified_event) if snapshot.unverified_event else None,
        "event_age_seconds": snapshot.event_age,
        "native": snapshot.native,
        "native_age_seconds": snapshot.native_age,
        "climate": snapshot.climate,
        "climate_age_seconds": snapshot.climate_age,
        "watts": snapshot.watts,
        "meter_age_seconds": snapshot.meter_age,
        "native_matches_climate": snapshot.climate_matches,
        "native_matches_load": snapshot.load_matches,
    }


class DysonTrial:
    """One deadline spans initial setup retries, disconnections and guard recovery."""

    def __init__(self, hass, bindings):
        self.hass = hass
        self.bindings = bindings
        self.deadline = hass.loop.time() + TRIAL_SECONDS
        self.expires = utcnow() + timedelta(seconds=TRIAL_SECONDS)
        self.cleanup = ExitStack()
        self.reader = None
        self.ended = None
        self.recent = deque(maxlen=RECENT_LIMIT)
        self.updates = 0
        self.relay_on = None
        self.startup = {}
        self.last_setup = None
        self.binding = self._registered()
        if not self.binding:
            raise HomeAssistantError("A registered 527K and a separate dedicated heater watt meter are required")
        owner = self.binding[0]
        try:
            version = async_get_loaded_integration(hass, "hass_dyson").version
        except IntegrationNotLoaded as exc:
            raise HomeAssistantError("The Dyson integration is unavailable") from exc
        if str(version) != "0.40.1":
            raise HomeAssistantError("This trial requires the reviewed hass_dyson 0.40.1 provider")
        try:
            self.cleanup.callback(hass.loop.call_at(self.deadline, self.close, "expired").cancel)
            self.cleanup.callback(owner.async_on_state_change(self._changed))
            self.cleanup.callback(async_track_entity_registry_updated_event(
                hass, (bindings.heater, bindings.heater_power), self._check_binding))
            if bindings.heater_switch:
                entities = (bindings.heater, bindings.heater_power)
                self.cleanup.callback(async_track_state_change_event(
                    hass, (*entities, bindings.heater_switch), self._report))
                self.cleanup.callback(async_track_state_report_event(hass, entities, self._report))
            self._sync(owner.state)
        except Exception:
            self.close("unavailable")
            raise

    def _registered(self):
        if self.bindings is None or not self.bindings.heater_power:
            return None
        return registered_binding(self.hass, self.bindings.heater, self.bindings.heater_power)

    def _mark(self, name, stamp):
        """First report times after the observed relay edge, never a recovery decision."""
        if self.relay_on is not None and self.relay_on < stamp <= utcnow():
            self.startup.setdefault(name, round((stamp - self.relay_on).total_seconds(), 3))

    @callback
    def _report(self, event):
        state = event.data.get("new_state")
        if (self.ended is not None or state is None or state.attributes.get("restored")
                or state.attributes.get("assumed_state")):
            return
        stamp = event.data.get("last_reported", state.last_reported)
        if state.entity_id == self.bindings.heater_switch:
            prior = event.data.get("old_state")
            if (state.state == "on" and prior and prior.state == "off"
                    and not prior.attributes.get("restored") and not prior.attributes.get("assumed_state")
                    and stamp <= utcnow()):
                self.relay_on = stamp
                self.startup = {"relay_on_at": stamp.isoformat()}
            elif state.state == "off":
                self._mark("relay_off_seconds", stamp)
                self.relay_on = None
        elif self.relay_on is not None and state.entity_id == self.bindings.heater:
            if state.state == "off" and state.attributes.get("hvac_action") == "off":
                self._mark("ha_off_seconds", stamp)
        elif self.relay_on is not None and state.entity_id == self.bindings.heater_power:
            reading = power_observation(state)
            if reading and 0 <= reading.value < HEATER_OFF_MAX_W:
                self._mark("low_watts_seconds", stamp)

    @callback
    def _changed(self):
        # Capture every transition (including unload followed by immediate setup).
        # Don't mutate HA's listener list while it is being iterated.
        if self.ended is None:
            self.hass.loop.call_soon(self._sync, self.binding[0].state)

    @callback
    def _check_binding(self, _event=None):
        if self.ended is None:
            if self.hass.loop.time() >= self.deadline:
                self.close("expired")
            elif self._registered() != self.binding:
                self.close("binding_changed")

    @callback
    def _sync(self, state):
        try:
            self._check_binding()
            if self.ended is not None:
                return
            if state == ConfigEntryState.SETUP_IN_PROGRESS:
                self.last_setup = utcnow().isoformat()
            if state in WAITING and self.reader is None:
                return
            if state != ConfigEntryState.LOADED:
                self.close("provider_unloaded")
                return
            if self.reader is None:
                # The trial listens for both entries' unloads, including while
                # setup is retrying and there is no device to attach to yet.
                self.reader = DysonShadow(self.hass, None, self.bindings, max_age=MAX_AGE, enabled=True)
                self.cleanup.callback(self.reader.close)
                if self.reader.snapshot() is None:
                    self.close("local_binding_unavailable")
                    return
                self._mark("provider_loaded_seconds", utcnow())
                self.hass.async_create_background_task(
                    self._observe(self.reader), "Dyson shadow trial", eager_start=False)
        except Exception:
            self.close("observer_error")

    async def _observe(self, reader):
        try:
            while self.ended is None:
                remaining = self.deadline - self.hass.loop.time()
                if remaining <= 0:
                    self.close("expired")
                    return
                snapshot = await reader.next_snapshot(timeout=remaining)
                if self.ended is not None:
                    return
                if snapshot is None:
                    self.close("binding_changed")
                    return
                self._check_binding()
                if self.ended is None:
                    self.updates += 1
                    if snapshot.unverified_event:
                        self._mark("callback_seconds", utcnow() - timedelta(seconds=snapshot.event_age))
                    self.recent.append({"at": utcnow().isoformat(), **_sample(snapshot)})
        except TimeoutError:
            self.close("expired")
        except Exception:
            self.close("observer_error")
        finally:
            self.close("stopped")

    @callback
    def close(self, reason="stopped"):
        if self.ended is not None:
            return
        self.ended = reason
        self.recent.clear()
        self.startup.clear()
        self.last_setup = self.relay_on = None
        self.reader = self.binding = None
        try:
            self.cleanup.close()  # Closing the reader also wakes next_snapshot.
        except Exception:
            self.ended = "cleanup_error"

    def status(self):
        sample = None
        try:
            self._check_binding()
            if self.reader is not None:
                sample = self.reader.snapshot()
                if sample is None:
                    self.close("binding_changed")
        except Exception:
            self.close("observer_error")
        if self.ended is not None:
            return {"active": False, "status": self.ended}
        return {
            "active": True,
            "status": "waiting_for_provider" if self.reader is None else "listening",
            "expires_at": self.expires.isoformat(),
            "updates": self.updates,
            "last_provider_setup_attempt_at": self.last_setup,
            "last_startup": dict(self.startup),
            "latest": _sample(sample) if sample else None,
            "recent": list(self.recent),
        }


def register(hass, entry, runtime):
    """Expose trial controls without changing controller options or calling the guard."""
    trial = None

    @callback
    def close(_event=None):
        if trial is not None:
            trial.close()

    async def handle(call):
        nonlocal trial
        user = await hass.auth.async_get_user(call.context.user_id) if call.context.user_id else None
        if user is None or not user.is_admin or call.context.parent_id is not None:
            raise HomeAssistantError("Run the Dyson trial directly as a Home Assistant administrator")
        if hass.is_stopping or hass.data.get(DOMAIN) is not runtime or runtime.stop_event.is_set():
            raise HomeAssistantError("Home Climate is unavailable")
        operation = call.data["operation"]
        if operation == "stop":
            close()
        elif operation == "start" and (trial is None or trial.ended is not None):
            trial = DysonTrial(hass, runtime.power_bindings)
        result = trial.status() if trial is not None else {"active": False, "status": "stopped"}
        # Copy only published, non-identifying fields. Never ask the guard to
        # perform a check, rearm, acknowledge, or initiate recovery.
        guard = runtime.status.get("power_guard") or {}
        result["guard_latched"] = guard.get("latched")
        result["guard_blocked"] = guard.get("blocked")
        result["manual_recovery_required"] = guard.get("manual_recovery_required")
        result["power_cut_confirmed"] = guard.get("power_cut_confirmed")
        result["supervised_recovery"] = (guard.get("supervised_recovery") or {}).get("status")
        return result

    hass.services.async_register(
        DOMAIN, SERVICE, handle,
        schema=vol.Schema({vol.Required("operation"): vol.In(("start", "status", "stop"))}),
        supports_response=SupportsResponse.ONLY,
    )
    entry.async_on_unload(close)
    entry.async_on_unload(hass.bus.async_listen_once(EVENT_HOMEASSISTANT_STOP, close))

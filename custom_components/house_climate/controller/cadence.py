"""Slow comfort decisions with fresh, reduction-only safety checks on every tick."""
from __future__ import annotations

import time
import math
from copy import deepcopy
from dataclasses import asdict, replace
from datetime import datetime

from .config import Config, Settings
from .policy import Plan, Policy, call_target_f
from .sensors import Sensors
from .head_guard import protection_requested
from .protection_context import limits


class DecisionCadence:
    """Cache comfort requests; a maintenance tick may only make them safer.

    State events wake maintenance promptly without advancing the comfort timer.
    Explicit settings/schedule changes and newly confirmed house-protection conditions
    are the exceptions. Executor mutations never reach the cached policy plan.
    """

    def __init__(self, config: Config, policy=None, clock=None):
        self.config = config
        self.clock = clock or time.monotonic
        self.policy = policy if policy is not None else Policy(config, clock=self.clock)
        self.sensors = Sensors(config)
        self.window_contacts = self.policy.operating.contacts
        self.cached_plan: Plan | None = None
        self.next_decision = 0.0
        self._signature = None
        self._emergencies = set()
        self._decision_warnings: list[str] = []
        self._safety_warnings: list[str] = []

    @property
    def interval(self):
        return self.config.decision_interval_seconds

    def reset(self):
        self.policy = Policy(self.config, clock=self.clock)
        self.sensors = Sensors(self.config)
        self.window_contacts = self.policy.operating.contacts
        self.cached_plan = None
        self.next_decision = 0.0
        self._signature = None
        self._emergencies = set()
        self._decision_warnings = []
        self._safety_warnings = []

    def status(self, monotonic_now=None):
        stamp = self.clock() if monotonic_now is None else monotonic_now
        return {
            "decision_remaining_seconds": max(0.0, self.next_decision - stamp) if self.cached_plan else 0.0,
            "decision_interval_seconds": self.interval,
        }

    def _settings_signature(self, settings, now):
        profiles = []
        for name, room in self.config.zones.items():
            profile = asdict(settings.profile(room, now, self.config.timezone, name))
            for key in ("target_f", "half_band_f", "fan_percentage", "low_f", "high_f"):
                if profile[key] is not None:
                    profile[key] = settings.value(profile[key])
            profiles.append((name, tuple(sorted(profile.items()))))
        context = self.policy.context
        effects = tuple(sorted((name, mode) for name, directions in context.window_effects.items()
                               for mode, detail in directions.items() if detail.get("active")))
        emergencies = tuple(sorted((name, mode, bool(detail.get("measured")))
                                   for name, directions in context.emergencies.items()
                                   for mode, detail in directions.items() if detail.get("active")))
        protection = (context.low_f, context.high_f, context.outdoor_regime,
                      context.tie_mode, context.preferred_emergency_mode, emergencies)
        return (tuple(profiles), tuple(sorted(settings.numbers.items())),
                tuple(sorted((key, value.isoformat()) for key, value in settings.times.items())),
                tuple(sorted(settings.toggles.items())), effects, protection,
                context.confirmed_open_rooms, tuple(sorted(settings.room_fan_overrides.items())),
                tuple(sorted(settings.room_fan_minimums.items())), tuple(sorted(settings.protection_only_rooms)))

    def _warning(self, message):
        if message not in self._safety_warnings:
            self._safety_warnings.append(message)

    def _inhibit(self, head, reason):
        self.cached_plan.head_targets_f.pop(head, None)
        getattr(self.cached_plan, "head_call_targets_f", {}).pop(head, None)
        self.cached_plan.head_protections.pop(head, None)
        self.cached_plan.inhibited_heads[head] = reason
        self._safety_warnings = [warning for warning in self._safety_warnings
                                 if not warning.startswith(f"{head}: ")]
        self._warning(f"{head}: {reason}; waiting for next comfort decision")

    def _trim(self, states, rooms, now, climate_unit="°F"):
        plan = self.cached_plan
        if self.policy.operating.outdoor_observation is not None:
            sampled_at, samples = self.policy.operating.outdoor_observation
            plan.outdoor_source_evidence = {"sampled_at": sampled_at,
                                            "sources": [asdict(sample) for sample in samples]}
        low, high = limits(self.config, self.policy.context)
        plan.window_states = self.policy.context.window_states
        plan.protection_context = self.policy.context.as_dict()
        plan.decision_valid_until_monotonic = self.policy.context.valid_until_monotonic
        guard = self.policy.head_guard
        guard.observe(rooms, plan.room_targets, states)
        for head, entity in self.config.heads.items():
            names = [name for name, room in self.config.zones.items() if room.head == head]
            requested = {mode for mode in ("heat", "cool")
                         if any(plan.room_targets.get(name, {}).get(f"{mode}_requested")
                                for name in names)}
            if (plan.mode in ("heat", "cool")
                    and (head in plan.head_targets_f or head in plan.inhibited_heads)):
                requested.add(plan.mode)
            details = {}
            for mode in requested:
                detail = guard.constraint(head, mode, rooms, plan.room_targets, states)
                if detail:
                    details[mode] = detail
            if details:
                plan.head_constraints[head] = details
            else:
                plan.head_constraints.pop(head, None)
            if plan.mode in ("heat", "cool") and (detail := details.get(plan.mode)):
                self._inhibit(head, detail["reason"])
            protection = guard.protection(head, plan.mode, rooms, plan.room_targets)
            if (head in plan.head_targets_f and states.get(entity, {}).get("state") != plan.mode
                    and not protection and any((name, plan.mode) in self.policy.forecast_pending for name in names)):
                # Revalidate unstarted cached requests before minimum-Off or
                # delayed dispatch can turn an obsolete forecast into a call.
                needed = False
                for name in names:
                    if name not in rooms or name not in plan.room_targets:
                        continue
                    target = plan.room_targets[name]
                    fresh = self.policy.demand(name, rooms[name],
                        (target["low_f"], target["high_f"], target["target_f"]),
                        target["priority"], running_modes=set(), update=False)
                    if fresh.get(plan.mode, {}).get("active"):
                        needed = True
                    elif (name, plan.mode) in self.policy.forecast_pending:
                        self.policy.forecast_pending.discard((name, plan.mode))
                        self.policy.calls[name, plan.mode] = False
                        target[f"{plan.mode}_requested"] = False
                if not needed:
                    self._inhibit(head, f"Pending {plan.mode} request cleared before activation")
            if protection and head in plan.head_targets_f:
                plan.head_protections[head] = protection
            else:
                previous = plan.head_protections.pop(head, None)
                if (previous and head in plan.head_targets_f
                        and self.config.head_protection_call_offset_f is not None):
                    # Release a stronger protective setpoint along with its authority.
                    plan.head_call_targets_f[head] = call_target_f(
                        self.config, entity, plan.mode, plan.head_targets_f[head], states, climate_unit)
            modes = states.get(entity, {}).get("attributes", {}).get("hvac_modes") or []
            unmet = {}
            for mode in requested:
                if request := self.policy.unavailable_request(
                        head, mode, rooms, plan.room_targets, states, climate_unit):
                    unmet[mode] = request
            if unmet:
                plan.unavailable_mode_requests[head] = unmet
            else:
                plan.unavailable_mode_requests.pop(head, None)
            if plan.mode in ("heat", "cool") and modes and plan.mode not in modes:
                self._inhibit(head, f"{plan.mode} unavailable (HA modes: {', '.join(modes)})")

        if self.config.heater_entity:
            was_heating, was_fan = plan.heater_on, plan.auxiliary_fan_only
            stop_revision = states.get(self.config.heater_entity, {}).get("attributes", {}).get(
                "home_climate_auxiliary_stop_revision", 0)
            independent_stop = stop_revision != plan.auxiliary_policy.get("stop_revision", stop_revision)
            if independent_stop:
                # An independent watchdog may see a transient high reading and
                # stop Heat before the worker sees that reading. Its Off still
                # invalidates the cached positive request until a fresh decision.
                self.policy.auxiliary_dispatch.active = False
                plan.heater_on = self.policy.heater_on = False
            self.policy.update_auxiliary(plan, states, rooms, now, allow_start=False)
            if independent_stop:
                plan.auxiliary_policy["reason"] = "Independent auxiliary stop; waiting for the next comfort decision"
            if was_heating and not plan.heater_on:
                self._warning("Auxiliary heat stopped by fresh room temperature/probe check; waiting for next comfort decision")
            if was_fan and not plan.auxiliary_fan_only:
                self._warning("Auxiliary circulation stopped by fresh room temperature/probe check; waiting for next comfort decision")

        if plan.reserve_split and self.policy.reserve_attempt.stage == "idle":
            from .reserve_split import observe as observe_reserve_split
            plan.reserve_split = observe_reserve_split(
                self.policy, plan, states, rooms, now, plan.reserve_split["cooling_heads"])

        for key, fan in self.policy.fan_controls.items():
            room = rooms.get(fan.room)
            unsafe = not room or (fan.strategy != "directed"
                                  and plan.room_targets.get(fan.room, {}).get("protection_only", False))
            if fan.strategy in ("cooling", "transfer"):
                unsafe = unsafe or room.low <= low + .25
            if fan.strategy == "transfer":
                unsafe = unsafe or fan.source_room not in rooms
            assist_head = plan.fan_head_assists.get(fan.entity_id)
            minimum = math.ceil(fan.purification_minimum)
            if unsafe and plan.fans.get(fan.entity_id, 0) > minimum:
                plan.fans[fan.entity_id] = minimum
                if assist_head:
                    plan.fan_head_assists.pop(fan.entity_id, None)
                    self.policy.transfer_on[key] = False
                self._warning(f"Circulation fan {fan.entity_id}: thermal boost stopped by fresh room temperature/probe check; "
                              + (f"purification minimum {minimum}% retained" if minimum else "waiting for next comfort decision"))
                continue
            if assist_head and assist_head not in plan.head_targets_f:
                # Assistance depends on its selected head. Ambient transfer
                # can still help independently, using the already-on threshold.
                source = rooms.get(fan.source_room)
                target = plan.room_targets.get(fan.room, {}).get("target_f")
                useful = False
                if not unsafe and source and target is not None:
                    delta = room.temperature - source.temperature
                    useful = (((room.temperature > target and delta > 0)
                               or (room.temperature < target and delta < 0))
                              and abs(delta) > .25)
                plan.fan_head_assists.pop(fan.entity_id, None)
                if not useful and plan.fans.get(fan.entity_id, 0) > minimum:
                    plan.fans[fan.entity_id] = minimum
                    self.policy.transfer_on[key] = False
                    self._warning(f"Circulation fan {fan.entity_id}: assisted head is inhibited and ambient transfer is not useful; "
                                  + (f"purification minimum {minimum}% retained" if minimum else "waiting for next comfort decision"))
        # Fresh head feedback can reveal conditioned air even when the ambient
        # gradient still looks useful. Maintenance only removes cached fan calls.
        prior_warnings = set(plan.warnings)
        self.policy.trim_transfer_fans(plan, states, rooms, now)
        self.policy.directed_airflow.update(plan, rooms, now, allow_start=False)
        for warning in plan.warnings:
            if warning not in prior_warnings:
                self._warning(warning)

    def decide(self, states: dict, now: datetime, settings: Settings, climate_unit="°F", *, monotonic_now=None,
               reserve_proof_supported=False, reserve_proof=None, reserve_isolated_at=None):
        settings = self.policy.seasonal_settings(states, now, settings)
        stamp = self.clock() if monotonic_now is None else monotonic_now
        environment = self.policy.operating.environment(states, now, monotonic_now=stamp)
        self.policy.context = environment
        profiles = {name: settings.profile(room, now, self.config.timezone, name)
                    for name, room in self.config.zones.items()}
        self.policy._profiles = profiles
        self.policy._protection_only = settings.protection_only_rooms
        bands = {name: self.policy.band(name, settings, now) for name in self.config.zones}
        targets = {name: self.policy.stop_targets(band, comfort_enabled=profiles[name].comfort_enabled, protection_only=name in settings.protection_only_rooms)
                   for name, band in bands.items()}
        rooms, sensor_warnings = self.sensors.read(states, now, climate_unit,
                                                  targets=targets, calls=self.policy.calls,
                                                  head_requests=self.policy.head_requests, protection=environment)
        context = self.policy.operating.rooms(environment, states, rooms, bands, profiles, settings, now,
                                             monotonic_now=stamp)
        if context.enabled:
            deadline = self.sensors.confirmation_deadline(now, stamp)
            if deadline is not None:
                current = context.valid_until_monotonic
                context = replace(context, valid_until_monotonic=deadline if current is None else min(current, deadline))
        self.policy.context = context
        self.policy.head_guard.context = context
        # A queued forecast can become a genuine comfort/house demand between
        # slow decisions. Preserve that stronger provenance and its ordinary
        # target-reaching hysteresis if the original forecast later clears.
        for name, mode in list(self.policy.forecast_pending):
            if name in rooms and self.policy.actual_demand(rooms[name], bands[name], mode):
                self.policy.forecast_pending.discard((name, mode))
        signature = self._settings_signature(settings, now)
        emergencies = {(name, direction) for name, room in rooms.items()
                       for direction in ("heat", "cool")
                       if protection_requested(self.config, room, direction, context=context, name=name)}
        # Loss of a source is not evidence that its previous danger resolved.
        # Restore of that same known condition waits for the normal decision;
        # a newly dangerous valid reading still gets prompt protection priority.
        emergencies.update(condition for condition in self._emergencies
                           if condition[0] not in rooms)
        if (self.cached_plan is None or stamp >= self.next_decision or signature != self._signature
                or self.policy.reserve_attempt.stage != "idle"
                or emergencies - self._emergencies):
            # Carry maintenance evidence into the policy's separate sensor reader.
            # In particular, persistent-outlier confirmation must not restart at
            # every slow decision or wait another interval after a safety breach.
            self.policy.sensors = deepcopy(self.sensors)
            self.cached_plan = self.policy.decide(states, now, settings, climate_unit,
                                                  context=context, monotonic_now=stamp,
                                                  reserve_proof_supported=reserve_proof_supported,
                                                  reserve_proof=reserve_proof,
                                                  reserve_isolated_at=reserve_isolated_at)
            self.next_decision = stamp + self.interval
            self._signature = signature
            self._decision_warnings = [warning for warning in self.cached_plan.warnings if warning not in sensor_warnings]
            self._safety_warnings = []
        self._emergencies = emergencies
        self._trim(states, rooms, now, climate_unit)
        self.policy.head_requests = {head: self.cached_plan.mode for head in self.cached_plan.head_targets_f}
        plan = deepcopy(self.cached_plan)
        if plan.mode_hold_remaining_seconds is not None:
            elapsed = max(0.0, stamp - (self.next_decision - self.interval))
            remaining = plan.mode_hold_remaining_seconds - elapsed
            # A maintenance tick cannot decide that an expired candidate is
            # eligible. Only a fresh policy decision may revalidate the score.
            plan.mode_hold_remaining_seconds = remaining if remaining > 0 else None
        if self.policy.seasonal_status is not None:
            plan.seasonal = self.policy.seasonal_status.as_dict()
        plan.rooms = {name: asdict(room) for name, room in rooms.items()}
        plan.window_states = context.window_states
        plan.protection_context = context.as_dict()
        plan.decision_valid_until_monotonic = context.valid_until_monotonic
        from .recovery_inputs import signature
        plan.recovery_inputs = signature(self.config, states, now, settings, climate_unit)
        from .window_authorization import refresh_window_authorizations
        refresh_window_authorizations(plan, self.config, states, now, settings,
            monotonic_now=stamp, expires_at_monotonic=self.next_decision,
            climate_unit=climate_unit)
        plan.warnings = list(dict.fromkeys(self._decision_warnings + sensor_warnings + self._safety_warnings))
        return plan

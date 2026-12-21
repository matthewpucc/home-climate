from __future__ import annotations

import math
import time
from dataclasses import dataclass, replace
from datetime import datetime, timezone

from .config import Config
from .diagnostics import HeadTransitions
from .ha import HAActivationDeferred, HAError, HARecoveryOffVerified
from .head_guard import head_constraint
from .head_fan_investigation import fan_evidence
from .manual_head_direction import manual_heads_off, permits_direction, read_scope, trusted_mode
from .protection_context import limits
from .policy import Plan, call_target_f, head_native_target, native_target, uses_whole_fahrenheit
from .sensors import from_f, to_f
from .auxiliary_dispatch import manual_auxiliary, soc_grace_continuation, soc_grace_observed
from .auxiliary_target import AuxiliaryTarget, trusted_auxiliary_state


class ControlFault(RuntimeError):
    pass


class CommandTimeout(ControlFault):
    """A device has not confirmed a command; its physical state is uncertain."""


@dataclass
class Pending:
    command: tuple
    since: float
    baseline: tuple | None = None
    fresh: bool = False
    receipt: bool = False
    activation_since: float | None = None
    request_id: int | None = None


@dataclass
class ClimateRecovery:
    baseline: tuple
    reason: str
    off_receipt: bool = False
    last_attempt: float | None = None
    command: tuple | None = None


@dataclass
class SharedStop:
    since: float
    baseline: tuple
    attempts: int = 0
    receipt: bool = False
    failed: bool = False
    confirmed: bool = False
    last_attempt: float | None = None


@dataclass
class FanRetry:
    command: tuple | None
    message: str
    retry_at: float
    attempts: int


@dataclass
class HeadCycle:
    mode: str | None = None
    run_since: float | None = None
    off_since: float | None = None
    target_f: float | None = None
    call_target_f: float | None = None
    target_native: float | None = None
    profile_signature: tuple | None = None
    fan_handled: bool = False


@dataclass
class AuxiliaryStartup:
    target: AuxiliaryTarget
    since: float | None = None
    phase: str = "target"
    target_requested: bool = False
    heat_requested: bool = False


@dataclass
class AuxiliaryFailure:
    reason: str
    baseline: tuple
    waited_for_jobs: bool = False


class Executor:
    """Nonblocking, acknowledged all-off barrier before any shared mode change."""

    def __init__(self, config: Config, ha, climate_unit: str):
        self.config, self.ha, self.unit = config, ha, climate_unit
        self.phase = "new"
        self.direction = None
        self.all_off_since: float | None = None
        self.pending: dict[str, Pending] = {}
        self.stop_started: float | None = None
        self.fan_failures: dict[str, FanRetry] = {}
        self.fan_observations = {}
        from .airflow_execution import AirflowExecution
        self.airflow = AirflowExecution(self)
        self._fan_airflow_ticket = None
        self.device_issues: dict[str, str] = {}
        self._attention_started: dict[str, float] = {}
        self.recoveries: dict[str, ClimateRecovery] = {}
        self.capability_blocks: dict[str, dict] = {}
        self._states = {}
        self._wanted_modes = {}
        self._refresh_needed = False
        self.head_cycles = {entity: HeadCycle() for entity in config.heads.values()}
        self.cycle_holds: dict[str, dict] = {}
        self._cycle_profiles: dict[str, tuple | None] = {}
        self.head_stop_reasons: dict[str, dict] = {}
        self._observed_head_modes: dict[str, str | None] = {}
        self._acknowledged_head_modes: dict[str, str] = {}
        self._off_requested_since_activation: set[str] = set()
        self._diagnostic_plan: Plan | None = None
        self.reserve_revoked_attempt = None
        self._replacement_startup_checks = set()
        self._replacement_startup_off_requests = {}
        self._shared_stop_context: tuple[str, str] | None = None
        self.shared_stops: dict[str, SharedStop] = {}
        self.head_transitions = HeadTransitions(config.heads.values())
        self._head_repair_epochs = {}
        self._auxiliary_startup: AuxiliaryStartup | None = None
        self._auxiliary_failure: AuxiliaryFailure | None = getattr(ha, "auxiliary_startup_failure", None)
        if self._auxiliary_failure is not None and self.config.heater_entity is not None:
            self._publish_auxiliary_failure(self.config.heater_entity)

    @staticmethod
    def available(state):
        return state.get("state") not in (None, "unknown", "unavailable")

    @classmethod
    def ready(cls, state):
        return cls.available(state) and bool(state.get("attributes", {}).get("hvac_modes"))

    @staticmethod
    def marker(state):
        attrs = state.get("attributes", {})
        return (state.get("state"), attrs.get("temperature"), attrs.get("hvac_action"),
                tuple(attrs.get("hvac_modes") or ()),
                state.get("last_reported"), state.get("last_updated"), state.get("last_changed"))

    @staticmethod
    def reports_off(state):
        return (state.get("state") == "off"
                and state.get("attributes", {}).get("hvac_action") not in ("heating", "cooling"))

    @property
    def waiting_devices(self):
        return sorted(self.device_issues)

    def ensure(self, entity, service, data, matches, states, now, *, force=False, fresh=False,
               deadline=None, auxiliary_target=None, mode_recovery=False):
        command = (service, tuple(sorted(data.items())))
        pending = self.pending.get(entity)
        observed = states.get(entity, {})
        if deadline is not None and now >= deadline:
            raise CommandTimeout(self._command_timeout_message(entity, service, data, observed))
        head_activation = (entity in self.head_cycles and service == "set_temperature"
                           and data.get("hvac_mode") in ("heat", "cool"))
        same_activation = (head_activation and pending is not None
                           and pending.command[0] == "set_temperature"
                           and dict(pending.command[1]).get("hvac_mode") == data["hvac_mode"])
        activation_since = now if head_activation else None
        if same_activation:
            # A new target must not renew the budget for an activation that
            # still has not been confirmed. A previous target arriving on this
            # same poll does complete that command and earns a new budget.
            previous_data = dict(pending.command[1])
            try:
                previous_matches = (
                    observed.get("state") == previous_data["hvac_mode"]
                    and abs(float(observed.get("attributes", {}).get("temperature"))
                            - float(previous_data["temperature"])) < .05
                    and (not pending.fresh or self.marker(observed) != pending.baseline))
            except (KeyError, ValueError, TypeError, OverflowError):
                previous_matches = False
            if pending.command == command or not previous_matches:
                activation_since = (pending.activation_since if pending.activation_since is not None
                                    else pending.since)
        acknowledged = matches(observed) and (
            pending is None or not pending.fresh or self.marker(observed) != pending.baseline)
        if not force and acknowledged and (pending is None or pending.command == command):
            if pending is not None:
                self.head_transitions.record(
                    entity, "command_acknowledged", observed,
                    command_id=pending.request_id, service=service, data=dict(data))
            self.pending.pop(entity, None)
            return True
        if not force and pending and (pending.command == command or same_activation):
            started = activation_since if head_activation else pending.since
            timeout = (self.config.head_activation_timeout_seconds if head_activation
                       else self.config.command_timeout_seconds)
            if now - started >= timeout:
                # A replacement target has not been dispatched yet. Report the
                # actual outstanding command, which recovery will preserve.
                raise CommandTimeout(self._command_timeout_message(
                    entity, pending.command[0], dict(pending.command[1]), observed))
            if pending.command == command:
                return False
        # A transport exception may occur after dispatch. Preserve the command
        # before calling HA so a later off supersedes the uncertain activation.
        self.pending[entity] = Pending(command, now, self.marker(observed), fresh,
                                       activation_since=activation_since)
        self.pending[entity].request_id = self.head_transitions.record(
            entity, "command_requested", observed, service=service, data=dict(data))
        if service == "set_hvac_mode" and data.get("hvac_mode") == "off":
            self._record_controller_head_stop(entity, states, previous_pending=pending)
        try:
            plan = self._diagnostic_plan
            head = next((key for key, value in self.config.heads.items() if value == entity), None)
            from .window_authorization import window_relief_required
            guarded = (head_activation and data.get("hvac_mode") in ("heat", "cool") and plan is not None
                       and (head in plan.window_authorization_heads
                            or window_relief_required(self.config, head, plan, states)))
            reserve_ticket = (getattr(plan, "reserve_split_ticket", None)
                              if head_activation and data.get("hvac_mode") == "cool" else None)
            if reserve_ticket is not None:
                guarded_service = getattr(self.ha, "service_reserve_guarded", None)
                if (guarded or not callable(guarded_service) or entity not in reserve_ticket["heads"]):
                    raise HAActivationDeferred("Reserve cooling requires current native proof without a window exception")
                guarded_service(entity.split(".")[0], service, ticket=reserve_ticket, entity_id=entity, **data)
            elif guarded:
                ticket = plan.window_authorizations.get(head)
                guarded_service = getattr(self.ha, "service_guarded", None)
                if ticket is None or guarded_service is None:
                    raise HAActivationDeferred("Window-relieved conditioning requires a current guarded adapter authorization")
                guarded_service(entity.split(".")[0], service, ticket=ticket,
                                entity_id=entity, **data)
            else:
                if self._fan_airflow_ticket is not None and entity.startswith("fan."):
                    self.ha.airflow_service(self._fan_airflow_ticket, service, **data)
                elif deadline is not None:
                    bounded = getattr(self.ha, "service_before", None)
                    if not callable(bounded):
                        raise HAActivationDeferred("Auxiliary startup requires bounded adapter dispatch")
                    bounded(entity.split(".")[0], service, deadline=deadline,
                            entity_id=entity, **data, **({"auxiliary_target": auxiliary_target} if auxiliary_target else {}))
                elif mode_recovery and callable(getattr(self.ha, "service_mode_recovery", None)):
                    self.ha.service_mode_recovery(entity)
                else:
                    self.ha.service(entity.split(".")[0], service, entity_id=entity, **data,
                                    **({"auxiliary_target": auxiliary_target} if auxiliary_target else {}))
        except HAActivationDeferred:
            self.head_transitions.record(
                entity, "dispatch_deferred", observed,
                command_id=self.pending[entity].request_id, service=service, data=dict(data))
            # Native controls guarantee that no command was dispatched. Keep
            # any earlier command and its original acknowledgement budget.
            if pending is None:
                self.pending.pop(entity, None)
            else:
                self.pending[entity] = pending
            raise
        except Exception as exc:
            # A transport error can follow actual dispatch. It cannot prove
            # that no command reached the device or count as acknowledgement.
            self.head_transitions.record(
                entity, "service_error", observed,
                command_id=self.pending[entity].request_id, service=service,
                data=dict(data), error_type=type(exc).__name__)
            raise
        self.pending[entity].receipt = True
        self.head_transitions.record(
            entity, "service_returned", observed,
            command_id=self.pending[entity].request_id, service=service, data=dict(data))
        return False

    def _sync_issue(self, entity):
        if entity in self.recoveries:
            self.device_issues[entity] = self.recoveries[entity].reason
        elif entity in self.capability_blocks:
            self.device_issues[entity] = self.capability_blocks[entity]["reason"]
        else:
            self.device_issues.pop(entity, None)
            self._attention_started.pop(entity, None)

    def _issue(self, entity, reason, states=None, *, baseline=None, receipt=False):
        if entity == self.config.heater_entity and self._auxiliary_startup is not None:
            observed = self._states if states is None else states
            pending = self.pending.get(entity)
            self._remember_auxiliary_failure(AuxiliaryFailure(
                reason, baseline if baseline is not None else pending.baseline if pending
                else self.marker(observed.get(entity, {}))))
            self._auxiliary_startup = None
            self._publish_auxiliary_failure(entity)
        recovery = self.recoveries.get(entity)
        if recovery:
            recovery.reason = reason
        else:
            states = self._states if states is None else states
            pending = self.pending.get(entity)
            if baseline is None:
                baseline = pending.baseline if pending else self.marker(states.get(entity, {}))
            is_off = bool(pending and pending.command == ("set_hvac_mode", (("hvac_mode", "off"),)))
            recovery = ClimateRecovery(
                baseline, reason, receipt or bool(is_off and pending.receipt),
                pending.since if is_off else None, pending.command if pending else None)
            self.recoveries[entity] = recovery
        self._sync_issue(entity)

    def _clear_recovery(self, entity):
        self.pending.pop(entity, None)
        self.recoveries.pop(entity, None)
        self._sync_issue(entity)

    def recovery_status(self, now):
        # Recovery retries keep running independently. Bound the quiet period
        # by the existing activation timeout; repeated errors cannot renew it.
        self._attention_started = {entity: stamp for entity, stamp in self._attention_started.items()
                                   if entity in self.device_issues}
        devices = {}
        for entity, reason in self.device_issues.items():
            state = self._states.get(entity, {})
            block = self.capability_blocks.get(entity)
            devices[entity] = {
                "reason": reason, "state": state.get("state", "missing"),
                "notification_disposition": (
                    "recovering" if entity in self.recoveries
                    and entity != self.config.heater_entity
                    and 0 <= now - self._attention_started.setdefault(entity, now)
                        < self.config.head_activation_timeout_seconds
                    else "human_required"),
                "available_modes": list(state.get("attributes", {}).get("hvac_modes") or []),
                "required_mode": self._wanted_modes.get(entity),
                "kind": ("recovery" if entity in self.recoveries
                         else block.get("kind", "capability") if block else "capability"),
            }
            pending = self.pending.get(entity)
            recovery = self.recoveries.get(entity)
            command = recovery.command if recovery and recovery.command else pending.command if pending else None
            if command:
                devices[entity]["pending_command"] = {"service": command[0], "data": dict(command[1])}
            if block:
                devices[entity]["missing_modes"] = block["missing_modes"]
                devices[entity]["previously_supported_modes"] = block.get("previously_supported_modes", [])
        pending_heads = {}
        for entity in self.head_cycles:
            pending = self.pending.get(entity)
            if pending is None or pending.activation_since is None or entity in self.recoveries:
                continue
            command = dict(pending.command[1])
            if pending.command[0] != "set_temperature" or command.get("hvac_mode") not in ("heat", "cool"):
                continue
            observed = self._states.get(entity, {})
            elapsed = max(0.0, now - pending.activation_since)
            timeout = self.config.head_activation_timeout_seconds
            pending_heads[entity] = {
                "requested_mode": command["hvac_mode"],
                "requested_target_temperature": self._finite_temperature(command.get("temperature")),
                "reported_mode": observed.get("state", "missing"),
                "reported_target_temperature": self._finite_temperature(
                    observed.get("attributes", {}).get("temperature")),
                "temperature_unit": self.unit, "elapsed_seconds": elapsed,
                "remaining_seconds": max(0.0, timeout - elapsed), "timeout_seconds": timeout,
            }
        remaining = (max(0, self.config.off_settle_seconds - (now - self.all_off_since))
                     if self.phase == "settling" and self.all_off_since is not None else None)
        return {"phase": self.phase, "waiting_devices": self.waiting_devices,
                "shared_stop": self.shared_stop_status(now),
                "settle_remaining_seconds": remaining, "devices": devices,
                "pending_head_commands": pending_heads,
                "cycle_holds": {entity: dict(hold) for entity, hold in self.cycle_holds.items()},
                "head_transition_history": self.head_transitions.snapshot(),
                "head_stop_reasons": {entity: dict(reason) for entity, reason in self.head_stop_reasons.items()}}

    def _recovery_off(self, entity, states, now):
        command = ("set_hvac_mode", (("hvac_mode", "off"),))
        recovery = self.recoveries[entity]
        observed = states.get(entity, {})
        if (recovery.off_receipt and self.ready(observed) and self.reports_off(observed)
                and self.marker(observed) != recovery.baseline):
            self._clear_recovery(entity)
            return True
        interval = min(15, self.config.poll_seconds)
        if recovery.last_attempt is not None and now - recovery.last_attempt < interval:
            return False
        recovery.last_attempt = now
        try:
            self.ensure(entity, "set_hvac_mode", {"hvac_mode": "off"}, self.reports_off,
                        states, now, force=True, fresh=True, mode_recovery=True)
            # Retries renew only the retry clock. Keep the first uncertain
            # report as evidence, including when an already-off call is a no-op.
            self.pending[entity].baseline = recovery.baseline
            recovery.off_receipt = True
            self._refresh_needed = True
            if (self.ready(observed) and self.reports_off(observed)
                    and self.marker(observed) != recovery.baseline):
                self._clear_recovery(entity)
                return True
        except HARecoveryOffVerified:
            # Retire only the heater retry. The independent recovery evidence
            # is never a receipt for a command we did not send.
            if (entity == self.config.heater_entity and self.ready(observed)
                    and self.reports_off(observed)):
                self._clear_recovery(entity)
                return True
            return False
        except HAActivationDeferred:
            # The adapter rejected dispatch. ensure() restores/removes its
            # tentative Pending, so no new receipt or acknowledgement exists.
            return False
        except HAError as exc:
            if pending := self.pending.get(entity):
                pending.baseline = recovery.baseline
            self._issue(entity, f"{exc}; off acknowledgement required", states)
        return False

    def _climate_ensure(self, entity, service, data, matches, states, now, *, fresh=False,
                        force=False, deadline=None, auxiliary_target=None):
        try:
            before = self.pending.get(entity)
            acknowledged = self.ensure(entity, service, data, matches, states, now,
                                       fresh=fresh, force=force, deadline=deadline, auxiliary_target=auxiliary_target)
            pending = self.pending.get(entity)
            if (service == "set_hvac_mode" and data.get("hvac_mode") == "off"
                    and pending is not None and pending is not before and pending.receipt):
                self._refresh_needed = True
            return acknowledged
        except HAActivationDeferred:
            plan = self._diagnostic_plan
            if data.get("hvac_mode") == "cool" and getattr(plan, "reserve_split_ticket", None):
                self._revoke_reserve_cooling(plan)
            # Temporary native heartbeat uncertainty is not a device failure.
            return False
        except (CommandTimeout, HAError) as exc:
            self._issue(entity, f"{exc}; off acknowledgement required", states)
            pending = self.pending.get(entity)
            if pending and pending.command[0] == "set_hvac_mode":
                pending.fresh = True
            return False

    def _supports(self, entity, mode, states):
        self.head_transitions.observe_capabilities(entity, states.get(entity, {}))
        modes = set(states.get(entity, {}).get("attributes", {}).get("hvac_modes") or [])
        missing = sorted({"off", mode} - modes)
        if missing:
            available = ", ".join(sorted(modes)) or "none reported"
            reason = f"Requested {mode} unavailable (missing {', '.join(missing)}); available modes: {available}"
            self.capability_blocks[entity] = {
                "reason": reason, "missing_modes": missing,
                "previously_supported_modes": self.head_transitions.lost_modes(entity, missing),
            }
            self._sync_issue(entity)
            return False
        self.capability_blocks.pop(entity, None)
        self._sync_issue(entity)
        return True

    def off(self, entity, states, now, *, preserve_capability=False):
        if entity == self.config.heater_entity and (self.config.auxiliary_disabled or manual_auxiliary(self.config, states)):
            return False  # Manual ownership is not an Off acknowledgement.
        if entity == self.config.heater_entity:
            if self._auxiliary_startup is not None:
                if self._auxiliary_startup.since is not None:
                    # Target programming is a possible activation even after
                    # its ACK was consumed and no Heat request was dispatched.
                    self._issue(entity, "Auxiliary startup stopped before acknowledgement", states,
                                baseline=self.marker(states.get(entity, {})))
            self._auxiliary_startup = None
        observed = states.get(entity, {})
        if not preserve_capability:
            self.capability_blocks.pop(entity, None)
            self._sync_issue(entity)
        if not self.available(observed):
            self._issue(entity, "Entity unavailable; off acknowledgement required", states)
        elif not self.ready(observed):
            self._issue(entity, "Climate metadata incomplete; off acknowledgement required", states)
        if entity in self.recoveries:
            return self._recovery_off(entity, states, now)
        pending = self.pending.get(entity)
        command = ("set_hvac_mode", (("hvac_mode", "off"),))
        if pending and pending.command != command:
            self._issue(entity, "Previous activation must be reconciled; off acknowledgement required", states)
            return self._recovery_off(entity, states, now)
        # An available off device with unsupported heat/cool needs no fresh
        # report unless an actual earlier activation remains uncertain.
        return self._climate_ensure(
            entity, "set_hvac_mode", {"hvac_mode": "off"}, self.reports_off, states, now,
            fresh=bool(pending and pending.command != command))

    def target(self, entity: str, fahrenheit: float, states: dict, heater: bool = False,
               *, mode: str | None = None) -> float:
        attrs = states.get(entity, {}).get("attributes", {})
        floor = (self.config.head_cool_min_f.get(entity)
                 if not heater and mode == "cool" and entity in self.head_cycles else None)
        try:
            result = (head_native_target(self.config, entity, mode, fahrenheit, attrs, self.unit)
                      if not heater and entity in self.head_cycles
                      else native_target(fahrenheit, attrs, self.unit))
            if heater and not float(attrs["min_temp"]) <= from_f(fahrenheit, self.unit) <= float(attrs["max_temp"]):
                raise ControlFault("Configured high heater setpoint is outside its supported range")
            return result
        except (KeyError, ValueError, TypeError, OverflowError) as exc:
            if floor is not None:
                raise ControlFault(f"Cooling minimum {floor:g}°F cannot be applied to {entity}: {exc}") from None
            if not heater and uses_whole_fahrenheit(self.config, entity, self.unit):
                raise ControlFault(f"Whole-Fahrenheit target cannot be applied to {entity}: {exc}") from None
            raise ControlFault(f"Missing/invalid climate temperature range: {entity}") from None

    def _command_timeout_message(self, entity, service, data, observed):
        message = f"Command acknowledgement timed out: {entity}"
        if not entity.startswith("climate."):
            return message
        attrs = observed.get("attributes", {})
        wanted = self._finite_temperature(data.get("temperature"))
        actual = self._finite_temperature(attrs.get("temperature"))
        desired = f"{wanted:g}{self.unit}" if wanted is not None else "unchanged"
        reported = f"{actual:g}{self.unit}" if actual is not None else "unknown"
        message += (f"; requested service={service} mode={data.get('hvac_mode')} target={desired}"
                    f"; reported mode={observed.get('state')} target={reported}")
        stamp = observed.get("last_reported") or observed.get("last_updated")
        if stamp:
            message += f"; last report={stamp}"
            try:
                instant = datetime.fromisoformat(str(stamp).replace("Z", "+00:00"))
                if instant.utcoffset() is not None:
                    age = (datetime.now(timezone.utc) - instant).total_seconds()
                    message += f" ({age:.0f}s ago)"
            except (TypeError, ValueError, OverflowError):
                pass
        else:
            message += "; last report=unknown"
        return message

    @staticmethod
    def _finite_temperature(value):
        try:
            number = float(value)
            return number if not isinstance(value, bool) and math.isfinite(number) else None
        except (TypeError, ValueError, OverflowError):
            return None

    def _record_head_stop(self, entity, kind, reason, states, requested_mode, requested_target=None,
                          *, controller_off_requested=False):
        observed = states.get(entity, {})
        attrs = observed.get("attributes", {})
        reported = observed.get("last_reported") or observed.get("last_updated")
        self.head_stop_reasons[entity] = {
            "kind": kind, "reason": reason, "requested_mode": requested_mode,
            "controller_off_requested": controller_off_requested,
            "requested_target_temperature": self._finite_temperature(requested_target),
            "observed_mode": observed.get("state"),
            "observed_target_temperature": self._finite_temperature(attrs.get("temperature")),
            "observed_current_temperature": self._finite_temperature(attrs.get("current_temperature")),
            "temperature_unit": self.unit,
            "recorded_at": datetime.now(timezone.utc).isoformat(),
            "reported_at": str(reported) if reported is not None else None,
        }

    def _record_controller_head_stop(self, entity, states, *, reason=None, kind=None, previous_pending=None):
        if entity not in self.head_cycles:
            return
        plan = self._diagnostic_plan
        key = next(key for key, candidate in self.config.heads.items() if candidate == entity)
        requested_mode = plan.mode if plan and key in plan.head_targets_f else "off"
        previous = self.head_stop_reasons.get(entity, {})
        requested_target = self.head_cycles[entity].target_native
        if requested_target is None:
            requested_target = previous.get("requested_target_temperature")
        command = previous_pending.command if previous_pending else None
        recovery = self.recoveries.get(entity)
        if (not command or command[0] != "set_temperature") and recovery and recovery.command:
            command = recovery.command
        previous_command = dict(command[1]) if command else {}
        if command and command[0] == "set_temperature":
            requested_mode = previous_command.get("hvac_mode", requested_mode)
            requested_target = previous_command.get("temperature", requested_target)
        elif entity in self._acknowledged_head_modes:
            requested_mode = self._acknowledged_head_modes[entity]
        elif previous.get("requested_mode") in ("heat", "cool"):
            requested_mode = previous["requested_mode"]
        if reason is None:
            inhibition = plan.inhibited_heads.get(key) if plan else None
            constraint = (getattr(plan, "head_constraints", {}).get(key, {}).get(requested_mode)
                          if plan else None)
            if inhibition:
                kind, reason = "safety", f"Off requested: {inhibition}"
            elif (states.get(entity, {}).get("integration_repair") or {}).get("held"):
                kind, reason = "integration_repair", "Off requested for coordinated owning-integration repair"
            elif entity in self.recoveries:
                kind, reason = "recovery", f"Off requested to reconcile device state: {self.recoveries[entity].reason}"
            elif entity in self.capability_blocks:
                block = self.capability_blocks[entity]
                kind, reason = block.get("kind", "capability"), f"Off requested: {block['reason']}"
            elif (constraint and constraint.get("reason")
                  and (not self._shared_stop_context or self._shared_stop_context[0] == "no_demand")):
                kind, reason = constraint.get("kind", "constraint"), f"Off requested: {constraint['reason']}"
            elif self._shared_stop_context:
                kind, reason = self._shared_stop_context
            else:
                kind, reason = "no_demand", "Off requested: room no longer needs the shared heat-pump call"
        self._off_requested_since_activation.add(entity)
        self._record_head_stop(entity, kind or "controller", reason, states, requested_mode, requested_target,
                               controller_off_requested=True)

    def _observe_head_stops(self, plan, states):
        """Retain unexplained off observations without attributing their cause."""
        for key, entity in self.config.heads.items():
            observed = states.get(entity, {})
            mode = observed.get("state") if self.ready(observed) else None
            previous = self._observed_head_modes.get(entity)
            requested = plan.mode if key in plan.head_targets_f else "off"
            self.head_transitions.report(entity, observed, requested)
            repairing = (observed.get("integration_repair") or {}).get("held")
            if (repairing and previous in ("heat", "cool") and self.reports_off(observed)
                    and entity not in self._off_requested_since_activation):
                self._record_head_stop(entity, "integration_repair",
                    "Off observed during coordinated owning-integration repair",
                    states, previous, self.head_cycles[entity].target_native)
                self._off_requested_since_activation.add(entity)
            if (previous in ("heat", "cool") and self.reports_off(observed)
                    and requested == previous
                    and self._acknowledged_head_modes.get(entity) == previous
                    and entity not in self.pending and entity not in self.recoveries
                    and entity not in self._off_requested_since_activation):
                self._record_head_stop(entity, "reported_off",
                    f"Head reported off while {previous} was still requested",
                    states, requested, self.head_cycles[entity].target_native)
            self._observed_head_modes[entity] = mode

    def _observe_head_cycles(self, states, now):
        """Timers follow acknowledged head modes, never requested activations."""
        for entity, cycle in self.head_cycles.items():
            observed = states.get(entity, {})
            if (observed.get("integration_repair") or {}).get("held"):
                self.head_cycles[entity] = HeadCycle()
                continue
            if not self.ready(observed) or entity in self.recoveries:
                self.head_cycles[entity] = HeadCycle()
                continue
            pending = self.pending.get(entity)
            if self.reports_off(observed) and pending is None:
                if cycle.mode != "off" or cycle.off_since is None:
                    self.head_cycles[entity] = HeadCycle(mode="off", off_since=now)
                continue
            # A stale off report during activation, or an off still awaiting
            # acknowledgement, cannot establish a new off interval.
            cycle.off_since = None
            if observed.get("state") != cycle.mode:
                cycle.mode, cycle.run_since = None, None
                cycle.target_f, cycle.call_target_f, cycle.target_native = None, None, None
                cycle.profile_signature = None

    def _acknowledge_head_run(self, entity, mode, target_f, call_target, native_value, now):
        cycle = self.head_cycles.get(entity)
        if cycle is None:
            return
        if cycle.mode != mode or cycle.run_since is None:
            cycle.mode, cycle.run_since = mode, now
            cycle.fan_handled = False
            self._off_requested_since_activation.discard(entity)
        self._acknowledged_head_modes[entity] = mode
        cycle.off_since = None
        cycle.target_f, cycle.call_target_f, cycle.target_native = target_f, call_target, native_value
        cycle.profile_signature = self._cycle_profiles.get(entity)

    def _head_profile_signature(self, key, plan):
        names = sorted(name for name, room in self.config.zones.items() if room.head == key)
        if not names or any(name not in plan.room_targets for name in names):
            return None
        return tuple((name, tuple(plan.room_targets[name].get(field) for field in
                                 ("low_f", "high_f", "target_f", "comfort_enabled", "protection_only")),
                      name in getattr(plan, "protection_context", {}).get("confirmed_open_rooms", ()),
                      tuple(sorted(mode for mode, detail in getattr(plan, "protection_context", {}).get("window_effects", {}).get(name, {}).items()
                                   if detail.get("active"))),
                      limits(self.config, getattr(plan, "protection_context", None)))
                     for name in names)

    def _can_retain_head(self, key, entity, plan, states):
        cycle = self.head_cycles[entity]
        observed = states.get(entity, {})
        if (key in getattr(plan, "inhibited_heads", {})
                or (observed.get("integration_repair") or {}).get("held")
                or getattr(plan, "head_constraints", {}).get(key, {}).get(self.direction)
                or entity in self.pending or entity in self.recoveries
                or entity in self.capability_blocks
                or not self.ready(observed) or observed.get("state") != self.direction
                or cycle.mode != self.direction or cycle.run_since is None
                or cycle.target_f is None or cycle.call_target_f is None or cycle.profile_signature is None
                or cycle.profile_signature != self._head_profile_signature(key, plan)):
            return False
        modes = set(observed.get("attributes", {}).get("hvac_modes") or ())
        if not {"off", self.direction} <= modes:
            return False
        action = observed.get("attributes", {}).get("hvac_action")
        if action == ("heating" if self.direction == "cool" else "cooling"):
            return False
        try:
            target = float(observed.get("attributes", {}).get("temperature"))
            if not math.isfinite(target) or abs(target - cycle.target_native) >= .05:
                return False
        except (TypeError, ValueError):
            return False
        names = [name for name, room in self.config.zones.items() if room.head == key]
        comfort_enabled = False
        for name in names:
            reading, comfort = plan.rooms.get(name), plan.room_targets.get(name)
            if not reading or not comfort:
                return False
            comfort_enabled = comfort_enabled or comfort.get("comfort_enabled") is True
            try:
                low, high = float(reading["low"]), float(reading["high"])
                lower, upper = float(comfort["low_f"]), float(comfort["high_f"])
                temperature = float(reading["temperature"])
                if not all(math.isfinite(value) for value in
                           (low, high, lower, upper, temperature)):
                    return False
                # Legacy direct calls retain their conservative minimum-run veto.
                if not self.config.guard_comfort_edges(self.direction):
                    if self.direction == "cool" and temperature <= lower:
                        return False
                    if self.direction == "heat" and temperature >= upper:
                        return False
            except (KeyError, TypeError, ValueError):
                return False
        try:
            if head_constraint(
                    self.config, key, self.direction, plan.rooms, plan.room_targets,
                    protection=getattr(plan, "head_protections", {}).get(key),
                    context=getattr(plan, "protection_context", None)):
                return False
        except (KeyError, TypeError, ValueError, OverflowError):
            return False
        return bool(names) and comfort_enabled

    def _retain_minimum_runs(self, plan, states, now):
        minimum = self.config.head_minimum_run_seconds
        if (getattr(plan, "reserve_split_stop_shared", False)
                or (getattr(plan, "reserve_split_stop_cooling", False) and self.direction == "cool")
                or minimum <= 0 or self.phase != "running" or self.direction not in ("heat", "cool")
                or plan.mode not in ("off", self.direction)):
            return
        incompatible = any(self.available(states.get(entity, {}))
                           and states[entity]["state"] not in ("off", self.direction)
                           for entity in self.config.heads.values())
        if incompatible:
            return
        for key, entity in self.config.heads.items():
            cycle = self.head_cycles[entity]
            if key in plan.head_targets_f or not self._can_retain_head(key, entity, plan, states):
                continue
            remaining = minimum - (now - cycle.run_since)
            if remaining <= 0:
                continue
            plan.mode = self.direction
            plan.head_targets_f[key] = cycle.target_f
            plan.head_call_targets_f[key] = cycle.call_target_f
            if self.config.head_protection_call_offset_f is not None and key not in plan.head_protections:
                plan.head_call_targets_f[key] = call_target_f(
                    self.config, entity, self.direction, cycle.target_f, states, self.unit)
            self.cycle_holds[entity] = {
                "kind": "minimum_run", "remaining_seconds": remaining,
                "reason": "Finishing minimum heat-pump run",
            }

    def _head_off_guard(self, entity, states, now):
        """Return True while this head must remain off; other heads can run."""
        minimum = self.config.head_minimum_off_seconds
        if minimum <= 0 or entity not in self.head_cycles:
            return False
        required = max(minimum, self.config.off_settle_seconds)
        pending = self.pending.get(entity)
        off_command = ("set_hvac_mode", (("hvac_mode", "off"),))
        if pending and pending.command == off_command:
            self.off(entity, states, now)
            if entity in self.pending or entity in self.recoveries:
                self.cycle_holds[entity] = {
                    "kind": "minimum_off", "remaining_seconds": required,
                    "reason": "Waiting for heat-pump off acknowledgement before timing idle",
                }
                return True
            self._observe_head_cycles(states, now)
        # An activation already sent must keep its normal acknowledgement and
        # timeout path. Do not turn its stale off report into a new idle timer.
        if entity in self.pending:
            return False
        observed = states.get(entity, {})
        if self.ready(observed) and observed.get("state") == "off" and not self.reports_off(observed):
            self.off(entity, states, now)
            self.cycle_holds[entity] = {
                "kind": "minimum_off", "remaining_seconds": required,
                "reason": "Waiting for heat-pump off acknowledgement before timing idle",
            }
            return True
        if not self.ready(observed) or not self.reports_off(observed):
            return False
        self._observe_head_cycles(states, now)
        since = self.head_cycles[entity].off_since
        remaining = required if since is None else required - (now - since)
        if remaining <= 0:
            return False
        self.cycle_holds[entity] = {
            "kind": "minimum_off", "remaining_seconds": remaining,
            "reason": "Waiting for minimum heat-pump off time",
        }
        return True

    def climate(self, entity, mode, target_f, states, now, heater=False, *, comfort_target_f=None):
        if entity == self.config.heater_entity and (self.config.auxiliary_disabled or manual_auxiliary(self.config, states)):
            return
        state = states.get(entity, {})
        if heater and mode == "heat" and self._auxiliary_failure is not None:
            self.off(entity, states, now, preserve_capability=True)
            self._publish_auxiliary_failure(entity)
            return
        if entity in self.head_cycles and (state.get("integration_repair") or {}).get("held"):
            return
        if not self.available(state):
            self._issue(entity, "Entity unavailable; off acknowledgement required", states)
        elif not self.ready(state):
            self._issue(entity, "Climate metadata incomplete; off acknowledgement required", states)
        if entity in self.recoveries and not self._recovery_off(entity, states, now):
            return
        if not self._supports(entity, mode, states):
            self.off(entity, states, now, preserve_capability=True)
            return
        floor_configured = (not heater and mode == "cool" and entity in self.head_cycles
                            and entity in self.config.head_cool_min_f)
        target_constraint = floor_configured or (
            not heater and uses_whole_fahrenheit(self.config, entity, self.unit))
        if not heater and not target_constraint and self._head_off_guard(entity, states, now):
            return
        selected = None
        try:
            provider = getattr(self.ha, "auxiliary_target", None)
            if heater and mode == "heat" and callable(provider):
                selected = provider(target_f)
                target = selected.command
            else:
                target = self.target(entity, target_f, states, heater, mode=mode)
                if heater and mode == "heat":
                    selected = AuxiliaryTarget(target, target)
        except HAError as exc:
            if self._auxiliary_startup is not None:
                self._fail_auxiliary_startup(entity, str(exc), states, now)
            else:
                self.capability_blocks[entity] = {
                    "kind": "capability", "missing_modes": [], "reason": str(exc)}
                self._sync_issue(entity)
                self.off(entity, states, now, preserve_capability=True)
            return
        except ControlFault as exc:
            if not target_constraint:
                raise
            # This is a configuration/metadata constraint, not a failed
            # device command. Keep the issue local and exclude automatic reload.
            self.capability_blocks[entity] = {
                "kind": "configuration", "reason": str(exc), "missing_modes": [],
            }
            self._sync_issue(entity)
            self.off(entity, states, now, preserve_capability=True)
            return
        if target_constraint and self._head_off_guard(entity, states, now):
            return
        if heater and mode == "heat" and not self._auxiliary_native_trusted(state):
            if self._auxiliary_startup is not None and self._auxiliary_startup.since is not None:
                self._fail_auxiliary_startup(entity, "Auxiliary native feedback became untrusted", states, now)
            else:
                self.capability_blocks[entity] = {
                    "kind": "capability", "missing_modes": [],
                    "reason": "Auxiliary activation awaits trusted native feedback",
                }
                self._sync_issue(entity)
            return

        def matches(observed):
            try:
                return observed.get("state") == mode and (selected.matches(observed) if selected else
                    abs(float(observed.get("attributes", {}).get("temperature")) - target) < .05)
            except (ValueError, TypeError):
                return False

        if heater and mode == "heat" and (self._auxiliary_startup is not None
                                          or state.get("state") != "heat"):
            acknowledged = self._start_auxiliary_heat(entity, selected, matches, states, now)
        else:
            acknowledged = self._climate_ensure(
                entity, "set_temperature", {"hvac_mode": mode, "temperature": target}, matches, states, now,
                auxiliary_target=selected if selected and selected.contract else None)
        if acknowledged:
            comfort = target_f if comfort_target_f is None else comfort_target_f
            self._acknowledge_head_run(entity, mode, comfort, to_f(target, self.unit), target, now)

    def _managed_heads(self, states):
        scope = read_scope(self.config, states)
        return tuple(entity for entity in self.config.heads.values() if entity not in scope)

    def begin_stop(self, states, now, *, reason="Shared-system all-off reconciliation", kind="reconciliation"):
        self._shared_stop_context = (kind, reason)
        self.cycle_holds.clear()
        self.phase, self.direction, self.all_off_since = "stopping", None, None
        self.stop_started = now
        self.shared_stops = {}
        for entity in self._managed_heads(states):
            self._shared_off(entity, states, now)

    def shared_stop_status(self, now):
        return {entity: {
            "attempts": stop.attempts, "maximum_initial_attempts": 3,
            "failed": stop.failed, "confirmed": stop.confirmed,
            "remaining_seconds": max(0, 45 - (now - stop.since)) if not stop.confirmed else 0,
            "next_attempt_in_seconds": (max(0, (stop.last_attempt if stop.last_attempt is not None else stop.since - 15) + 15 - now)
                                         if stop.attempts < 3 and not stop.failed and not stop.confirmed else None),
            "reason": (f"Off unconfirmed after {stop.attempts} attempts within 45 seconds; changeover blocked; cleanup continues"
                       if stop.failed and not stop.confirmed else
                       "Off confirmed" if stop.confirmed else "Waiting for shared-head Off confirmation"),
        } for entity, stop in self.shared_stops.items()}

    def _replacement_off_report_fresh(self, entity, observed):
        request = self._replacement_startup_off_requests.get(entity)
        if request is None:
            return True
        attrs = observed.get("attributes", {})
        if attrs.get("assumed_state") or attrs.get("restored"):
            return False
        try:
            report = datetime.fromisoformat(observed["last_reported"])
            instant = datetime.now(timezone.utc).timestamp()
            return (report.tzinfo is not None and 0 <= instant - report.timestamp() <= 180
                    and report.timestamp() > request[2])
        except (KeyError, TypeError, ValueError, OverflowError):
            return False

    def _shared_off(self, entity, states, now):
        """Three initial Off attempts at 0/15/30, failure at 45 seconds.

        The failure deadline does not abandon an unsafe outstanding device.
        Subsequent cleanup remains separate and starts after the failure alert.
        """
        observed = states.get(entity, {})
        stop = self.shared_stops.get(entity)
        if entity in self._replacement_startup_checks:
            if (self.ready(observed) and self.reports_off(observed)
                    and entity not in self.pending and entity not in self.recoveries
                    and self.ha.replacement_startup_off(entity)):
                return True
            self._replacement_startup_checks.discard(entity)
            self._replacement_startup_off_requests[entity] = (
                self.marker(observed), False, datetime.now(timezone.utc).timestamp())
        if stop is None and entity in self._replacement_startup_off_requests:
            baseline, receipt, _ = self._replacement_startup_off_requests[entity]
            stop = self.shared_stops[entity] = SharedStop(now, baseline, receipt=receipt)
        if stop is not None and stop.confirmed:
            if (self.ready(observed) and self.reports_off(observed)
                    and self._replacement_off_report_fresh(entity, observed)
                    and entity not in self.pending and entity not in self.recoveries):
                return True
            stop = self.shared_stops[entity] = SharedStop(now, self.marker(observed))
        if stop is None:
            if (self.ready(observed) and self.reports_off(observed)
                    and entity not in self.pending and entity not in self.recoveries):
                return True
            pending = self.pending.get(entity)
            recovery = self.recoveries.get(entity)
            baseline = recovery.baseline if recovery else pending.baseline if pending else self.marker(observed)
            stop = self.shared_stops[entity] = SharedStop(now, baseline)
        if (stop.receipt and self.ready(observed) and self.reports_off(observed)
                and self._replacement_off_report_fresh(entity, observed)
                and self.marker(observed) != stop.baseline):
            stop.confirmed = True
            self._clear_recovery(entity)
            return True
        if not self.ready(observed) and not stop.failed:
            reason = ("Entity unavailable; shared-head Off acknowledgement required"
                      if not self.available(observed) else
                      "Climate metadata incomplete; shared-head Off acknowledgement required")
            self._issue(entity, reason, states, baseline=stop.baseline, receipt=stop.receipt)
        if now - stop.since >= 45:
            if not stop.failed:
                stop.failed = True
                self._issue(entity, f"Off unconfirmed after {stop.attempts} attempts within 45 seconds; changeover blocked", states,
                            baseline=stop.baseline, receipt=stop.receipt)
                self.recoveries[entity].last_attempt = now
                self.head_transitions.record(entity, "off_confirmation_failed", observed,
                    reason=f"Off was not confirmed within 45 seconds ({stop.attempts} attempts)")
            else:
                recovered = self._recovery_off(entity, states, now)
                stop.confirmed = recovered and self._replacement_off_report_fresh(entity, observed)
                if recovered and not stop.confirmed:
                    self._issue(entity, "Replacement head Off feedback is not fresh native evidence", states)
                    self.recoveries[entity].last_attempt = now
                    return False
                return recovered
            return False
        if (stop.attempts >= 3 or now < stop.since
                or (stop.last_attempt is not None and now - stop.last_attempt < 15)):
            return False
        stop.attempts += 1
        stop.last_attempt = now
        try:
            self.ensure(entity, "set_hvac_mode", {"hvac_mode": "off"}, self.reports_off,
                        states, now, force=True, fresh=True)
            stop.receipt = True
            self.pending[entity].baseline = stop.baseline
            self._refresh_needed = True
        except HAActivationDeferred:
            # A deferred request did not reach the device. Retain the bounded
            # initial window rather than silently extending it.
            return False
        except HAError as exc:
            self._issue(entity, f"{exc}; shared-head Off confirmation required", states,
                        baseline=stop.baseline, receipt=stop.receipt)
        return False

    def auxiliary(self, plan: Plan, states: dict, now: float):
        """One owner selects heat, fan-only, or off for the same physical heater."""
        entity = self.config.heater_entity
        if entity is None or self.config.auxiliary_disabled:
            return
        if manual_auxiliary(self.config, states):
            return
        if plan.heater_on and plan.auxiliary_fan_only:
            raise ControlFault("The auxiliary heater cannot request heat and fan-only together")
        if not plan.heater_on:
            self._consume_auxiliary_heat_ack(entity, states, now)
            if (self._auxiliary_startup is not None
                    and self._auxiliary_startup.since is not None):
                self._issue(entity, "Auxiliary startup cancelled; Off acknowledgement required", states,
                            baseline=self.marker(states.get(entity, {})))
            self._auxiliary_startup = None
        if self._auxiliary_failure is not None:
            jobs_clear = self._auxiliary_jobs_clear(entity)
            if not jobs_clear:
                self._auxiliary_failure.waited_for_jobs = True
            elif self._auxiliary_failure.waited_for_jobs:
                # An Off report from before a late positive completion cannot
                # establish safe rearm. Reconcile again after jobs drain.
                self._auxiliary_failure.waited_for_jobs = False
                recovery = self.recoveries.get(entity)
                if recovery is not None:
                    recovery.baseline = self.marker(states.get(entity, {}))
                    recovery.off_receipt = False
                    recovery.last_attempt = None
                self._issue(entity, "Auxiliary command cleanup requires a new Off acknowledgement", states,
                            baseline=self.marker(states.get(entity, {})))
            stopped = self.off(entity, states, now, preserve_capability=True)
            observed = states.get(entity, {})
            attrs = observed.get("attributes", {})
            if (not plan.heater_on and stopped and entity not in self.pending
                    and entity not in self.recoveries and self.reports_off(observed)
                    and not attrs.get("restored") and not attrs.get("assumed_state")
                    and self._auxiliary_report_after(observed, self._auxiliary_failure.baseline)
                    and self._auxiliary_jobs_clear(entity)):
                self._remember_auxiliary_failure(None)
                self.capability_blocks.pop(entity, None)
                self._sync_issue(entity)
            else:
                self._publish_auxiliary_failure(entity)
                return
        if not self.available(states.get(entity, {})):
            self._issue(entity, "Entity unavailable; off acknowledgement required", states)
        elif not self.ready(states.get(entity, {})):
            self._issue(entity, "Climate metadata incomplete; off acknowledgement required", states)
        if entity in self.recoveries and not self._recovery_off(entity, states, now):
            return
        native = states.get(entity, {})
        if soc_grace_observed(native) or plan.auxiliary_policy.get("soc_grace_retaining") is True:
            if soc_grace_continuation(self.ha, self.config, plan, states):
                self._consume_auxiliary_heat_ack(entity, states, now)
                if (self._auxiliary_startup is None and entity not in self.pending
                        and self._auxiliary_jobs_clear(entity)):
                    # The refresh path can call auxiliary twice on one plan,
                    # so prove continuation against this snapshot every time.
                    return
            self.off(entity, states, now)
        elif plan.heater_on:
            self.climate(entity, "heat", self.config.heater_high_setpoint_f, states, now, heater=True)
        elif plan.auxiliary_fan_only:
            state = states.get(entity, {})
            if not self._supports(entity, "fan_only", states):
                self.off(entity, states, now, preserve_capability=True)
                return
            pending = self.pending.get(entity)
            fan_command = ("set_hvac_mode", (("hvac_mode", "fan_only"),))
            # Supersede even an unacknowledged heat command whose old snapshot still
            # says off. Confirm off on a subsequent poll before enabling fan-only.
            if state.get("state") not in ("off", "fan_only") or (pending and pending.command != fan_command):
                self.off(entity, states, now)
                return
            self._climate_ensure(entity, "set_hvac_mode", {"hvac_mode": "fan_only"},
                        lambda s: s.get("state") == "fan_only" and s.get("attributes", {}).get("hvac_action") != "heating",
                        states, now)
        else:
            self.off(entity, states, now)

    def _auxiliary_jobs_clear(self, entity):
        jobs = getattr(self.ha, "service_jobs", None)
        uncertain = getattr(self.ha, "uncertain_service_jobs", None)
        if not callable(jobs) or not callable(uncertain):
            return False
        try:
            return not jobs({entity}) and not uncertain({entity})
        except Exception:
            return False

    def _remember_auxiliary_failure(self, failure):
        if failure is not None and not self._auxiliary_jobs_clear(self.config.heater_entity):
            failure.waited_for_jobs = True
        self._auxiliary_failure = failure
        self.ha.auxiliary_startup_failure = failure

    _auxiliary_native_trusted = staticmethod(trusted_auxiliary_state)

    @staticmethod
    def _auxiliary_report_after(observed, baseline):
        try:
            raw = observed.get("last_reported") or observed.get("last_updated")
            reported = datetime.fromisoformat(raw.replace("Z", "+00:00"))
            if reported.tzinfo is None or not math.isfinite(reported.timestamp()):
                return False
            previous = (baseline[4] or baseline[5]) if baseline else None
            if previous is None:
                return True
            earlier = datetime.fromisoformat(previous.replace("Z", "+00:00"))
            return earlier.tzinfo is not None and reported > earlier
        except (AttributeError, TypeError, ValueError, OverflowError, IndexError):
            return False

    def _trusted_auxiliary_feedback(self, entity, observed):
        if not self._auxiliary_native_trusted(observed):
            return False
        pending = self.pending.get(entity)
        return self._auxiliary_report_after(observed, pending.baseline if pending else None)

    def _consume_auxiliary_heat_ack(self, entity, states, now):
        """Observe a completed stage before stopping; never dispatch Heat here."""
        startup, pending = self._auxiliary_startup, self.pending.get(entity)
        observed = states.get(entity, {})
        if (startup is None or startup.phase != "heat" or startup.since is None
                or not startup.since <= now < startup.since + self.config.command_timeout_seconds
                or pending is None or not pending.receipt
                or pending.command != ("set_hvac_mode", (("hvac_mode", "heat"),))
                or not self._auxiliary_jobs_clear(entity)
                or not self._trusted_auxiliary_feedback(entity, observed)):
            return
        try:
            selected = startup.target
            if selected.contract:
                cached = getattr(self.ha, "cached_auxiliary_target", None)
                current = cached(observed) if callable(cached) else None
                if current is None or current != selected:
                    return
                selected = current
            matched = observed.get("state") == "heat" and selected.matches(observed)
        except (TypeError, ValueError, HAError):
            matched = False
        if matched:
            self.pending.pop(entity, None)
            self._auxiliary_startup = None

    def _publish_auxiliary_failure(self, entity):
        self.capability_blocks[entity] = {
            "kind": "auxiliary_startup", "missing_modes": [],
            "reason": (f"{self._auxiliary_failure.reason}; auxiliary startup held until a non-heat "
                       "request, confirmed Off and actual command cleanup. Controller toggles alone do not reset it"),
        }
        self._sync_issue(entity)

    def _fail_auxiliary_startup(self, entity, reason, states, now):
        pending = self.pending.get(entity)
        if self._auxiliary_failure is None:
            baseline = pending.baseline if pending else self.marker(states.get(entity, {}))
            self._remember_auxiliary_failure(AuxiliaryFailure(reason, baseline))
        self._auxiliary_startup = None
        self._publish_auxiliary_failure(entity)
        self._issue(entity, reason, states)
        self._recovery_off(entity, states, now)
        return False

    def _start_auxiliary_heat(self, entity, target, matches, states, now):
        """Program the safe target, then explicitly supply Heat/fan power once."""
        if not callable(getattr(self.ha, "service_before", None)):
            self.capability_blocks[entity] = {
                "kind": "capability", "missing_modes": [],
                "reason": "Auxiliary startup requires an adapter with bounded activation dispatch",
            }
            self._sync_issue(entity)
            return False
        startup = self._auxiliary_startup
        if startup is None:
            if not self._auxiliary_jobs_clear(entity):
                self.capability_blocks[entity] = {
                    "kind": "capability", "missing_modes": [],
                    "reason": "Auxiliary startup awaits verified cleanup of prior device commands",
                }
                self._sync_issue(entity)
                return False
            startup = self._auxiliary_startup = AuxiliaryStartup(target)
            pending = self.pending.get(entity)
            if pending and pending.command[0] == "set_temperature":
                startup.since, startup.target_requested = pending.since, True
                pending.fresh = True
        if startup.target != target:
            return self._fail_auxiliary_startup(
                entity, "Auxiliary target changed during startup", states, now)
        since = now if startup.since is None else startup.since
        deadline = since + self.config.command_timeout_seconds
        if now < since or now >= deadline:
            return self._fail_auxiliary_startup(
                entity, "Auxiliary activation acknowledgement timed out", states, now)
        if startup.phase == "target":
            def target_matches(observed):
                try:
                    raw = observed.get("attributes", {}).get("temperature")
                    return (self._trusted_auxiliary_feedback(entity, observed)
                            and not isinstance(raw, bool) and math.isfinite(float(raw))
                            and target.matches(observed))
                except (ValueError, TypeError):
                    return False
            acknowledged = self._climate_ensure(entity, "set_temperature",
                {"hvac_mode": "heat", "temperature": target.command}, target_matches, states, now,
                force=not startup.target_requested, fresh=True, deadline=deadline,
                auxiliary_target=target if target.contract else None)
            pending = self.pending.get(entity)
            if pending and pending.receipt:
                startup.target_requested = True
                if startup.since is None:
                    startup.since = pending.since
            if entity in self.recoveries:
                return self._fail_auxiliary_startup(
                    entity, self.recoveries[entity].reason, states, now)
            if not acknowledged:
                return False
            startup.phase = "heat"
        def heat_matches(observed):
            return self._trusted_auxiliary_feedback(entity, observed) and matches(observed)
        acknowledged = self._climate_ensure(entity, "set_hvac_mode", {"hvac_mode": "heat"},
            heat_matches, states, now, force=not startup.heat_requested, fresh=True, deadline=deadline,
            auxiliary_target=target if target.contract else None)
        pending = self.pending.get(entity)
        if pending and pending.receipt:
            startup.heat_requested = True
        if entity in self.recoveries:
            return self._fail_auxiliary_startup(
                entity, self.recoveries[entity].reason, states, now)
        if acknowledged:
            self._auxiliary_startup = None
        return acknowledged

    def fan(self, entity, percentage, plan, states, now, *, minimum_percentage=0):
        """Circulation is optional: retain a visible issue and retry one fan."""
        failure = self.fan_failures.get(entity)
        command = None
        acknowledged = None
        try:
            state = states.get(entity, {})
            attrs = state.get("attributes", {})
            if percentage and state.get("state") not in ("on", "off"):
                raise ControlFault("Fan unavailable")
            if percentage:
                if not isinstance(attrs.get("supported_features"), int) or not attrs["supported_features"] & 1:
                    raise ControlFault("Fan lacks percentage control")
                try:
                    step = float(attrs.get("percentage_step", 1))
                    if not math.isfinite(step) or not 0 < step <= 100:
                        raise ValueError
                except (ValueError, TypeError, OverflowError):
                    raise ControlFault("Invalid fan percentage step") from None
                # HA's ordered/ranged speed converters use floored integer
                # percentages. E.g. a 3-speed fan's middle speed is 66, not 67.
                rung = max(1, round(percentage / step))
                if minimum_percentage:
                    # HA reports integer percentages; choose a supported rung
                    # whose floored value still meets the configured minimum.
                    rung = max(rung, math.ceil((math.ceil(minimum_percentage) - 1e-7) / step))
                target = min(100, max(1, math.floor(rung * step + 1e-7)))
                tolerance = min(1.0, step / 2)
                # Dyson integrations treat set_percentage as speed-only.
                # Request power explicitly when supported; speed-only fans
                # retain their set_percentage activation contract.
                service = "turn_on" if attrs["supported_features"] & 32 else "set_percentage"
                data = {"percentage": target}

                def matches(observed):
                    value = observed.get("attributes", {}).get("percentage")
                    return (observed.get("state") == "on"
                            and isinstance(value, (int, float)) and not isinstance(value, bool)
                            and math.isfinite(value) and value >= minimum_percentage
                            and abs(value - target) <= tolerance)
            else:
                service, data = "turn_off", {}
                def matches(observed):
                    return observed.get("state") == "off"

            command = (service, tuple(sorted(data.items())))
            acknowledged = False
            pending = self.pending.get(entity)
            # Supersede even a timed-out activation whose old snapshot says off.
            urgent_off = bool(failure and failure.command != command and (
                service == "turn_off" or (failure.command is not None and percentage
                < dict(failure.command[1]).get("percentage", 0))))
            if not urgent_off and matches(state) and (pending is None or pending.command == command):
                self.pending.pop(entity, None)
                self.fan_failures.pop(entity, None)
                acknowledged = True
                return
            # A newly requested off bypasses the failed activation's backoff.
            if failure and now < failure.retry_at and not urgent_off:
                plan.warnings.append(f"Circulation fan {entity}: {failure.message}; retrying independently")
                return
            acknowledged = self.ensure(entity, service, data, matches, states, now, force=bool(urgent_off))
            if urgent_off:
                failure.command, failure.retry_at = command, now
        except HAActivationDeferred:
            # Retain existing fan acknowledgement/backoff state until the
            # native heartbeat is confirmed; Off commands are never deferred.
            if failure:
                plan.warnings.append(f"Circulation fan {entity}: {failure.message}; retrying independently")
            return
        except (ControlFault, HAError) as exc:
            if failure and now < failure.retry_at and command in (None, failure.command):
                plan.warnings.append(f"Circulation fan {entity}: {failure.message}; retrying independently")
                return
            self.pending.pop(entity, None)
            attempts = failure.attempts + 1 if failure else 1
            delay = min(300, max(15, self.config.poll_seconds, self.config.command_timeout_seconds)
                        * 2 ** min(attempts - 1, 5))
            observed = states.get(entity, {})
            requested = dict(command[1]).get("percentage", percentage) if command else percentage
            target = f"{requested}%" if percentage else "off"
            reason = str(exc).removesuffix(f": {entity}")
            message = (f"{reason}; requested {target}, reported {observed.get('state')} "
                       f"({observed.get('attributes', {}).get('percentage')}%)")
            failure = FanRetry(command, message, now + delay, attempts)
            self.fan_failures[entity] = failure
        finally:
            # Observe the existing result, including quantization and deferred
            # dispatch. No extra matching, acknowledgement or control work.
            try:
                self.fan_observations[entity] = {
                    "sampled_at": datetime.now(timezone.utc).timestamp(),
                    "requested_percentage": (dict(command[1]).get("percentage", 0) if command else None),
                    "acknowledged": acknowledged,
                    "pending": entity in self.pending,
                    "failed": entity in self.fan_failures,
                }
            except Exception:
                self.fan_observations.pop(entity, None)
        if failure:
            plan.warnings.append(f"Circulation fan {entity}: {failure.message}; retrying independently")

    def reserve_split_isolated_at(self, states, now):
        if read_scope(self.config, states):
            return None
        if (self.phase != "settling" or self.all_off_since is None
                or now < (settled_at := self.all_off_since + self.config.off_settle_seconds)):
            return None
        for entity in self.config.heads.values():
            state = states.get(entity, {})
            attrs = state.get("attributes", {})
            if (not self.ready(state) or not self.reports_off(state)
                    or attrs.get("restored") or attrs.get("assumed_state")
                    or entity in self.pending or entity in self.recoveries
                    or (state.get("integration_repair") or {}).get("held")):
                return None
        return settled_at

    def _reserve_cooling_ready(self, plan):
        ticket = getattr(plan, "reserve_split_ticket", None)
        if ticket is None:
            return True
        proof_reader = getattr(self.ha, "reserve_split_proof", None)
        proof = proof_reader() if callable(proof_reader) and plan.heater_on else None
        return bool(proof and proof.get("ready") is True
            and self.reserve_revoked_attempt != ticket["attempt_id"]
            and time.monotonic() < ticket["expires_at_monotonic"]
            and all(proof.get(key) == ticket[key]
                    for key in ("generation", "auxiliary_generation", "stop_revision", "stop_epoch", "repair_epochs")))

    def _revoke_reserve_cooling(self, plan):
        self.reserve_revoked_attempt = plan.reserve_split_ticket["attempt_id"]
        setter = getattr(self.ha, "set_reserve_split_authorization", None)
        if callable(setter):
            setter(None)

    def _inhibit_revoked_reserve_cooling(self, plan, states):
        self._revoke_reserve_cooling(plan)
        for entity, minimum in plan.fan_minimum_percentages.items():
            if entity in plan.fans:
                plan.fans[entity] = min(plan.fans[entity], math.ceil(minimum))
        plan.fan_head_assists.clear()
        plan.fan_airflow.clear()
        if self.phase == "running" and self.direction == "cool":
            return True
        return any(states.get(entity, {}).get("state") == "cool"
                   or ((pending := self.pending.get(entity)) is not None
                       and dict(pending.command[1]).get("hvac_mode") == "cool")
                   for entity in self.config.heads.values())

    def step(self, plan: Plan, states: dict, now: float):
        self._diagnostic_plan = plan
        reserve_setter = getattr(self.ha, "set_reserve_split_authorization", None)
        reserve_ticket = getattr(plan, "reserve_split_ticket", None)
        if callable(reserve_setter):
            accepted = reserve_setter(reserve_ticket if reserve_ticket
                                      and self._reserve_cooling_ready(plan) else None)
            if reserve_ticket is not None and accepted is False:
                self._revoke_reserve_cooling(plan)
        elif reserve_ticket is not None:
            self._revoke_reserve_cooling(plan)
        reset_airflow = getattr(self.ha, "reset_airflow_authorizations", None)
        if callable(reset_airflow):
            reset_airflow()
        self._observe_repair_epochs(states, now)
        self._observe_head_stops(plan, states)
        self.cycle_holds.clear()
        self._observe_head_cycles(states, now)
        self._retain_minimum_runs(plan, states, now)
        plan.head_call_targets_f = {key: value for key, value in plan.head_call_targets_f.items()
                                    if key in plan.head_targets_f}
        self._cycle_profiles = {entity: self._head_profile_signature(key, plan)
                                for key, entity in self.config.heads.items()}
        self._states = states
        self._wanted_modes = {entity: plan.mode if key in plan.head_targets_f else "off"
                              for key, entity in self.config.heads.items()}
        if self.config.heater_entity:
            self._wanted_modes[self.config.heater_entity] = (
                "heat" if plan.heater_on else "fan_only" if plan.auxiliary_fan_only else "off")
        self._refresh_needed = False
        self.auxiliary(plan, states, now)
        self.shared(plan, states, now)
        # Consume synchronous HA reports once, without stacking full polling
        # intervals between off acknowledgement and the next valid local plan.
        if self._refresh_needed:
            refreshed = self.ha.states()
            self._states = refreshed
            self._observe_head_stops(plan, refreshed)
            self._refresh_needed = False
            self._observe_repair_epochs(refreshed, now)
            self.auxiliary(plan, refreshed, now)
            self._observe_head_cycles(refreshed, now)
            self.shared(plan, refreshed, now)
        self._observe_head_cycles(self._states, now)
        for entity, hold in self.cycle_holds.items():
            if entity in self.head_stop_reasons:
                hold['stop_reason'] = self.head_stop_reasons[entity]['reason']
                hold['stop_kind'] = self.head_stop_reasons[entity]['kind']
            message = f"{entity}: {hold['reason']}; {math.ceil(hold['remaining_seconds'])}s remaining"
            if message not in plan.reasons:
                plan.reasons.append(message)
        for entity, percentage in plan.fans.items():
            fan = next((fan for fan in self.config.fan_controls.values() if fan.entity_id == entity), None)
            if fan and entity in plan.fan_minimum_percentages:
                fan = replace(fan, minimum_percentage=plan.fan_minimum_percentages[entity])
            if fan and entity in plan.fan_speed_overrides:
                fan = replace(fan, speed_override=plan.fan_speed_overrides[entity])
            minimum = fan.purification_minimum if fan else 0
            ticket = None
            if fan and fan.airflow is not None:
                percentage, ticket = self.airflow.apply(fan, percentage, plan, self._states, now)
            self._fan_airflow_ticket = ticket
            try:
                self.fan(entity, percentage, plan, self._states, now, minimum_percentage=minimum)
            finally:
                self._fan_airflow_ticket = None
        self._comfort_blowers(plan)
        for entity, issue in self.device_issues.items():
            warning = f"Climate device {entity}: {issue}; retrying independently"
            if warning not in plan.warnings:
                plan.warnings.append(warning)

    def _comfort_blowers(self, plan):
        """One optional adjustment after HVAC acknowledgement, never a start."""
        mode = self.config.head_comfort_fan_mode
        adjust = getattr(self.ha, "set_comfort_blower", None)
        if (not mode or not callable(adjust) or self.phase != "running"
                or plan.mode != self.direction or plan.mode not in ("heat", "cool")
                or plan.reserve_split_ticket or plan.reserve_split_stop_shared):
            return
        managed = self._managed_heads(self._states)
        for key in plan.head_targets_f:
            entity = self.config.heads[key]
            cycle = self.head_cycles[entity]
            if (cycle.fan_handled or entity not in managed or key in plan.inhibited_heads
                    or key in plan.head_protections or key in plan.window_authorization_heads
                    or entity in self.pending or entity in self.recoveries or entity in self.device_issues
                    or entity in self.capability_blocks or entity in self.cycle_holds
                    or cycle.mode != plan.mode or cycle.run_since is None or cycle.target_native is None
                    or cycle.call_target_f != plan.head_call_targets_f.get(key)):
                continue
            evidence = fan_evidence(self._states.get(entity, {}))
            baseline = evidence["reported_mode"]
            if not baseline or mode not in evidence["advertised_modes"]:
                continue
            # Do not fight a later manual change or repeat an uncertain write.
            cycle.fan_handled = True
            if baseline == mode:
                continue
            try:
                adjust(entity, plan.mode, cycle.target_native, baseline)
            except HAActivationDeferred:
                # No service started. Recheck all eligibility on the next tick.
                cycle.fan_handled = False
            except (HAError, TimeoutError) as exc:
                plan.warnings.append(f"{key}: optional blower adjustment failed: {exc}")

    def _observe_repair_epochs(self, states, now):
        """A reload may finish without an unavailable poll; never reuse its ACKs."""
        for entity in self.head_cycles:
            state = states.get(entity, {})
            repair = state.get("integration_repair") or {}
            epoch = repair.get("epoch", 0)
            if epoch == self._head_repair_epochs.get(entity, 0):
                continue
            self._head_repair_epochs[entity] = epoch
            if repair.get("held"):
                prior_mode = self._acknowledged_head_modes.get(entity) or state.get("state")
                self._record_head_stop(entity, "integration_repair",
                    "Head pause planned for coordinated owning-integration repair", states,
                    prior_mode, self.head_cycles[entity].target_native)
            self.pending.pop(entity, None)
            self.recoveries.pop(entity, None)
            self._sync_issue(entity)
            self._acknowledged_head_modes.pop(entity, None)
            self._observed_head_modes.pop(entity, None)
            self._off_requested_since_activation.add(entity)
            off_since = repair.get("off_since")
            if (not repair.get("held") and self.reports_off(state)
                    and isinstance(off_since, (int, float)) and math.isfinite(off_since)
                    and 0 <= off_since <= now):
                self.head_cycles[entity] = HeadCycle(mode="off", off_since=off_since)
            else:
                self.head_cycles[entity] = HeadCycle()

    def shared(self, plan: Plan, states: dict, now: float):
        scope = read_scope(self.config, states)
        managed = self._managed_heads(states)
        wall = datetime.now(timezone.utc).timestamp()
        def manual_allowed(mode, continuing):
            return permits_direction(scope, states, wall, mode, continuing=continuing)
        if not self._reserve_cooling_ready(plan):
            if self._inhibit_revoked_reserve_cooling(plan, states):
                self.begin_stop(states, now, reason="Auxiliary reserve proof revoked", kind="changeover")
            return
        if self.phase == "new":
            self.begin_stop(states, now, reason="Startup all-off reconciliation", kind="startup")
            return
        if self.phase == "running":
            manual_conflict = bool(scope) and not manual_allowed(self.direction, True)
            incompatible = manual_conflict or any(self.available(states.get(entity, {}))
                               and states[entity]["state"] not in ("off", self.direction)
                               for entity in managed)
            if plan.mode != self.direction or incompatible:
                if manual_conflict:
                    kind, reason = "reconciliation", "Manual head feedback no longer permits managed direction"
                elif incompatible:
                    kind, reason = "reconciliation", "Shared system reported a conflicting HVAC mode"
                elif plan.mode == "off":
                    kind, reason = "no_demand", "Off requested: no eligible shared-system demand"
                else:
                    kind, reason = "changeover", f"Shared direction changing from {self.direction} to {plan.mode}"
                self.begin_stop(states, now, reason=reason, kind=kind)
                return
        if self.phase == "stopping":
            for entity in managed:
                self._shared_off(entity, states, now)
            all_off = all(self.ready(states.get(entity, {})) and self.reports_off(states.get(entity, {}))
                          and entity not in self.pending and entity not in self.recoveries
                          and (entity not in self._replacement_startup_off_requests
                               or self.shared_stops[entity].confirmed)
                          for entity in managed)
            if scope and not manual_heads_off(scope, states, wall):
                plan.warnings.append("Manual head must freshly report Off before shared direction can start")
                return
            if not all_off:
                if any(stop.failed for stop in self.shared_stops.values()):
                    plan.warnings.append("Shared-head Off unconfirmed after 45 seconds; activation blocked; safety cleanup continues")
                return
            self.phase, self.all_off_since = "settling", now
            self._replacement_startup_checks.clear()
            self._replacement_startup_off_requests.clear()
        if self.phase == "settling":
            if scope and not manual_heads_off(scope, states, wall):
                self.begin_stop(states, now, reason="Manual head stopped reporting fresh Off during shared settling")
                return
            if any(not self.ready(states.get(entity, {})) or not self.reports_off(states.get(entity, {}))
                   for entity in managed):
                self.begin_stop(states, now, reason="Shared head changed state during off settling")
                return
            if plan.mode == "off" or now - self.all_off_since < self.config.off_settle_seconds:
                return
            self.phase, self.direction = "running", plan.mode
            self._shared_stop_context = None
        if self.phase == "running":
            # Off commands first; every active head is then set to the same direction.
            for key, entity in self.config.heads.items():
                if entity in managed and key not in plan.head_targets_f:
                    self.off(entity, states, now)
            for key, target in plan.head_targets_f.items():
                if not self._reserve_cooling_ready(plan):
                    if self._inhibit_revoked_reserve_cooling(plan, states):
                        self.begin_stop(states, now, reason="Auxiliary reserve proof revoked", kind="changeover")
                    return
                entity = self.config.heads[key]
                if entity not in managed or (scope and not manual_allowed(
                        plan.mode, trusted_mode(states.get(entity), wall, 0) == plan.mode)):
                    continue
                call = plan.head_call_targets_f.get(key)
                if call is None:
                    call = call_target_f(self.config, entity, plan.mode, target, states, self.unit,
                                         protective=key in plan.head_protections)
                try:
                    # Fresh capability limits may differ from the cached policy
                    # snapshot; this never recalculates bias from a changing sensor.
                    call = to_f(head_native_target(self.config, entity, plan.mode, call,
                                                   states.get(entity, {}).get("attributes", {}),
                                                   self.unit), self.unit)
                except (KeyError, TypeError, ValueError, OverflowError):
                    pass
                plan.head_call_targets_f[key] = call
                self.climate(entity, plan.mode, call, states, now, comfort_target_f=target)
                if (getattr(plan, "reserve_split_ticket", None) is not None
                        and self.reserve_revoked_attempt == plan.reserve_split_ticket["attempt_id"]):
                    if self._inhibit_revoked_reserve_cooling(plan, states):
                        self.begin_stop(states, now, reason="Auxiliary reserve proof revoked", kind="changeover")
                    return

    def shutdown(self, states=None, *, reason="Controller shutdown", startup_recovery=False) -> list[str]:
        """Best effort across every device even when one service call fails."""
        reserve_setter = getattr(self.ha, "set_reserve_split_authorization", None)
        if callable(reserve_setter):
            reserve_setter(None)
        reset_airflow = getattr(self.ha, "reset_airflow_authorizations", None)
        if callable(reset_airflow):
            reset_airflow()
        failures = []
        snapshot = self._states if states is None else states
        old_pending = dict(self.pending)
        self._replacement_startup_checks.clear()
        self._replacement_startup_off_requests.clear()
        if self._auxiliary_startup is not None:
            entity = self.config.heater_entity
            pending = self.pending.get(entity)
            if self._auxiliary_failure is None:
                self._remember_auxiliary_failure(AuxiliaryFailure(
                    "Auxiliary startup was interrupted", pending.baseline if pending
                    else self.marker(snapshot.get(entity, {}))))
            self._auxiliary_startup = None
        for entity in [*([self.config.heater_entity] if self.config.heater_entity else []), *self._managed_heads(snapshot), *self.config.fans.values()]:
            if entity == self.config.heater_entity and (self.config.auxiliary_disabled
                                                       or manual_auxiliary(self.config, snapshot)):
                continue
            request_id = None
            try:
                replacement_proof = getattr(self.ha, "replacement_startup_off", None)
                if startup_recovery and entity in self.config.heads.values() and callable(replacement_proof):
                    proof = replacement_proof(entity)
                    if proof is not None:
                        observed = snapshot.get(entity, {})
                        if (proof is True and entity not in old_pending and entity not in self.recoveries
                                and self.ready(observed) and self.reports_off(observed)):
                            self._replacement_startup_checks.add(entity)
                            continue
                        self._replacement_startup_off_requests[entity] = (
                            self.marker(observed), False, datetime.now(timezone.utc).timestamp())
                if entity.startswith("climate."):
                    self._record_controller_head_stop(entity, snapshot, reason=reason, kind="shutdown",
                                                      previous_pending=old_pending.get(entity))
                    request_id = self.head_transitions.record(
                        entity, "command_requested", snapshot.get(entity, {}),
                        service="set_hvac_mode", data={"hvac_mode": "off"}, reason=reason)
                    self.ha.service("climate", "set_hvac_mode", entity_id=entity, hvac_mode="off")
                    if entity in self._replacement_startup_off_requests:
                        baseline, _, boundary = self._replacement_startup_off_requests[entity]
                        self._replacement_startup_off_requests[entity] = (baseline, True, boundary)
                    self.head_transitions.record(
                        entity, "service_returned", snapshot.get(entity, {}),
                        command_id=request_id, service="set_hvac_mode", data={"hvac_mode": "off"})
                else:
                    self.ha.service("fan", "turn_off", entity_id=entity)
            except HAActivationDeferred:
                self.head_transitions.record(
                    entity, "dispatch_deferred", snapshot.get(entity, {}),
                    command_id=request_id, service="set_hvac_mode", data={"hvac_mode": "off"})
            except Exception as exc:
                if request_id is not None:
                    self.head_transitions.record(
                        entity, "service_error", snapshot.get(entity, {}),
                        command_id=request_id, service="set_hvac_mode", data={"hvac_mode": "off"},
                        error_type=type(exc).__name__)
                failures.append(entity)
        self.phase, self.direction = "new", None
        self.head_cycles = {entity: HeadCycle() for entity in self.config.heads.values()}
        self.cycle_holds.clear()
        self.pending.clear()
        self.fan_failures.clear()
        self.airflow.pending.clear()
        self.device_issues.clear()
        self.recoveries.clear()
        self.capability_blocks.clear()
        if self._auxiliary_failure is not None:
            self._publish_auxiliary_failure(self.config.heater_entity)
        for entity in failures:
            if entity in self.config.climate_entities:
                previous = old_pending.get(entity)
                baseline = previous.baseline if previous else self.marker(snapshot.get(entity, {}))
                self._issue(entity, "Shutdown off command failed; off acknowledgement required",
                            snapshot, baseline=baseline)
        return failures

from __future__ import annotations

import argparse
import json
import os
import signal
import sys
import threading
import time
from dataclasses import replace
from datetime import datetime, timezone

from .auxiliary_dispatch import soc_grace_continuation, soc_grace_observed
from .cadence import DecisionCadence
from .config import Config, Probe, Settings, Zone, helper
from .executor import ControlFault, Executor
from .ha import HomeAssistant, HAStopping
from .ha_package import watchdog_signature, write_dashboard, write_package
from .locking import live_lock
from .numeric_diagnostics import fan_reports
from .policy import Policy


def emit(event: str, **data):
    print(json.dumps({"event": event, **data}, ensure_ascii=False), flush=True)


def preflight(config: Config, states: dict, executor: Executor):
    for entity in (config.entity("heartbeat", "input_datetime"), config.entity("heater_owned")):
        if states.get(entity, {}).get("state") in (None, "unknown", "unavailable"):
            raise ControlFault(f"Missing/unavailable helper: {entity}")
    if config.heater_entity and not config.auxiliary_disabled:
        watchdog = config.entity("auxiliary_watchdog", "automation")
        probe_safe = config.entity("auxiliary_probe_safe", "binary_sensor")
        if states.get(watchdog, {}).get("state") != "on":
            raise ControlFault(f"Install/enable {watchdog} before live control")
        signature = states.get(probe_safe, {}).get("attributes", {}).get("configuration_signature")
        if signature != watchdog_signature(config):
            raise ControlFault("HA watchdog mapping differs from this config; regenerate and reload the HA package")
    if config.heater_entity and not config.auxiliary_disabled and executor.ready(states.get(config.heater_entity, {})):
        executor.target(config.heater_entity, config.heater_high_setpoint_f, states, heater=True)


def authorize_auxiliary_plan(ha, config, plan, states, now):
    if config.auxiliary_disabled:
        plan.heater_on = plan.auxiliary_fan_only = False
        return
    heater = states.get(config.heater_entity, {})
    if soc_grace_observed(heater) or plan.auxiliary_policy.get("soc_grace_retaining") is True:
        # Treat even stale/disagreeing inputs as reduction-only. The existing
        # native lease can expire during this window, and may not be renewed.
        plan.heater_on = soc_grace_continuation(ha, config, plan, states)
        plan.auxiliary_fan_only = False
        return
    authorize = getattr(ha, "authorize_auxiliary", None)
    if callable(authorize):
        if not authorize(plan, states):
            plan.heater_on = plan.auxiliary_fan_only = False
    elif config.heater_entity and (plan.heater_on or plan.auxiliary_fan_only):
        ha.service("input_datetime", "set_datetime",
            entity_id=config.entity("auxiliary_authorization", "input_datetime"),
            timestamp=now.timestamp())


def stop_context(config, reason, cause, forced=False):
    """Describe requested shutdown scope without implying physical acknowledgement."""
    return {
        "reason": reason, "stop_cause": cause, "forced_stop": forced,
        "stop_scope": "all_configured_devices",
        "stop_entities": [*([config.heater_entity] if config.heater_entity and not config.auxiliary_disabled else []),
                          *config.heads.values(), *config.fans.values()],
    }


def announce_stop(report, context):
    # A diagnostic sink (for example closed CLI stdout) must not prevent Off.
    try:
        report("stopping", **context)
    except Exception:
        pass


def release(ha, executor, event_callback=None, *, reason="Controller shutdown",
            cause="shutdown", forced=False):
    report = event_callback or emit
    context = stop_context(executor.config, reason, cause, forced)
    announce_stop(report, context)
    native_release = getattr(ha, "release_control", None)
    if callable(native_release) and native_release(reason=reason, cause=cause, forced=forced):
        report("handoff_requested", **context)
        return
    failures = executor.shutdown(reason=reason)
    # Leave ownership armed if the off command was not acknowledged. HA keeps retrying.
    try:
        if (executor.config.auxiliary_disabled or not executor.config.heater_entity
                or ha.states().get(executor.config.heater_entity, {}).get("state") == "off"):
            ha.service("input_boolean", "turn_off", entity_id=executor.config.entity("heater_owned"))
    except Exception:
        failures.append("heater ownership release")
    report("stopped", failures=failures, **context)


def run(args, config: Config):
    if args.live:
        with live_lock():
            return run_loop(args, config)
    return run_loop(args, config)


def run_loop(args, config: Config, *, ha_client=None, stop_event=None, wake_event=None,
             event_callback=None, settings_provider=None, replay_capture=None):
    # Native HA supplies its own API bridge and lifecycle event. CLI behavior stays unchanged.
    report = event_callback or emit
    if args.live and (args.snapshot or args.at or args.once):
        raise ValueError("--live requires continuous real-time operation (no snapshot/at/once)")
    if args.snapshot:
        with open(args.snapshot) as snapshot:
            states = json.load(snapshot)
        if isinstance(states, list):
            states = {s["entity_id"]: s for s in states}
        now = datetime.fromisoformat(args.at.replace("Z", "+00:00")) if args.at else datetime.now(timezone.utc)
        if now.tzinfo is None:
            raise ValueError("--at must include a UTC offset")
        plan = Policy(config).decide(states, now, Settings.read(states, config))
        report("shadow", timestamp=now.isoformat(), **plan.as_dict())
        return
    if args.at:
        raise ValueError("--at is only valid with --snapshot")
    config.validate(live=args.live)
    ha = ha_client if ha_client is not None else HomeAssistant(os.environ.get("HA_URL", ""), os.environ.get("HA_TOKEN", ""), live=args.live)
    ha_config = ha.request("config")
    config = replace(config, timezone=ha_config["time_zone"])
    unit = ha_config["unit_system"]["temperature"]
    config.validate(live=args.live)
    cadence, executor = DecisionCadence(config), Executor(config, ha, unit)
    quit_event = stop_event if stop_event is not None else threading.Event()
    if stop_event is None:
        for sig in (signal.SIGTERM, signal.SIGINT):
            signal.signal(sig, lambda *_: quit_event.set())
    active = False
    previous_enabled = None
    faults = 0
    reset_before_next_tick = True
    report("started", live=args.live, timezone=config.timezone, climate_unit=unit)
    try:
        while not quit_event.is_set():
            started = time.monotonic()
            try:
                states = ha.states()
                enabled = states.get(config.entity("enabled"), {}).get("state") == "on"
                now = datetime.now(timezone.utc)
                if enabled != previous_enabled:
                    cadence.reset()
                    reset_before_next_tick = True
                    previous_enabled = enabled
                settings = (settings_provider(states, config, now, strict=args.live and enabled)
                            if settings_provider else Settings.read(states, config, strict=args.live and enabled))
                revoked = (executor.reserve_revoked_attempt is not None
                           and executor.reserve_revoked_attempt == cadence.policy.reserve_attempt.offered_at)
                if revoked:
                    cadence.policy.reserve_attempt.stage = "fallback"
                proof_reader = getattr(ha, "reserve_split_proof", None)
                reserve_supported = bool(args.live and enabled and active
                    and callable(proof_reader)
                    and callable(getattr(ha, "service_reserve_guarded", None))
                    and callable(getattr(ha, "set_reserve_split_authorization", None)))
                replay_args = {
                    "monotonic_now": started,
                    "reserve_proof_supported": reserve_supported,
                    "reserve_proof": (proof_reader() if reserve_supported
                                      and cadence.policy.reserve_attempt.stage != "idle" else None),
                    "reserve_isolated_at": (executor.reserve_split_isolated_at(states, started)
                                            if reserve_supported else None),
                }
                plan = cadence.decide(states, now, settings, unit, **replay_args)
                if replay_capture is not None:
                    try:
                        from .replay_archive import policy_projection
                        replay_capture.submit({"at": now.isoformat(), "clock": replay_args,
                            "reset": reset_before_next_tick, "revoked": revoked, "unit": unit,
                            "timezone": config.timezone,
                            "states": states, "settings": settings,
                            "decision": policy_projection(plan)})
                    except Exception:
                        replay_capture.drop("capture_failed")
                reset_before_next_tick = False
                if args.live and enabled:
                    preflight(config, states, executor)
                    if getattr(config, "auxiliary_dynamic_stop", False) and config.heater_entity and getattr(ha, "controls", None) is None:
                        # The standalone HA watchdog independently re-reads probes
                        # against the current deterministic stopping bound. Changing
                        # this helper never renews either lease or starts equipment.
                        bound = getattr(plan, "auxiliary_policy", {}).get("stop_target_f")
                        if isinstance(bound, (int, float)) and not isinstance(bound, bool):
                            import math
                            upper = (config.protection.emergency_cooling_at_f if config.protection else config.high_f) - 1
                            if math.isfinite(bound) and 40 <= bound <= upper:
                                entity = config.entity("auxiliary_stop_limit_f", "input_number")
                                if states.get(entity, {}).get("state") != str(bound):
                                    ha.service("input_number", "set_value", entity_id=entity, value=bound)
                    if plan.heater_on and states.get(config.entity("auxiliary_probe_safe", "binary_sensor"), {}).get("state") != "on":
                        plan.heater_on = False
                        plan.warnings.append("HA independent probe check blocks auxiliary heat")
                    if not active:
                        # Claim before any actuator writes so a crash leaves HA responsible.
                        ha.service("input_boolean", "turn_on", entity_id=config.entity("heater_owned"))
                        active = True
                        # Reconcile startup/reenable through a full off barrier, including heater.
                        context = stop_context(config, "Startup all-off reconciliation", "startup")
                        announce_stop(report, context)
                        failures = executor.shutdown(states, reason=context["reason"], startup_recovery=True)
                        for entity in failures:
                            kind = "Circulation fan" if entity in config.fans.values() else "Climate device"
                            plan.warnings.append(f"{kind} {entity}: startup off command failed; retrying independently")
                        cadence.reset()
                        reset_before_next_tick = True
                        # The old snapshot predates shutdown. Read again next cycle.
                        report("arming", message="All-off commands sent; awaiting fresh state",
                               failures=failures, **context)
                    else:
                        if states[config.entity("heater_owned")]["state"] != "on":
                            raise ControlFault("Heater ownership was removed; refusing further activation")
                        ha.service("input_datetime", "set_datetime", entity_id=config.entity("heartbeat", "input_datetime"), timestamp=now.timestamp())
                        authorize_auxiliary_plan(ha, config, plan, states, now)
                        executor.step(plan, states, time.monotonic())
                        fan_trial_step = getattr(ha, "fan_trial_step", None)
                        if callable(fan_trial_step):
                            fan_trial_step(executor, plan)
                        status = (f"Requested {plan.mode}; {executor.phase}. " + "; ".join(plan.reasons + plan.warnings))[:255]
                        if states.get(config.entity("status", "input_text"), {}).get("state") != status:
                            ha.service("input_text", "set_value", entity_id=config.entity("status", "input_text"), value=status)
                elif active:
                    release(ha, executor, event_callback=report,
                            reason="Controller disabled", cause="disabled")
                    active = False
                    cadence.reset()
                    reset_before_next_tick = True
                elif args.live and states.get(config.entity("heater_owned"), {}).get("state") == "on":
                    # Recover ownership left behind by a previous process, even when disabled.
                    release(ha, executor, event_callback=report,
                            reason="Recovering ownership left by a previous controller",
                            cause="ownership_recovery")
                recovery = executor.recovery_status(time.monotonic())
                report("live" if args.live and enabled else "shadow", timestamp=now.isoformat(), phase=executor.phase,
                       device_issues=dict(executor.device_issues), waiting_devices=executor.waiting_devices,
                       recovery_details=recovery["devices"],
                       settle_remaining_seconds=recovery["settle_remaining_seconds"],
                       cycle_holds=recovery["cycle_holds"],
                       head_stop_reasons=recovery["head_stop_reasons"],
                       head_transition_history=recovery["head_transition_history"],
                       pending_head_commands=recovery["pending_head_commands"],
                       fan_observations={entity: dict(row) for entity, row in executor.fan_observations.items()},
                       fan_reports=fan_reports(config, states),
                       shared_stop=recovery.get("shared_stop", {}),
                       **cadence.status(), **plan.as_dict())
                faults = 0
            except Exception as exc:
                if isinstance(exc, HAStopping) and quit_event.is_set():
                    break  # Intentional shutdown is not a new operational fault.
                report("fault", error=str(exc), shutdown_requested=active)
                if active:
                    release(ha, executor, event_callback=report,
                            reason=f"Controller fault: {exc}", cause="fault", forced=True)
                    active = False
                cadence.reset()
                reset_before_next_tick = True
                faults += 1
                if args.once:
                    raise
            if args.once:
                break
            # Interruptible wait; no heartbeat is renewed during a communication failure.
            delay = max(0, min(60, config.poll_seconds * max(1, min(faults, 4))) - (time.monotonic() - started))
            if wake_event is not None:
                wake_event.wait(delay)
                wake_event.clear()
            else:
                quit_event.wait(delay)
    finally:
        if active:
            release(ha, executor, event_callback=report)


def demo(config: Config):
    now = datetime.fromisoformat("2026-10-16T05:30:00+00:00")
    config = replace(config, zones={name: replace(zone, probes=tuple(
        Probe(f"sensor.demo_{name}_{i}", f"demo_{name}_{i}") for i in (1, 2))) for name, zone in config.zones.items()})
    settings = Settings.read({}, config)
    values = {key: settings.value(room.profile.target_f) + (2 if key != config.auxiliary_room else -1)
              for key, room in config.zones.items()}
    states = {config.heater_entity: {"state": "off"}} if config.heater_entity else {}
    for name, zone in config.zones.items():
        for probe in zone.probes:
            states[probe.entity_id] = {"state": str(values[name]), "attributes": {"unit_of_measurement": "°F"}, "last_updated": now.isoformat()}
    emit("synthetic_demo", **Policy(config).decide(states, now, Settings.read({}, config)).as_dict())


def main():
    parser = argparse.ArgumentParser(description="Shadow-first Home Assistant climate controller")
    parser.add_argument("--config", default="config.local.toml")
    sub = parser.add_subparsers(dest="command", required=True)
    run_parser = sub.add_parser("run")
    run_parser.add_argument("--live", action="store_true")
    run_parser.add_argument("--once", action="store_true")
    run_parser.add_argument("--snapshot")
    run_parser.add_argument("--at")
    sub.add_parser("inventory")
    sub.add_parser("check-config")
    sub.add_parser("demo")
    generate = sub.add_parser("generate-ha")
    generate.add_argument("--output", default="home_assistant/house_climate.yaml")
    generate.add_argument("--dashboard", default="home_assistant/dashboard.json")
    args = parser.parse_args()
    try:
        config = Config.load(args.config)
        if args.command == "run":
            run(args, config)
        elif args.command == "generate-ha":
            write_package(config, args.output)
            write_dashboard(args.dashboard, config)
            emit("generated", package=args.output, dashboard=args.dashboard,
                 room_count=len(config.zones))
        elif args.command == "inventory":
            ha = HomeAssistant(os.environ.get("HA_URL", ""), os.environ.get("HA_TOKEN", ""))
            for entity, state in sorted(ha.states().items()):
                attrs = state.get("attributes", {})
                if entity.startswith(("climate.", "fan.")) or attrs.get("device_class") == "temperature" or attrs.get("unit_of_measurement") in ("°F", "°C"):
                    emit("entity", entity_id=entity, state=state["state"], attributes=attrs)
        elif args.command == "demo":
            demo(config)
        else:
            emit("valid", missing_probe_zones=[name for name, zone in config.zones.items() if not zone.probes])
    except (ValueError, OSError, RuntimeError, KeyError, TypeError) as exc:
        emit("error", error=str(exc))
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())

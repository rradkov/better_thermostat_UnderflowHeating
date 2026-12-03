"""Emitter warmth and near-target recovery reuse native BT state and forecasts."""

from collections import deque
from dataclasses import replace
from functools import partial
from unittest.mock import patch

import numpy as np
import pytest

from custom_components.better_thermostat.calibration import observed_binary_heating
from custom_components.better_thermostat.core.warm_floor import (
    ThermalCycle,
    ThermalResponse,
    WarmFloorObservation,
    WarmFloorPhase,
    WarmFloorProfile,
    WarmFloorState,
    WarmFloorThermalInput,
    advance_warm_floor,
)
from custom_components.better_thermostat.core.warm_floor_cycle import (
    balance_warm_floor_cycle,
)
from custom_components.better_thermostat.core.warm_floor_prediction import (
    WarmFloorPrediction,
    predict_warm_floor,
)
from custom_components.better_thermostat.utils.calibration.mpc import build_mpc_key
from custom_components.better_thermostat.utils.calibration.mpc_v2 import (
    MpcV2Input,
    MpcV2Params,
    MpcV2State,
    compute_mpc_v2,
)
from custom_components.better_thermostat.utils.const import CalibrationMode
from custom_components.better_thermostat.utils.state_manager import StateManager
from custom_components.better_thermostat.utils.warm_floor_control import (
    apply_warm_floor,
)
from tests.factories import make_calibration_balance, make_trv
from tests.unit.test_warm_floor_port import host_and_snapshot
from tests.unit.test_warm_floor_proactive import model


def plan(controller, *, room=24, target=22, now=14400, on=240, off=3600, level="auto"):
    inputs = WarmFloorThermalInput(
        room,
        target,
        slope_kelvin_per_min=-0.002,
        slow_slope_kelvin_per_min=-0.002,
        report_threshold_kelvin=0.1,
        level=level,
    )
    forecast = partial(
        controller.thermal_cycle,
        room_temperature=room,
        outdoor_temperature=5,
        starting_on=False,
        elapsed_seconds=now,
        response_seconds=7200,
        already_heating=False,
    )
    return balance_warm_floor_cycle(
        inputs,
        WarmFloorPrediction(
            WarmFloorProfile(on, off, 1, 0.8, 0.17), maintenance_needed=False
        ),
        WarmFloorState(WarmFloorPhase.OFF, 0),
        now,
        forecast,
        maintain_emitter=True,
        response=controller.thermal_response(room, 5),
        deferred_forecast=forecast,
    )


@pytest.mark.parametrize("level", ["auto", "level_1", "level_2", "level_3"])
def test_cold_emitter_above_room_target_gets_a_bounded_maintenance_start(level):
    controller = model(room=24)
    controller.dob.D_hat_K_per_min = 0.035
    result = plan(controller, level=level)
    assert result.emitter_maintenance_needed
    assert result.maintenance_needed
    assert result.next_start_seconds is not None
    assert result.cycle_peak_temperature is not None
    assert result.cycle_peak_temperature <= 24.1
    assert result.cycle_emitter_margin_kelvin is not None
    assert result.cycle_emitter_margin_kelvin >= 0.17


def test_hot_stored_mass_does_not_force_another_pulse_when_the_timer_expires():
    controller = model(room=24, emitter=40)
    result = plan(controller)
    assert not result.maintenance_needed


def test_extra_room_heat_holds_emitter_maintenance_without_an_unsafe_deadline():
    controller = model(room=24)
    controller.dob.D_hat_K_per_min = 0.045
    result = plan(controller)
    assert result.emitter_waiting_for_headroom
    assert not result.maintenance_needed
    assert result.next_start_seconds is None


@pytest.mark.parametrize(
    "disturbance,reason", [(0.035, "emitter_warmth"), (0.045, "emitter_headroom")]
)
def test_shell_publishes_emitter_plans_and_preserves_a_non_ratcheting_ceiling(
    hass, disturbance, reason
):
    host, trv, snapshot, desired = host_and_snapshot(hass)
    host._unique_id = "emitter-unit"
    host.state_mgr = StateManager(hass, "emitter-unit")
    controller = model(room=23.4, water=35)
    controller.dob.D_hat_K_per_min = disturbance
    host.state_mgr.set_mpc_v2_live(
        build_mpc_key(host, trv.entity_id),
        MpcV2State(controller=controller, observed_heat_fraction=0),
    )
    trv.calibration_balance = make_calibration_balance(
        CalibrationMode.MPC_V2_CALIBRATION,
        {"tau_room_min": 480.0, "D_hat_K_per_min": disturbance},
    )
    trv.warm_floor_state = WarmFloorState(WarmFloorPhase.OFF, 0)
    apply_warm_floor(
        host,
        trv.entity_id,
        replace(snapshot, outdoor_temperature=5, temperature_slope=-0.002),
        desired,
        23,
        None,
    )
    forecast = trv.warm_floor_status["forecast"]
    assert isinstance(forecast, dict)
    assert forecast["room_maintenance_ceiling"] == pytest.approx(23.6)
    assert trv.warm_floor_status["decision_reason"] == reason


def test_invalid_observed_input_cannot_poison_or_replay_the_observer():
    inp = MpcV2Input("room", 22, 24, outdoor_temperature=5, observed_heat_fraction=1)
    _, state = compute_mpc_v2(inp, MpcV2Params(), now=1)
    output, state = compute_mpc_v2(
        replace(inp, observed_heat_fraction=float("nan")), MpcV2Params(), state, now=61
    )
    assert output is None
    assert state.observed_heat_fraction is None


@pytest.mark.parametrize(
    "response", [None, ThermalResponse((22.4,) * 121, (22.4,) * 121)]
)
def test_missing_emitter_predictions_do_not_invent_a_warmth_deadline(response):
    def forecast(on, off, wait=0):
        return ThermalCycle(22.4, 22.41, 22.4, 22.4)

    result = balance_warm_floor_cycle(
        WarmFloorThermalInput(22.4, 22),
        WarmFloorPrediction(
            WarmFloorProfile(240, 3600, 1, 0.8, 0.17), maintenance_needed=False
        ),
        WarmFloorState(WarmFloorPhase.OFF, 0),
        10000,
        forecast,
        maintain_emitter=True,
        response=response,
        deferred_forecast=forecast,
    )
    assert result.next_start_seconds is None
    assert not result.maintenance_needed


def test_near_target_decline_requires_more_heat_than_spending_the_whole_margin():
    controller = model(room=22.2, water=35)
    stronger = plan(controller, room=22.2)
    assert stronger.cycle_end_temperature is not None
    assert stronger.cycle_end_temperature >= 22.2
    assert stronger.profile.off_seconds < 3600
    assert stronger.profile.on_seconds > 240


def test_confirmed_binary_input_feeds_the_observer_and_not_the_command_anchor():
    controller = model(room=24)
    controller.set_command_u(0.25)
    with (
        patch.object(
            controller.kalman, "update", wraps=controller.kalman.update
        ) as observe,
        patch.object(controller.optimiser, "solve", return_value=0.2) as solve,
    ):
        controller.step(300, 24, 22, 5, observed_u=1)
    assert observe.call_args.args[1] == 1
    assert solve.call_args.kwargs["u_last"] == 0.25


def test_observer_uses_the_preceding_reported_interval_and_forgets_pauses():
    inp = MpcV2Input("room", 22, 24, outdoor_temperature=5, observed_heat_fraction=0)
    _, state = compute_mpc_v2(inp, MpcV2Params(), now=1)
    assert state.controller is not None
    with patch.object(state.controller, "step", wraps=state.controller.step) as step:
        _, state = compute_mpc_v2(
            replace(inp, observed_heat_fraction=1), MpcV2Params(), state, now=61
        )
        assert step.call_args.kwargs["observed_u"] == 0
        _, state = compute_mpc_v2(
            replace(inp, observed_heat_fraction=1), MpcV2Params(), state, now=121
        )
        assert step.call_args.kwargs["observed_u"] == 1
        _, state = compute_mpc_v2(
            replace(inp, window_open=True), MpcV2Params(), state, now=181
        )
        assert state.observed_heat_fraction is None
        _, state = compute_mpc_v2(inp, MpcV2Params(), state, now=241)
        assert step.call_args.kwargs["observed_u"] == 0


@pytest.mark.parametrize(
    "action,expected",
    [("heating", 1), ("idle", 0), ("off", 0), ("unknown", None), (None, None)],
)
def test_binary_observation_requires_reported_hardware_state(hass, action, expected):
    host, trv, _, _ = host_and_snapshot(hass)
    if action is None:
        hass.states.async_remove(trv.entity_id)
    else:
        hass.states.async_set(trv.entity_id, "heat", {"hvac_action": action})
    assert observed_binary_heating(host) == (True, expected)


def test_non_binary_devices_have_no_invented_heat_fraction(hass):
    host, _, _, _ = host_and_snapshot(hass, generic=False)
    assert observed_binary_heating(host) == (False, None)


@pytest.mark.parametrize(
    "first,second,expected",
    [
        ("heating", "heating", 1),
        ("idle", "idle", 0),
        ("idle", "heating", None),
        ("idle", "unknown", None),
    ],
)
def test_binary_groups_require_a_uniform_confirmed_input(hass, first, second, expected):
    host, trv, _, _ = host_and_snapshot(hass)
    other = make_trv("climate.other")
    host.real_trvs[other.entity_id] = other
    host.all_trvs.append({"trv": other.entity_id, "integration": "generic_thermostat"})
    for entity_id, action in [(trv.entity_id, first), (other.entity_id, second)]:
        hass.states.async_set(entity_id, "heat", {"hvac_action": action})
    assert observed_binary_heating(host) == (True, expected)


@pytest.mark.parametrize(
    "tau,delay,room,emitter,disturbance",
    [
        (15, 0, 22.4, 22.4, 0.028),
        (90, 900, 22.4, 22.4, 0.028),
        (15, 0, 22.3, 30, 0),
        (90, 900, 22.3, 30, 0),
    ],
)
def test_repeated_emitter_maintenance_above_goal_and_near_goal(
    tau, delay, room, emitter, disturbance
):
    controller = model(tau=tau, delay=delay, room=room, emitter=emitter, water=35)
    controller.dob.D_hat_K_per_min = disturbance
    physical = np.array([room, emitter], dtype=float)
    state = WarmFloorState(WarmFloorPhase.OFF, 0)
    queue = deque([0.0] * (delay // 60))
    applied = 0.0
    previous = room
    starts = []
    temperatures = []
    margins = []
    for minute in range(120):
        reading = round(float(physical[0]) * 10) / 10
        controller.kalman.x_hat = physical.copy()
        inputs = WarmFloorThermalInput(
            reading,
            22,
            slope_kelvin_per_min=reading - previous,
            short_average=reading,
            slow_slope_kelvin_per_min=-0.002,
            report_threshold_kelvin=0.1,
            heat_loss=0.02,
            heating_power=0.02,
        )
        elapsed = max(0, minute * 60 - (state.started_monotonic or 0))
        forecast = partial(
            controller.thermal_cycle,
            room_temperature=reading,
            outdoor_temperature=5,
            starting_on=state.phase is WarmFloorPhase.ON,
            elapsed_seconds=elapsed,
            response_seconds=7200,
            already_heating=bool(applied),
        )
        response = controller.thermal_response(
            reading, 5, already_heating=bool(applied)
        )
        prediction = predict_warm_floor(
            inputs,
            WarmFloorProfile(240, 3600, 1, 0.8, 0.17),
            state,
            minute * 60,
            reported_heating=bool(applied),
            response=response,
        )
        prediction = balance_warm_floor_cycle(
            inputs,
            prediction,
            state,
            minute * 60,
            forecast,
            maintain_emitter=True,
            response=response,
            deferred_forecast=forecast,
        )
        off = (
            max(240, elapsed + prediction.next_start_seconds)
            if state.phase is WarmFloorPhase.OFF
            and prediction.next_start_seconds is not None
            else prediction.profile.off_seconds
        )
        decision = advance_warm_floor(
            WarmFloorObservation(
                minute * 60,
                reading,
                22,
                prediction.profile.on_seconds,
                off,
                reported_heating=bool(applied),
                surplus_warming=reading > previous,
                maintenance_needed=prediction.maintenance_needed,
            ),
            state,
        )
        if decision.maintenance_on and state.phase is WarmFloorPhase.OFF:
            starts.append(reading)
        queue.append(float(decision.maintenance_on))
        applied = queue.popleft()
        physical = controller.plant_fine.propagate(
            physical, applied, 5, 60, disturbance
        )
        temperatures.append(float(physical[0]))
        margins.append(float(physical[1] - physical[0]))
        previous = reading
        state = decision.state
    assert starts and all(value >= 22 for value in starts)
    assert min(temperatures) >= 21.9
    assert max(temperatures) <= 22.65
    assert max(margins[60:]) > 0.17


def test_expired_pause_starts_the_cycle_used_by_the_room_forecast():
    phase = WarmFloorState(WarmFloorPhase.OFF, 0)
    inputs = WarmFloorThermalInput(23.4, 23, slope_kelvin_per_min=-0.014)
    prediction = WarmFloorPrediction(
        WarmFloorProfile(456, 1139, 0.1, 0.95, 0.19), maintenance_needed=False
    )
    result = balance_warm_floor_cycle(
        inputs,
        prediction,
        phase,
        2100,
        lambda on, off: ThermalCycle(23.37, 23.45, 23.37, 23.39),
        maintain_emitter=True,
    )
    decision = advance_warm_floor(
        WarmFloorObservation(
            2100,
            23.4,
            23,
            result.profile.on_seconds,
            result.profile.off_seconds,
            maintenance_needed=result.maintenance_needed,
        ),
        phase,
    )
    assert result.cycle_feasible and decision.maintenance_on


@pytest.mark.parametrize("tau,delay", [(3, 0), (90, 900)])
def test_capacity_shortfall_can_keep_heat_on_through_the_timer(tau, delay):
    controller = model(tau=tau, delay=delay, room=22.2, water=25, gain=0.5)
    phase = WarmFloorState(WarmFloorPhase.ON, 0)
    forecast = partial(
        controller.thermal_cycle,
        room_temperature=22.2,
        outdoor_temperature=5,
        starting_on=True,
        elapsed_seconds=1200,
        response_seconds=7200,
        already_heating=True,
    )
    result = balance_warm_floor_cycle(
        WarmFloorThermalInput(22.2, 22, slope_kelvin_per_min=-0.01),
        WarmFloorPrediction(WarmFloorProfile(900, 480, 1, 0.8, 0.17)),
        phase,
        1200,
        forecast,
        continuous_forecast=partial(forecast, 8400, 0),
    )
    assert result.continuous_on and not result.cycle_feasible
    assert result.cycle_peak_temperature is not None
    assert result.cycle_peak_temperature <= 22.6
    observation = WarmFloorObservation(1200, 22.2, 22, 900, 0, continuous_on=True)
    assert advance_warm_floor(observation, phase).maintenance_on
    assert not advance_warm_floor(
        replace(observation, blocked=True), phase
    ).maintenance_on


def test_continuous_heat_waits_for_a_committed_off_phase_to_finish():
    phase = WarmFloorState(WarmFloorPhase.OFF, 0)
    observation = WarmFloorObservation(239, 22.1, 22, 900, 0, continuous_on=True)
    assert not advance_warm_floor(observation, phase).maintenance_on
    assert advance_warm_floor(
        replace(observation, now_monotonic=240), phase
    ).maintenance_on


def test_sustained_heat_that_would_overheat_keeps_the_safe_timed_plan():
    state = WarmFloorState(WarmFloorPhase.ON, 0)
    inputs = WarmFloorThermalInput(22.2, 22, slope_kelvin_per_min=-0.01)
    result = balance_warm_floor_cycle(
        inputs,
        WarmFloorPrediction(WarmFloorProfile(900, 480, 1, 0.8, 0.17)),
        state,
        900,
        lambda on, off: ThermalCycle(22.03, 22.2, 22.05, 22.05),
        continuous_forecast=lambda: ThermalCycle(22.03, 23.0, 22.03, 23.0),
    )
    assert not result.continuous_on
    assert result.profile.off_seconds >= 240
    assert result.cycle_peak_temperature == pytest.approx(22.2)


def test_floor_pulses_cannot_raise_the_episode_forecast_bound():
    phase = WarmFloorState(WarmFloorPhase.OFF, 0)
    prediction = WarmFloorPrediction(WarmFloorProfile(240, 600, 1, 0.8, 0.17))
    inputs = WarmFloorThermalInput(24, 22, report_threshold_kelvin=0.1)

    def forecast(on, off):
        return ThermalCycle(24, 24.08, 24, 24, 25, 0.3)

    first = balance_warm_floor_cycle(inputs, prediction, phase, 4500, forecast)
    second = balance_warm_floor_cycle(
        replace(inputs, room_temperature=24.08),
        prediction,
        phase,
        4800,
        forecast,
        room_ceiling=first.room_maintenance_ceiling,
    )
    assert first.room_maintenance_ceiling == pytest.approx(24.1)
    assert second.room_maintenance_ceiling == first.room_maintenance_ceiling

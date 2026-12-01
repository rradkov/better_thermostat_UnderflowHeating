"""Complete cycles use the live BT plant, including delayed ON and OFF edges."""

from collections import deque
from functools import partial

import numpy as np
import pytest

from custom_components.better_thermostat.core.warm_floor import (
    ThermalCycle,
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
from tests.unit.test_warm_floor_proactive import model


def plan(
    controller,
    *,
    room=22.3,
    on=420,
    off=600,
    elapsed=0,
    starting_on=False,
    level="level_2",
):
    inputs = WarmFloorThermalInput(room, 22, slope_kelvin_per_min=-0.015, level=level)
    phase = WarmFloorState(WarmFloorPhase.ON if starting_on else WarmFloorPhase.OFF, 0)
    predict = partial(
        controller.thermal_cycle,
        room_temperature=room,
        outdoor_temperature=5,
        starting_on=starting_on,
        elapsed_seconds=elapsed,
        response_seconds=7200,
        already_heating=starting_on,
    )
    baseline = WarmFloorPrediction(WarmFloorProfile(on, off, 1, 0.8, 0.17))
    return balance_warm_floor_cycle(inputs, baseline, phase, elapsed, predict), predict


@pytest.mark.parametrize("tau,delay", [(3, 0), (15, 180), (90, 900)])
@pytest.mark.parametrize("level", ["auto", "level_1", "level_2", "level_3"])
def test_complete_cycle_recovers_reserve_for_varied_installations(tau, delay, level):
    controller = model(tau=tau, delay=delay, room=22.4, emitter=32)
    result, forecast = plan(controller, room=22.4, level=level, elapsed=600)
    actual = forecast(result.profile.on_seconds, result.profile.off_seconds)
    assert result.cycle_source == "bt_mpc_v2_cycle"
    assert result.cycle_feasible
    assert actual.minimum_after_on >= 22.17
    assert actual.maximum <= 22.6
    assert result.profile.on_seconds >= 240
    assert result.profile.off_seconds >= 240
    assert result.profile.off_seconds <= 600


@pytest.mark.parametrize("delay", [0, 180, 900])
@pytest.mark.parametrize("starting_on", [False, True])
def test_native_cycle_matches_independent_delayed_command_replay(delay, starting_on):
    controller = model(delay=delay, room=23)
    before = controller.export_snapshot()
    result = controller.thermal_cycle(
        600,
        300,
        room_temperature=23,
        outdoor_temperature=5,
        starting_on=starting_on,
        elapsed_seconds=120,
        response_seconds=900,
        already_heating=starting_on,
    )
    wait = 0 if starting_on else 180
    end_on = wait + (480 if starting_on else 600)
    end_off = end_on + 300
    physical = np.array([23.0, 23.0])
    queue = deque([float(starting_on)] * (delay // 60))
    ending = 23.0
    samples = [23.0]
    after = []
    for now in range(0, end_off + 900, 60):
        command = float(wait <= now < end_on or now >= end_off)
        queue.append(command)
        physical = controller.plant_fine.propagate(physical, queue.popleft(), 5, 60)
        samples.append(float(physical[0]))
        if now + 60 >= end_on:
            after.append(float(physical[0]))
        if now + 60 == end_off:
            ending = float(physical[0])
    assert result.minimum == pytest.approx(min(samples))
    coast = np.array([23.0, 23.0])
    coast_queue = deque([float(starting_on)] * (delay // 60))
    coast_samples = [23.0]
    for now in range(0, end_off + 900, 60):
        coast_queue.append(float(wait <= now < end_on))
        coast = controller.plant_fine.propagate(coast, coast_queue.popleft(), 5, 60)
        coast_samples.append(float(coast[0]))
    assert result.maximum == pytest.approx(max(coast_samples))
    assert result.minimum_after_on == pytest.approx(min(after))
    assert result.end_temperature == pytest.approx(ending)
    assert controller.export_snapshot() == before


def test_high_surplus_does_not_require_a_balanced_duty_while_headroom_is_available():
    result, _ = plan(model(room=26, emitter=26), room=26)
    assert result.emitter_waiting_for_headroom
    assert not result.maintenance_needed


def test_inadequate_capacity_is_reported_without_selecting_an_oversized_failed_trial():
    result, _ = plan(model(room=22.3, gain=0.5, water=25))
    assert result.cycle_feasible is False
    assert result.profile.off_seconds == 240
    assert result.profile.on_seconds >= 240


def test_current_on_elapsed_time_is_not_mistaken_for_future_heating():
    result, _ = plan(
        model(tau=90, water=35, room=22.3), on=1200, elapsed=1000, starting_on=True
    )
    assert result.profile.on_seconds > 1200
    assert result.maintenance_needed


def test_slow_low_power_cycle_recovers_after_an_unavoidable_initial_dip_without_on_cap():
    result, forecast = plan(model(tau=90, water=35, room=22.3))
    actual = forecast(result.profile.on_seconds, result.profile.off_seconds)
    assert result.profile.on_seconds > 720
    assert actual.minimum_after_on >= 22.0
    assert actual.maximum <= 22.6
    assert actual.minimum < 22
    assert result.cycle_feasible is False


def test_thermal_cycle_solver_does_not_override_real_warming_or_normal_heating():
    def forbidden(on, off):
        raise AssertionError("must not forecast a maintenance cycle")

    for room, slope in [(23, 0.02), (21.9, -0.01)]:
        prediction = WarmFloorPrediction(WarmFloorProfile(420, 600, 1, 0.8, 0.17))
        result = balance_warm_floor_cycle(
            WarmFloorThermalInput(room, 22, slope_kelvin_per_min=slope),
            prediction,
            WarmFloorState(),
            0,
            forbidden,
        )
        assert result is prediction


def test_search_can_bracket_a_safe_cycle_before_an_overheating_trial():
    def forecast(on, off):
        return ThermalCycle(22.2, 22 + on / 5000, 22 + on / 10000, 22 + on / 10000)

    prediction = WarmFloorPrediction(WarmFloorProfile(240, 600, 1, 0.8, 0.17))
    result = balance_warm_floor_cycle(
        WarmFloorThermalInput(22.3, 22),
        prediction,
        WarmFloorState(WarmFloorPhase.OFF, 0),
        900,
        forecast,
    )
    assert result.cycle_feasible
    assert result.profile.on_seconds > 720
    assert result.maintenance_needed


def test_stored_heat_that_cannot_fit_a_minimum_pulse_does_not_extend_on():
    result, _ = plan(model(room=22.3, emitter=40))
    assert result.profile.on_seconds == 240
    assert result.cycle_feasible is False


def test_no_cycle_can_recover_the_reserve_without_overheating():
    def forecast(on, off):
        return ThermalCycle(22.2, 22.3 + on / 5000, 22 + on / 10000, 22 + on / 10000)

    prediction = WarmFloorPrediction(WarmFloorProfile(420, 600, 1, 0.8, 0.17))
    result = balance_warm_floor_cycle(
        WarmFloorThermalInput(22.3, 22), prediction, WarmFloorState(), 0, forecast
    )
    assert result.cycle_feasible is False
    assert result.profile.on_seconds >= 240
    assert result.profile.off_seconds == 240


@pytest.mark.parametrize("tau,delay", [(3, 0), (90, 900)])
def test_repeated_complete_cycles_hold_a_room_with_transport_and_coarse_readings(
    tau, delay
):
    controller = model(tau=tau, delay=delay, room=22.4, emitter=30)
    physical = np.array([22.4, 30.0])
    state = WarmFloorState(WarmFloorPhase.OFF, 0)
    queue = deque([0.0] * (delay // 60))
    applied = 0.0
    previous = 22.4
    temperatures = []
    starts = []
    for minute in range(180):
        room = round(float(physical[0]) * 10) / 10
        controller.kalman.x_hat = physical.copy()
        thermal = WarmFloorThermalInput(
            room,
            22,
            slope_kelvin_per_min=room - previous,
            short_average=room,
            slow_slope_kelvin_per_min=-0.015,
            heat_loss=0.02,
            heating_power=0.02,
            report_threshold_kelvin=0.1,
        )
        prediction = predict_warm_floor(
            thermal,
            WarmFloorProfile(240, 3600, 1, 0.8, 0.17),
            state,
            minute * 60,
            reported_heating=bool(applied),
            response=controller.thermal_response(
                room, 5, already_heating=bool(applied)
            ),
        )
        prediction = balance_warm_floor_cycle(
            thermal,
            prediction,
            state,
            minute * 60,
            partial(
                controller.thermal_cycle,
                room_temperature=room,
                outdoor_temperature=5,
                starting_on=state.phase is WarmFloorPhase.ON,
                elapsed_seconds=max(0, minute * 60 - (state.started_monotonic or 0)),
                response_seconds=7200,
                already_heating=bool(applied),
            ),
        )
        decision = advance_warm_floor(
            WarmFloorObservation(
                minute * 60,
                room,
                22,
                prediction.profile.on_seconds,
                prediction.profile.off_seconds,
                reported_heating=bool(applied),
                surplus_warming=room > previous,
                maintenance_needed=prediction.maintenance_needed,
            ),
            state,
        )
        if decision.maintenance_on and state.phase is WarmFloorPhase.OFF:
            starts.append(room)
        queue.append(float(decision.maintenance_on))
        applied = queue.popleft()
        physical = controller.plant_fine.propagate(physical, applied, 5, 60)
        temperatures.append(float(physical[0]))
        previous = room
        state = decision.state
    assert starts and all(room > 22 for room in starts)
    assert min(temperatures) >= 21.9
    assert max(temperatures) <= 23.6

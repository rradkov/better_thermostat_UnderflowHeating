"""Anticipation uses the live BT plant without advancing its learned state."""

from collections import deque
import copy
from dataclasses import replace

import numpy as np
import pytest

from custom_components.better_thermostat.core.warm_floor import (
    WarmFloorObservation,
    WarmFloorPhase,
    WarmFloorProfile,
    WarmFloorState,
    WarmFloorThermalInput,
    advance_warm_floor,
)
from custom_components.better_thermostat.core.warm_floor_prediction import (
    predict_warm_floor,
)
from custom_components.better_thermostat.utils.calibration.mpc_v2 import (
    MpcV2Controller,
    MpcV2Params,
)
from custom_components.better_thermostat.utils.calibration.mpc_v2_internals.plant import (
    PlantParams,
)


def model(*, tau=15, delay=0, room=22.5, emitter=None, gain=3, water=45):
    controller = MpcV2Controller(
        replace(
            MpcV2Params(),
            plant=PlantParams(
                tau_room_min=480,
                tau_rad_min=tau,
                T_water=water,
                gain_heater=gain,
                coupling_rad_room=2,
                valve_command_delay_s=delay,
            ),
        )
    )
    controller.step(0, room, 22, 5)
    controller.kalman.x_hat = np.array([room, room if emitter is None else emitter])
    controller.dob.D_hat_K_per_min = 0
    return controller


def forecast(controller, *, room=22.5, now=900, phase=None, **changes):
    inputs = WarmFloorThermalInput(
        room,
        22,
        slope_kelvin_per_min=-0.035,
        slow_slope_kelvin_per_min=-0.015,
        heat_loss=0.02,
        heating_power=0.02,
        report_threshold_kelvin=0.1,
    )
    return predict_warm_floor(
        replace(inputs, **changes),
        WarmFloorProfile(240, 3600, 0.5, 0.7, 0.15),
        phase or WarmFloorState(WarmFloorPhase.OFF, 0),
        now,
        reported_heating=False,
        response=controller.thermal_response(room, 5),
    )


@pytest.mark.parametrize("short", [-0.0528, -0.5, float("nan"), float("inf")])
def test_sensor_step_cannot_cancel_other_valid_bt_estimates(short):
    result = predict_warm_floor(
        WarmFloorThermalInput(
            22.2,
            22,
            slope_kelvin_per_min=short,
            slow_slope_kelvin_per_min=-0.0188,
            heat_loss=0.0135,
            heating_power=0.01,
        ),
        WarmFloorProfile(240, 3600, 0.5, 0.7, 0.15),
        WarmFloorState(WarmFloorPhase.OFF, 0),
        900,
        reported_heating=False,
    )
    assert result.response_lead_minutes is not None
    assert result.timing_slope_kelvin_per_min == -0.0188
    assert result.maintenance_needed


def test_missing_slow_trend_still_uses_valid_bt_idle_loss_after_a_sharp_step():
    result = predict_warm_floor(
        WarmFloorThermalInput(22.1, 22, slope_kelvin_per_min=-0.06, heat_loss=0.01),
        WarmFloorProfile(240, 3600, 1, 0.7, 0.15),
        WarmFloorState(WarmFloorPhase.OFF, 0),
        900,
        reported_heating=False,
    )
    assert result.maintenance_needed
    assert result.timing_source == "bt_cooling_estimate"


def test_native_forecast_is_read_only_and_reuses_the_existing_plant():
    controller = model(delay=150)
    before = copy.deepcopy(controller.export_snapshot())
    plant = controller.plant_fine
    response = controller.thermal_response(22.7, 5)
    assert controller.export_snapshot() == before
    assert controller.plant_fine is plant
    assert response is not None
    assert response.coast[0] == response.heating[0] == 22.7
    assert response.coast[2] == pytest.approx(response.heating[2])
    assert response.heating[10] > response.coast[10]


@pytest.mark.parametrize("tau,delay", [(3, 0), (15, 150), (90, 900)])
@pytest.mark.parametrize("level", ["auto", "level_1", "level_2", "level_3"])
def test_varied_installations_start_before_the_target_and_keep_phase_minimums(
    tau, delay, level
):
    result = forecast(model(tau=tau, delay=delay), level=level)
    assert result.response_source == "bt_mpc_v2_plant"
    assert result.forecast_source == "bt_mpc_v2_coast"
    assert result.minutes_to_target is not None
    assert result.profile.off_seconds >= 240
    assert result.profile.on_seconds >= 240
    assert (result.profile.off_seconds - 900) / 60 < result.minutes_to_target
    if result.maintenance_needed:
        decision = advance_warm_floor(
            WarmFloorObservation(
                900,
                22.5,
                22,
                result.profile.on_seconds,
                result.profile.off_seconds,
                reported_heating=False,
                maintenance_needed=result.maintenance_needed,
            ),
            WarmFloorState(WarmFloorPhase.OFF, 0),
        )
        assert decision.maintenance_on


def test_a_slow_emitter_starts_earlier_and_runs_longer_than_a_fast_emitter():
    fast = forecast(model(tau=3))
    slow = forecast(model(tau=90, delay=900))
    assert slow.response_lead_minutes is not None
    assert fast.response_lead_minutes is not None
    assert slow.response_lead_minutes > fast.response_lead_minutes
    assert slow.profile.off_seconds < fast.profile.off_seconds
    assert slow.profile.on_seconds > 12 * 60
    assert slow.maintenance_needed


def test_an_on_phase_is_not_cut_before_the_model_arrests_the_fall():
    result = forecast(
        model(tau=90), now=1200, phase=WarmFloorState(WarmFloorPhase.ON, 0)
    )
    assert result.profile.on_seconds > 1200
    assert result.maintenance_needed
    assert not result.advanced_start


def test_insufficient_model_capacity_is_not_a_fictitious_two_hour_response_delay():
    result = forecast(model(gain=0.5, water=25), room=22.2)
    assert result.heating_response_limited
    assert result.forecast_source == "bt_mpc_v2_coast"
    assert result.response_source == "bt_heating_power_allowance"
    assert result.response_lead_minutes == 9
    assert result.profile.on_seconds == 9 * 60
    assert result.maintenance_needed


def test_large_surplus_and_real_warming_still_prevent_a_new_pulse():
    controller = model(room=26, emitter=35)
    surplus = forecast(controller, room=26)
    assert not surplus.maintenance_needed
    warming = forecast(controller, room=26, slope_kelvin_per_min=0.01)
    assert not warming.maintenance_needed


def test_hot_emitter_and_lagging_disturbance_do_not_override_observed_cooling():
    controller = model(emitter=40)
    result = forecast(controller, room=22.1)
    assert result.response_lead_minutes is not None
    assert result.response_lead_minutes >= 4
    assert result.maintenance_needed


def test_new_phase_has_no_invented_elapsed_time():
    result = forecast(model(tau=90), phase=WarmFloorState())
    assert not result.maintenance_needed
    assert result.minutes_to_target is not None
    assert result.profile.off_seconds >= 240


def test_missing_or_invalid_native_model_is_not_created_for_forecasting():
    assert MpcV2Controller(MpcV2Params()).thermal_response(22, 5) is None
    controller = model()
    assert controller.thermal_response(float("nan"), 5) is None
    assert controller.thermal_response(22, float("inf")) is None
    response = controller.thermal_response(22, 5, already_heating=True)
    limited = controller.thermal_response(22, 5, max_opening_fraction=0.2)
    assert response is not None and limited is not None
    assert response.heating[-1] > limited.heating[-1]


@pytest.mark.parametrize("tau,delay", [(3, 0), (15, 180), (90, 900)])
@pytest.mark.parametrize("sensor_step", [0.1, 0.5])
def test_closed_loop_anticipates_a_cooling_room_with_fast_or_slow_emitters(
    tau, delay, sensor_step
):
    controller = model(tau=tau, delay=delay, room=23.5)
    physical = np.array([23.5, 23.5])
    state = WarmFloorState(WarmFloorPhase.OFF, 0)
    in_flight = deque([0.0] * (delay // 60))
    last_room = 23.5
    starts = []
    temperatures = []
    applied = 0.0
    for minute in range(240):
        room = round(float(physical[0]) / sensor_step) * sensor_step
        controller.kalman.x_hat = physical.copy()
        inputs = WarmFloorThermalInput(
            room,
            22,
            slope_kelvin_per_min=room - last_room,
            slow_slope_kelvin_per_min=-0.015,
            heat_loss=0.02,
            heating_power=0.02,
            report_threshold_kelvin=sensor_step,
            short_average=room,
        )
        response = controller.thermal_response(room, 5, already_heating=bool(applied))
        predicted = predict_warm_floor(
            inputs,
            WarmFloorProfile(240, 3600, 0.5, 0.7, 0.15),
            state,
            minute * 60,
            reported_heating=bool(applied),
            response=response,
        )
        decision = advance_warm_floor(
            WarmFloorObservation(
                minute * 60,
                room,
                22,
                predicted.profile.on_seconds,
                predicted.profile.off_seconds,
                reported_heating=bool(applied),
                maintenance_needed=predicted.maintenance_needed,
                surplus_warming=room > last_room,
            ),
            state,
        )
        if decision.maintenance_on and state.phase is WarmFloorPhase.OFF:
            starts.append(room)
        command = float(decision.maintenance_on)
        state = decision.state
        in_flight.append(command)
        applied = in_flight.popleft()
        physical = controller.plant_fine.propagate(physical, applied, 5, 60)
        temperatures.append(float(physical[0]))
        last_room = room
    assert starts and all(room > 22 for room in starts)
    assert min(temperatures) >= 21.9

"""Maintenance failures adapt policy using feedback and BT's existing estimates."""

from dataclasses import replace

import pytest

from custom_components.better_thermostat.core.warm_floor import (
    WarmFloorObservation,
    WarmFloorPhase,
    WarmFloorProfile,
    WarmFloorState,
    WarmFloorThermalInput,
    advance_warm_floor,
    maintenance_warming,
)
from custom_components.better_thermostat.core.warm_floor_policy import (
    FloorReport,
    WarmFloorPolicyState,
    advance_warm_floor_policy,
)
from custom_components.better_thermostat.core.warm_floor_prediction import (
    predict_warm_floor,
)

LEVELS = ["auto", "level_1", "level_2", "level_3"]


def thermal(room=22.3, level="auto", power=0.014):
    return WarmFloorThermalInput(
        room,
        22,
        short_average=room - 0.01,
        slope_kelvin_per_min=0.002,
        slow_slope_kelvin_per_min=0.004,
        heat_loss=0.0076,
        heating_power=power,
        level=level,
        report_threshold_kelvin=0.5,
    )


def observed(level="auto", power=0.014):
    return advance_warm_floor_policy(
        thermal(level=level, power=power),
        WarmFloorPolicyState(),
        FloorReport(1000, 22.3),
        reported_heating=True,
        maintenance_active=True,
    )


@pytest.mark.parametrize("level", LEVELS)
@pytest.mark.parametrize("power", [0.001, 0.014, 0.08])
def test_a_failed_attempt_survives_normal_recovery_and_residual_warming(level, power):
    initial = observed(level, power)
    failed = advance_warm_floor_policy(
        thermal(21.8, level, power),
        initial.state,
        FloorReport(2600, 21.8),
        eligible=False,
        reported_heating=False,
        maintenance_active=True,
    )
    assert failed.reason == "normal_heating"
    assert failed.state.retained_intensity is not None
    assert failed.state.retained_intensity >= 0.8
    recovered = advance_warm_floor_policy(
        thermal(level=level, power=power),
        failed.state,
        FloorReport(5000, 22.3),
        reported_heating=True,
        maintenance_active=False,
    )
    assert recovered.state.retained_intensity == failed.state.retained_intensity
    assert recovered.profile.intensity >= failed.state.retained_intensity
    assert recovered.profile.on_seconds >= initial.profile.on_seconds
    assert recovered.profile.off_seconds <= initial.profile.off_seconds


def test_each_confirmed_failed_attempt_strengthens_once():
    decision = observed()
    floors = []
    for index in range(3):
        stamp = 2000 + 3000 * index
        failed = advance_warm_floor_policy(
            thermal(21.8),
            decision.state,
            FloorReport(stamp, 21.8),
            eligible=False,
            reported_heating=False,
            maintenance_active=True,
        )
        floor = failed.state.retained_intensity
        assert floor is not None
        floors.append(floor)
        repeated = advance_warm_floor_policy(
            thermal(21.8),
            failed.state,
            FloorReport(stamp, 21.8),
            eligible=False,
            reported_heating=True,
            maintenance_active=False,
        )
        assert repeated.state.retained_intensity == floor
        decision = advance_warm_floor_policy(
            thermal(),
            repeated.state,
            FloorReport(stamp + 1000, 22.3),
            reported_heating=True,
            maintenance_active=True,
        )
    assert floors == pytest.approx([0.8, 0.85, 0.9])


@pytest.mark.parametrize("feedback,active", [(None, True), (False, False)])
def test_missing_feedback_and_unowned_cycles_cannot_teach_a_failure(feedback, active):
    initial = observed()
    result = advance_warm_floor_policy(
        thermal(21.8),
        initial.state,
        FloorReport(2600, 21.8),
        eligible=False,
        reported_heating=feedback,
        maintenance_active=active,
    )
    assert result.state.retained_intensity is None


def test_cold_start_does_not_create_a_maintenance_failure():
    result = advance_warm_floor_policy(
        thermal(21.8),
        WarmFloorPolicyState(),
        FloorReport(2600, 21.8),
        eligible=False,
        reported_heating=True,
        maintenance_active=True,
    )
    assert result.state.retained_intensity is None


def test_failed_attempt_does_not_heat_a_room_with_a_large_solar_surplus():
    phase = WarmFloorState(WarmFloorPhase.OFF, 0)
    warm = replace(thermal(25), short_average=25, report_threshold_kelvin=0.5)
    profile = WarmFloorProfile(240, 3600, 1, 0.8, 0.17)
    forecast = predict_warm_floor(warm, profile, phase, 36000, reported_heating=False)
    assert not forecast.maintenance_needed
    decision = advance_warm_floor(
        WarmFloorObservation(
            36000,
            25,
            22,
            240,
            forecast.profile.off_seconds,
            maintenance_needed=forecast.maintenance_needed,
        ),
        phase,
    )
    assert decision.reason == "thermal_reserve"
    assert not decision.maintenance_on
    assert decision.state.started_monotonic == 0


def test_old_positive_filter_tail_cannot_hide_a_due_model_budget():
    inputs = thermal()
    assert not maintenance_warming(inputs)
    phase = WarmFloorState(WarmFloorPhase.OFF, 0)
    forecast = predict_warm_floor(
        inputs,
        WarmFloorProfile(600, 3600, 1, 0.8, 0.17),
        phase,
        900,
        reported_heating=False,
    )
    assert forecast.maintenance_needed
    assert forecast.profile.off_seconds < 900
    assert forecast.timing_source == "bt_cooling_estimate"


def test_new_material_rise_still_prevents_early_heating():
    inputs = replace(thermal(), short_average=22.0)
    assert maintenance_warming(inputs)
    prediction = predict_warm_floor(
        inputs,
        WarmFloorProfile(600, 3600, 1, 0.8, 0.17),
        WarmFloorState(WarmFloorPhase.OFF, 0),
        900,
        reported_heating=False,
    )
    assert not prediction.maintenance_needed


@pytest.mark.parametrize("loss", [None, 0.001])
def test_a_fast_real_rise_is_not_dismissed_as_a_small_filter_gap(loss):
    inputs = replace(thermal(), heat_loss=loss, slope_kelvin_per_min=0.03)
    assert maintenance_warming(inputs)


def test_confirmed_stability_can_taper_the_retained_failure_response():
    failed = advance_warm_floor_policy(
        thermal(21.8),
        observed().state,
        FloorReport(2600, 21.8),
        eligible=False,
        reported_heating=False,
        maintenance_active=True,
    )
    state = failed.state
    for stamp in (3500, 4400, 5300, 6200):
        result = advance_warm_floor_policy(
            replace(thermal(22), slope_kelvin_per_min=0, slow_slope_kelvin_per_min=0),
            state,
            FloorReport(stamp, 22),
        )
        state = result.state
    assert state.retained_intensity == pytest.approx(0.75)


@pytest.mark.parametrize("changes", [{"target_temperature": 23}, {"level": "level_1"}])
def test_a_user_target_or_preset_change_discards_failed_cycle_memory(changes):
    failed = advance_warm_floor_policy(
        thermal(21.8),
        observed().state,
        FloorReport(2600, 21.8),
        eligible=False,
        reported_heating=False,
        maintenance_active=True,
    )
    result = advance_warm_floor_policy(
        replace(thermal(), **changes), failed.state, None
    )
    assert result.state.retained_intensity is None

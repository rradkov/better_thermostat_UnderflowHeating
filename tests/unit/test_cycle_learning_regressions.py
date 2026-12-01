"""Completed device cycles must survive a temperature-triggered restart."""

from datetime import UTC, datetime, timedelta

from homeassistant.components.climate.const import HVACAction
import pytest

from custom_components.better_thermostat.utils.thermal_learning import (
    HeatingPowerTracker,
    HeatLossTracker,
)

NOW = datetime(2026, 1, 1, tzinfo=UTC)


@pytest.mark.parametrize("minutes,drop", [(27, 0.5), (11, 0.1), (3, 0.2), (60, 0.2)])
def test_restart_reading_closes_the_observed_idle_drop(minutes, drop):
    tracker = HeatLossTracker(heat_loss_rate=0.0064)
    tracker.update(22.3, HVACAction.IDLE, NOW)
    tracker.update(22.3, HVACAction.IDLE, NOW + timedelta(minutes=minutes / 2))
    result = tracker.update(
        22.3 - drop, HVACAction.HEATING, NOW + timedelta(minutes=minutes)
    )
    assert result.cycle_result is not None
    assert len(tracker.cycles) == 1
    assert tracker.cycles[-1]["rate"] == pytest.approx(drop / minutes, abs=0.00001)
    tracker.update(
        22.3 - drop, HVACAction.HEATING, NOW + timedelta(minutes=minutes + 1)
    )
    assert len(tracker.cycles) == 1


@pytest.mark.parametrize("pause,window", [(True, False), (False, True)])
def test_a_blocked_boundary_cannot_teach_idle_losses(pause, window):
    tracker = HeatLossTracker(heat_loss_rate=0.0064)
    tracker.update(22.3, HVACAction.IDLE, NOW)
    tracker.update(
        21.8,
        HVACAction.HEATING,
        NOW + timedelta(minutes=27),
        learning_paused=pause,
        window_open=window,
    )
    assert not tracker.cycles
    assert tracker.heat_loss_rate == 0.0064


@pytest.mark.parametrize("minutes", [4, 20, 60])
@pytest.mark.parametrize("restart_temperature", [21.8, 22.3])
def test_new_heating_preserves_the_previous_observed_peak(minutes, restart_temperature):
    tracker = HeatingPowerTracker(heating_power=0.03)
    tracker.update(21.8, HVACAction.HEATING, NOW, heat_target_temperature=22)
    tracker.update(
        22.3,
        HVACAction.IDLE,
        NOW + timedelta(minutes=minutes),
        heat_target_temperature=22,
    )
    result = tracker.update(
        restart_temperature,
        HVACAction.HEATING,
        NOW + timedelta(minutes=minutes + 10),
        heat_target_temperature=22,
    )
    assert result.cycle_result is not None
    assert len(tracker.cycles) == 1
    assert tracker.cycles[-1]["delta_kelvin"] == 0.5
    assert tracker.start is not None
    assert tracker.start.temperature == restart_temperature
    assert tracker.end is None


def test_pausing_on_restart_does_not_finalize_a_learning_attempt():
    tracker = HeatingPowerTracker()
    tracker.update(21.8, HVACAction.HEATING, NOW, heat_target_temperature=22)
    tracker.update(
        22.3, HVACAction.IDLE, NOW + timedelta(minutes=10), heat_target_temperature=22
    )
    tracker.update(
        21.8,
        HVACAction.HEATING,
        NOW + timedelta(minutes=20),
        heat_target_temperature=22,
        learning_paused=True,
    )
    assert not tracker.cycles


@pytest.mark.parametrize(
    "heating_minutes,cooling_minutes", [(4, 8), (40, 27), (90, 60)]
)
def test_repeated_coarse_cycles_update_both_shared_learners(
    heating_minutes, cooling_minutes
):
    gain = HeatingPowerTracker(heating_power=0.03)
    loss = HeatLossTracker(heat_loss_rate=0.003)
    stamp = NOW
    for _ in range(5):
        gain.update(21.8, HVACAction.HEATING, stamp, heat_target_temperature=22)
        loss.update(21.8, HVACAction.HEATING, stamp)
        stamp += timedelta(minutes=heating_minutes)
        gain.update(22.3, HVACAction.IDLE, stamp, heat_target_temperature=22)
        loss.update(22.3, HVACAction.IDLE, stamp)
        stamp += timedelta(minutes=cooling_minutes)
    gain.update(21.8, HVACAction.HEATING, stamp, heat_target_temperature=22)
    loss.update(21.8, HVACAction.HEATING, stamp)
    assert len(gain.cycles) == len(loss.cycles) == 5
    assert loss.heat_loss_rate > 0.003


@pytest.mark.parametrize(
    "initial_gain,heating_minutes,longer", [(0.0359, 40, True), (0.001, 4, False)]
)
def test_native_cycle_learning_changes_duty_in_the_measured_direction(
    initial_gain, heating_minutes, longer
):
    from custom_components.better_thermostat.core.warm_floor import (
        WarmFloorThermalInput,
        profile_for_intensity,
    )

    gain = HeatingPowerTracker(heating_power=initial_gain)
    loss = HeatLossTracker(heat_loss_rate=0.003)
    before = profile_for_intensity(
        WarmFloorThermalInput(
            22, 22, heating_power=gain.heating_power, heat_loss=loss.heat_loss_rate
        ),
        0.8,
        1,
    )
    stamp = NOW
    for _ in range(5):
        gain.update(21.8, HVACAction.HEATING, stamp, heat_target_temperature=22)
        loss.update(21.8, HVACAction.HEATING, stamp)
        stamp += timedelta(minutes=heating_minutes)
        gain.update(22.3, HVACAction.IDLE, stamp, heat_target_temperature=22)
        loss.update(22.3, HVACAction.IDLE, stamp)
        stamp += timedelta(minutes=27)
    gain.update(21.8, HVACAction.HEATING, stamp, heat_target_temperature=22)
    loss.update(21.8, HVACAction.HEATING, stamp)
    after = profile_for_intensity(
        WarmFloorThermalInput(
            22, 22, heating_power=gain.heating_power, heat_loss=loss.heat_loss_rate
        ),
        0.8,
        1,
    )
    assert (after.on_seconds > before.on_seconds) is longer
    assert after.off_seconds < before.off_seconds

"""Choose maintenance timings by querying BT's existing thermal plant."""

from collections.abc import Callable
from dataclasses import replace

from .warm_floor import (
    MIN_PHASE_SECONDS,
    TEMPERATURE_NOISE,
    ThermalCycle,
    WarmFloorPhase,
    WarmFloorState,
    WarmFloorThermalInput,
    maintenance_rising,
    reporting_uncertainty,
)
from .warm_floor_prediction import WarmFloorPrediction


def balance_warm_floor_cycle(
    inputs: WarmFloorThermalInput,
    prediction: WarmFloorPrediction,
    phase: WarmFloorState,
    now: float,
    forecast: Callable[[float, float], ThermalCycle],
) -> WarmFloorPrediction:
    """Recover the reserve across ON, OFF and the next heating response.

    Search only timings; all temperature dynamics come from the supplied BT
    plant. Shorten the pause before adding heat, and reject longer impulses
    that would exceed the available comfort headroom. Search iterations bound
    computation, not the permitted ON duration. An infeasible model is reported
    explicitly rather than presenting a failed trial as an adequate cycle.
    """
    if (
        maintenance_rising(inputs)
        or inputs.room_temperature < inputs.target_temperature
    ):
        return prediction
    profile = prediction.profile
    floor = inputs.target_temperature + profile.reserve_kelvin
    ceiling = max(inputs.room_temperature, floor) + max(
        TEMPERATURE_NOISE, reporting_uncertainty(inputs)
    )
    on, off = profile.on_seconds, profile.off_seconds
    elapsed = (
        max(0.0, now - phase.started_monotonic)
        if phase.started_monotonic is not None
        else 0.0
    )
    initial = forecast(on, off)
    selected = initial

    def adequate(cycle: ThermalCycle) -> bool:
        return cycle.minimum_after_on >= floor and cycle.maximum <= ceiling

    if not adequate(selected) or selected.minimum < inputs.target_temperature:
        off = MIN_PHASE_SECONDS
        selected = forecast(on, off)
        if adequate(selected):
            # Keep the longest safe pause for this impulse.
            low, high = off, profile.off_seconds
            for _ in range(8):
                trial_off = (low + high) / 2
                trial = forecast(on, trial_off)
                if adequate(trial) and trial.minimum >= inputs.target_temperature:
                    low, selected = trial_off, trial
                else:
                    high = trial_off
            off = low
        else:
            # Emitter response can require far more than twelve minutes. A
            # failed/overheating trial never becomes the selected duration.
            low = max(
                MIN_PHASE_SECONDS, elapsed if phase.phase is WarmFloorPhase.ON else 0.0
            )
            minimum_trial = forecast(low, off)
            if adequate(minimum_trial):
                on, selected = low, minimum_trial
            elif minimum_trial.maximum > ceiling:
                on, selected = low, minimum_trial
            else:
                on, selected = _extend_cycle(
                    forecast, low, on, off, floor, ceiling, selected
                )
    # Shortening OFF is inappropriate when stored emitter heat already exceeds
    # the comfort headroom. Restore the pause and try the minimum impulse; if
    # even that overheats, defer OFF-to-ON or finish an existing ON's minimum.
    defer = False
    if selected.maximum > ceiling:
        off = profile.off_seconds
        on = max(
            MIN_PHASE_SECONDS, elapsed if phase.phase is WarmFloorPhase.ON else 0.0
        )
        selected = forecast(on, off)
        defer = selected.maximum > ceiling
        if not defer and not adequate(selected):
            on, selected = _extend_cycle(
                forecast, on, on, off, floor, ceiling, selected
            )
    shortened = off < profile.off_seconds
    needed = not defer and (
        prediction.maintenance_needed
        or (shortened and phase.phase is WarmFloorPhase.OFF and elapsed >= off)
    )
    return replace(
        prediction,
        profile=replace(profile, on_seconds=on, off_seconds=off),
        maintenance_needed=needed,
        advanced_start=prediction.advanced_start or shortened,
        cycle_min_temperature=selected.minimum,
        cycle_end_temperature=selected.end_temperature,
        cycle_peak_temperature=selected.maximum,
        cycle_feasible=adequate(selected)
        and selected.minimum >= inputs.target_temperature,
        cycle_adjusted=shortened or on != profile.on_seconds,
        cycle_source="bt_mpc_v2_cycle",
    )


def _extend_cycle(
    forecast: Callable[[float, float], ThermalCycle],
    low: float,
    original_on: float,
    off: float,
    floor: float,
    ceiling: float,
    selected: ThermalCycle,
) -> tuple[float, ThermalCycle]:
    """Bracket the least heat that replenishes the reserve without overshoot."""
    on = original_on
    for _ in range(12):
        high = max(original_on, low + MIN_PHASE_SECONDS, low * 1.5)
        trial = forecast(high, off)
        if trial.maximum > ceiling or trial.minimum_after_on >= floor:
            for _ in range(8):
                middle = (low + high) / 2
                candidate = forecast(middle, off)
                if candidate.minimum_after_on >= floor:
                    high, trial = middle, candidate
                else:
                    low = middle
            if trial.minimum_after_on >= floor and trial.maximum <= ceiling:
                on, selected = high, trial
            break
        low = high
    return on, selected

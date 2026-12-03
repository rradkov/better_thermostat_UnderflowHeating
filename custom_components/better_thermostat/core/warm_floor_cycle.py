"""Choose maintenance timings by querying BT's existing thermal plant."""

from collections.abc import Callable
from dataclasses import replace

from .warm_floor import (
    MIN_PHASE_SECONDS,
    TEMPERATURE_NOISE,
    TREND_THRESHOLD,
    ThermalCycle,
    ThermalResponse,
    WarmFloorPhase,
    WarmFloorState,
    WarmFloorThermalInput,
    maintenance_rising,
    maintenance_trend,
    reporting_uncertainty,
)
from .warm_floor_prediction import WarmFloorPrediction

BASE_FORECAST_HEADROOM_KELVIN = 0.6


def balance_warm_floor_cycle(
    inputs: WarmFloorThermalInput,
    prediction: WarmFloorPrediction,
    phase: WarmFloorState,
    now: float,
    forecast: Callable[[float, float], ThermalCycle],
    *,
    maintain_emitter: bool = False,
    response: ThermalResponse | None = None,
    deferred_forecast: Callable[[float, float, float], ThermalCycle] | None = None,
    continuous_forecast: Callable[[], ThermalCycle] | None = None,
    room_ceiling: float | None = None,
    safety_ceiling: float = float("inf"),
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
    trend = maintenance_trend(inputs)
    near_cooling = (
        trend is not None
        and trend < -TREND_THRESHOLD
        and inputs.room_temperature <= floor + reporting_uncertainty(inputs)
    )
    if near_cooling:
        floor = max(floor, inputs.room_temperature)
    emitter_reserve = profile.reserve_kelvin if maintain_emitter else None
    # Bound additional warming from a maintenance episode. The measured
    # surplus itself must not veto an otherwise safe floor pulse.
    ceiling = max(
        inputs.target_temperature + BASE_FORECAST_HEADROOM_KELVIN,
        max(inputs.room_temperature, floor) + reporting_uncertainty(inputs),
    )
    if room_ceiling is not None:
        ceiling = min(ceiling, room_ceiling) if near_cooling else room_ceiling
    ceiling = min(ceiling, safety_ceiling)
    on, off = profile.on_seconds, profile.off_seconds
    elapsed = (
        max(0.0, now - phase.started_monotonic)
        if phase.started_monotonic is not None
        else 0.0
    )
    start_in = prediction.next_start_seconds
    emitter_wait = None
    if phase.phase is WarmFloorPhase.OFF and deferred_forecast is not None:
        emitter_wait = (
            _emitter_wait(response, profile.reserve_kelvin)
            if maintain_emitter
            else None
        )
        if emitter_wait is not None:
            start_in = (
                min(start_in, emitter_wait) if start_in is not None else emitter_wait
            )
        if near_cooling or prediction.maintenance_needed:
            room_wait = max(0.0, off - elapsed)
            start_in = min(start_in, room_wait) if start_in is not None else room_wait
        if start_in is not None:
            start_in = max(start_in, 0.0, MIN_PHASE_SECONDS - elapsed)
            original_forecast = deferred_forecast
            scheduled_wait = start_in

            def scheduled_forecast(heating: float, pause: float) -> ThermalCycle:
                return original_forecast(heating, pause, scheduled_wait)

            forecast = scheduled_forecast
    initial = forecast(on, off)
    selected = initial

    def adequate(cycle: ThermalCycle) -> bool:
        return _recovers(cycle, floor, emitter_reserve) and cycle.maximum <= ceiling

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
                    forecast,
                    low,
                    on,
                    off,
                    floor,
                    ceiling,
                    minimum_trial,
                    emitter_reserve,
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
                forecast, on, on, off, floor, ceiling, selected, emitter_reserve
            )
    if (
        defer
        and maintain_emitter
        and phase.phase is WarmFloorPhase.OFF
        and deferred_forecast is not None
        and (start_in is not None or prediction.maintenance_needed)
    ):
        scheduled = _safe_emitter_start(
            deferred_forecast, on, floor, ceiling, emitter_reserve, start_in or 0.0
        )
        if scheduled is not None:
            start_in, selected = scheduled
            start_in = max(start_in, 0.0, MIN_PHASE_SECONDS - elapsed)
            off = MIN_PHASE_SECONDS
            selected = deferred_forecast(on, off, start_in)
            defer = selected.maximum > ceiling
    continuous = False
    if (
        not defer
        and selected.minimum_after_on < floor
        and continuous_forecast is not None
        and (prediction.maintenance_needed or start_in is not None or near_cooling)
    ):
        sustained = continuous_forecast()
        if sustained.maximum <= ceiling:
            continuous = True
            selected = sustained
            on, off = max(MIN_PHASE_SECONDS, elapsed + 7200.0), 0.0
            start_in = max(0.0, MIN_PHASE_SECONDS - elapsed)
    shortened = off < profile.off_seconds
    needed = not defer and (
        prediction.maintenance_needed
        or continuous
        or (
            phase.phase is WarmFloorPhase.OFF
            and elapsed >= off
            and trend is not None
            and trend < -TREND_THRESHOLD
            and adequate(selected)
        )
        or (
            shortened
            and (not maintain_emitter or near_cooling)
            and phase.phase is WarmFloorPhase.OFF
            and elapsed >= off
        )
        or start_in is not None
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
        emitter_temperature_estimate=selected.emitter_temperature,
        cycle_emitter_margin_kelvin=selected.emitter_minimum_margin,
        emitter_maintenance_needed=(emitter_wait is not None)
        if maintain_emitter
        else None,
        next_start_seconds=start_in if not defer else None,
        room_maintenance_ceiling=ceiling,
        emitter_waiting_for_headroom=defer if maintain_emitter else None,
        continuous_on=continuous,
    )


def _extend_cycle(
    forecast: Callable[[float, float], ThermalCycle],
    low: float,
    original_on: float,
    off: float,
    floor: float,
    ceiling: float,
    selected: ThermalCycle,
    emitter_reserve: float | None = None,
) -> tuple[float, ThermalCycle]:
    """Bracket the least heat that replenishes the reserve without overshoot."""
    on = low
    anchor = low
    while True:
        high = min(
            anchor + 7200.0,
            max(original_on, low + MIN_PHASE_SECONDS, anchor + (low - anchor) * 1.5),
        )
        trial = forecast(high, off)
        if trial.maximum > ceiling or _recovers(trial, floor, emitter_reserve):
            for _ in range(8):
                middle = (low + high) / 2
                candidate = forecast(middle, off)
                if candidate.maximum > ceiling or _recovers(
                    candidate, floor, emitter_reserve
                ):
                    high, trial = middle, candidate
                else:
                    low, on, selected = middle, middle, candidate
            if _recovers(trial, floor, emitter_reserve) and trial.maximum <= ceiling:
                on, selected = high, trial
            break
        low = high
        # A safe improvement must not be discarded just because the full
        # reserve is unreachable. The caller can then choose sustained heat.
        on, selected = high, trial
        if high >= anchor + 7200.0:
            break
    return on, selected


def _recovers(cycle: ThermalCycle, floor: float, emitter_reserve: float | None) -> bool:
    """Use native room and emitter states; never estimate another thermal plant."""
    return cycle.minimum_after_on >= floor and (
        emitter_reserve is None
        or cycle.emitter_minimum_margin is None
        or cycle.emitter_minimum_margin >= emitter_reserve
    )


def _emitter_wait(response: ThermalResponse | None, reserve: float) -> float | None:
    """Find when stored heat runs out and when a new native input takes effect."""
    if (
        response is None
        or response.coast_emitter is None
        or response.heating_emitter is None
    ):
        return None
    coast = [
        emitter - room
        for emitter, room in zip(response.coast_emitter, response.coast, strict=True)
    ]
    heating = [
        emitter - room
        for emitter, room in zip(
            response.heating_emitter, response.heating, strict=True
        )
    ]
    crossing = next((i for i, gap in enumerate(coast) if gap <= reserve), None)
    effect = next(
        (
            i
            for i, (heated, idle) in enumerate(zip(heating, coast, strict=True))
            if heated - idle >= TEMPERATURE_NOISE
        ),
        len(coast) - 1,
    )
    return (
        max(0.0, (crossing - effect) * response.step_seconds)
        if crossing is not None
        else None
    )


def _safe_emitter_start(
    forecast: Callable[[float, float, float], ThermalCycle],
    on: float,
    floor: float,
    ceiling: float,
    emitter_reserve: float | None,
    earliest_seconds: float = 0.0,
) -> tuple[float, ThermalCycle] | None:
    """Delay a minimum pulse until BT predicts thermal headroom for it."""
    for minutes in range(5, 121, 5):
        wait = max(minutes * 60.0, earliest_seconds)
        trial = forecast(on, MIN_PHASE_SECONDS, wait)
        if (
            trial.maximum <= ceiling
            and _recovers(trial, floor, emitter_reserve)
            and trial.minimum >= floor - (emitter_reserve or 0.0)
        ):
            low, high = max(earliest_seconds, wait - 300.0), wait
            for _ in range(8):
                middle = (low + high) / 2
                candidate = forecast(on, MIN_PHASE_SECONDS, middle)
                if candidate.maximum <= ceiling and _recovers(
                    candidate, floor, emitter_reserve
                ):
                    high, trial = middle, candidate
                else:
                    low = middle
            return high, trial
    return None

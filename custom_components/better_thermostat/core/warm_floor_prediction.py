"""Bounded trend projections that can advance a maintenance deadline."""

from dataclasses import dataclass, replace
import math

from .warm_floor import (
    MIN_PHASE_SECONDS,
    ThermalResponse,
    WarmFloorPhase,
    WarmFloorProfile,
    WarmFloorState,
    WarmFloorThermalInput,
    maintenance_cooling,
    maintenance_rising,
    maintenance_trend,
    reporting_uncertainty,
)
from .warm_floor_policy import TREND_THRESHOLD


@dataclass(frozen=True)
class WarmFloorPrediction:
    """Estimated temperatures are diagnostics, never replacement measurements."""

    profile: WarmFloorProfile
    temperature_after_30_minutes: float | None = None
    temperature_after_60_minutes: float | None = None
    minutes_to_target: float | None = None
    response_lead_minutes: float | None = None
    advanced_start: bool = False
    timing_slope_kelvin_per_min: float | None = None
    timing_source: str | None = None
    maintenance_needed: bool = True
    response_source: str = "bt_heating_power_allowance"
    forecast_source: str = "bt_temperature_ema_1h"
    heating_response_limited: bool = False
    cycle_min_temperature: float | None = None
    cycle_end_temperature: float | None = None
    cycle_peak_temperature: float | None = None
    cycle_feasible: bool | None = None
    cycle_adjusted: bool = False
    cycle_source: str | None = None
    emitter_temperature_estimate: float | None = None
    cycle_emitter_margin_kelvin: float | None = None
    emitter_maintenance_needed: bool | None = None
    next_start_seconds: float | None = None
    room_maintenance_ceiling: float | None = None
    emitter_waiting_for_headroom: bool | None = None
    continuous_on: bool = False


def predict_warm_floor(
    inputs: WarmFloorThermalInput,
    profile: WarmFloorProfile,
    phase: WarmFloorState,
    now_monotonic: float,
    *,
    reported_heating: bool | None = None,
    response: ThermalResponse | None = None,
) -> WarmFloorPrediction:
    """Shorten OFF against its original start, respecting observed warming.

    Use BT's shared one-hour EMA derivative, respecting its short-term warming
    signal. The filter already advances in BT; report age is not added again.
    """
    unavailable = WarmFloorPrediction(profile)
    needed = (
        phase.phase is not WarmFloorPhase.OFF
        or profile.reserve_kelvin <= 0.0
        or inputs.room_temperature <= inputs.target_temperature + profile.reserve_kelvin
    )
    unavailable = replace(unavailable, maintenance_needed=needed)
    slope = inputs.slow_slope_kelvin_per_min
    if slope is None or not math.isfinite(slope) or abs(slope) > 0.05:
        result = unavailable
    else:
        result = WarmFloorPrediction(
            profile,
            inputs.room_temperature + slope * 30.0,
            inputs.room_temperature + slope * 60.0,
            maintenance_needed=needed,
        )
    if response is not None:
        # Keep the constant-OFF diagnostic tied to the native coast path
        # even when the room trend does not justify advancing a start.
        result = replace(
            result,
            temperature_after_30_minutes=response.coast[30],
            temperature_after_60_minutes=response.coast[60],
            forecast_source="bt_mpc_v2_coast",
        )
    # A sharp sensor step may exceed the trend projection's validity band.
    # Reject that component, not the whole plan: the shared slow EMA and idle
    # learner can still supply valid evidence. Do not feed forecasts back.
    valid_inputs = replace(
        inputs,
        slope_kelvin_per_min=(
            inputs.slope_kelvin_per_min
            if inputs.slope_kelvin_per_min is not None
            and math.isfinite(inputs.slope_kelvin_per_min)
            and abs(inputs.slope_kelvin_per_min) <= 0.05
            else None
        ),
        slow_slope_kelvin_per_min=(
            inputs.slow_slope_kelvin_per_min
            if inputs.slow_slope_kelvin_per_min is not None
            and math.isfinite(inputs.slow_slope_kelvin_per_min)
            and abs(inputs.slow_slope_kelvin_per_min) <= 0.05
            else None
        ),
    )
    slope = maintenance_trend(valid_inputs)
    source = "bt_temperature_trend"
    cooling = maintenance_cooling(valid_inputs)
    if (
        phase.phase is WarmFloorPhase.OFF
        and reported_heating is False
        and not maintenance_rising(inputs)
        and cooling is not None
        and cooling <= 0.05
    ):
        # A flat quantized sensor and a lagging positive EMA do not erase
        # BT's measured idle losses. Intent alone cannot confirm passive OFF.
        slope = min(slope or 0.0, -cooling)
        source = "bt_cooling_estimate"
    if slope is None or abs(slope) > 0.05:
        return result
    result = replace(result, timing_slope_kelvin_per_min=slope, timing_source=source)
    predicted_room = inputs.room_temperature
    if (
        slope >= -TREND_THRESHOLD
        or maintenance_rising(inputs)
        or inputs.room_temperature < inputs.target_temperature
    ):
        return result
    power = inputs.heating_power
    # This is a bounded planning allowance, not a learned slab delay. The
    # existing plant estimates still determine the underlying duty profile.
    lead = (
        min(30.0, max(4.0, 4.0 + 0.1 / power))
        if power is not None and math.isfinite(power) and power > 0.0
        else 10.0
    )
    minutes = max(0.0, (predicted_room - inputs.target_temperature) / -slope)
    result = replace(result, minutes_to_target=minutes, response_lead_minutes=lead)
    if response is not None:
        return _predict_response(
            inputs, result, phase, now_monotonic, response, lead, slope
        )
    if phase.phase is not WarmFloorPhase.OFF or phase.started_monotonic is None:
        return result
    elapsed = max(0.0, now_monotonic - phase.started_monotonic)
    # A confirmed idle interval gets a thermal pause budget from its original
    # start. A flat/quantized reading must not push that budget forward on
    # every tick. Live trend projections still refer to the current BT filter.
    anchor = 0.0 if source == "bt_cooling_estimate" else elapsed
    reserve_minutes = profile.reserve_kelvin / -slope
    duration = max(
        MIN_PHASE_SECONDS, anchor + max(0.0, minutes - reserve_minutes - lead) * 60.0
    )
    uncertainty = reporting_uncertainty(inputs)
    # A timer does not spend a measured multi-degree surplus. Reuse BT's
    # sensor report band to allow for an unseen drop in coarse sensors.
    near_target = (
        predicted_room - inputs.target_temperature
        <= profile.reserve_kelvin + uncertainty + (-slope) * lead
    )
    needed = elapsed >= duration and near_target
    duration = min(profile.off_seconds, duration)
    return replace(
        result,
        profile=replace(profile, off_seconds=duration),
        advanced_start=duration < profile.off_seconds,
        maintenance_needed=needed if profile.reserve_kelvin > 0 else True,
    )


def _predict_response(
    inputs: WarmFloorThermalInput,
    result: WarmFloorPrediction,
    phase: WarmFloorState,
    now: float,
    response: ThermalResponse,
    fallback_lead: float,
    slope: float,
) -> WarmFloorPrediction:
    """Schedule against BT's coast path and the heated path's temperature dip.

    Forecasts are anchored at *now*. A timer alone cannot spend surplus heat;
    the predicted dip must also exhaust the reserve. Measured cooling remains
    a conservative deadline if the disturbance observer has not caught up.
    """
    profile = result.profile
    step = response.step_seconds / 60.0
    uncertainty = reporting_uncertainty(inputs)
    reserve = inputs.target_temperature + profile.reserve_kelvin + uncertainty
    minimum_index = min(range(len(response.heating)), key=response.heating.__getitem__)
    limited = minimum_index == len(response.heating) - 1
    # A heated path still falling at the end of the horizon has not measured
    # an arrest time. Lack of capacity must not become a fictitious two-hour
    # delay and force an oversized pulse. Retain the shared gain allowance.
    lead = fallback_lead if limited else minimum_index * step
    response_source = "bt_heating_power_allowance" if limited else "bt_mpc_v2_plant"
    # A stale positive disturbance must not turn a measured fall into an
    # instantaneous response. Keep the existing shared gain-based allowance
    # until the native coast path agrees with the observed direction.
    if response.coast[1] >= response.coast[0]:
        if lead < fallback_lead:
            response_source = "bt_heating_power_allowance"
        lead = max(lead, fallback_lead)
    coast_crossing = next(
        (
            index * step
            for index, value in enumerate(response.coast)
            if value <= reserve
        ),
        math.inf,
    )
    target_crossing = next(
        (
            index * step
            for index, value in enumerate(response.coast)
            if value <= inputs.target_temperature
        ),
        None,
    )
    observed_crossing = max(0.0, (inputs.room_temperature - reserve) / -slope)
    wait = max(0.0, min(coast_crossing, observed_crossing) - lead)
    elapsed = (
        max(0.0, now - phase.started_monotonic)
        if phase.started_monotonic is not None
        else 0.0
    )
    duration = max(MIN_PHASE_SECONDS, elapsed + wait * 60.0)
    at_risk = (
        min(response.heating) <= reserve
        or inputs.room_temperature + slope * lead <= reserve
    )
    off = min(profile.off_seconds, duration)
    on = max(
        profile.on_seconds,
        (elapsed if phase.phase is WarmFloorPhase.ON else 0.0) + lead * 60.0,
    )
    return replace(
        result,
        profile=replace(profile, on_seconds=on, off_seconds=off),
        minutes_to_target=target_crossing
        if target_crossing is not None
        else result.minutes_to_target,
        response_lead_minutes=lead,
        response_source=response_source,
        heating_response_limited=limited,
        advanced_start=phase.phase is WarmFloorPhase.OFF and off < profile.off_seconds,
        maintenance_needed=(
            phase.phase is WarmFloorPhase.ON or (elapsed >= off and at_risk)
        ),
        next_start_seconds=max(
            0.0, MIN_PHASE_SECONDS - elapsed, min(wait * 60.0, off - elapsed)
        )
        if phase.phase is WarmFloorPhase.OFF and math.isfinite(coast_crossing)
        else None,
    )

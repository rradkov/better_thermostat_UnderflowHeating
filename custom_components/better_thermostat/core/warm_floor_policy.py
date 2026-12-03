"""Maintenance policy using BT's shared filters and thermal learning."""

from __future__ import annotations

from dataclasses import dataclass, replace
import math

from .warm_floor import (
    TEMPERATURE_NOISE,
    TREND_THRESHOLD,
    WarmFloorProfile,
    WarmFloorThermalInput,
    compute_warm_floor_profile,
    maintenance_trend,
    profile_for_intensity,
)

MAX_OFF_SECONDS = 3600.0
STABILITY_SECONDS = 1800.0
REDUCTION_SECONDS = 900.0
RECOVERY_INTENSITY = 0.8
INTENSITY_STEP = 0.05


@dataclass(frozen=True)
class FloorReport:
    """One accepted room report; ticks must not create fresh evidence."""

    timestamp: float
    temperature: float


@dataclass(frozen=True)
class WarmFloorPolicyState:
    """Policy adaptation only: BT owns filters, trends and plant learning."""

    target: float | None = None
    intensity: float | None = None
    stable_since: float | None = None
    last_reduction: float | None = None
    rollback_intensity: float | None = None
    reason: str = "observing"
    last_report: FloorReport | None = None
    stable_temperature: float | None = None
    level: str | None = None
    maintenance_observed: bool = False
    retained_intensity: float | None = None
    emitter_ceiling: float | None = None


@dataclass(frozen=True)
class WarmFloorPolicyDecision:
    """Selected policy and durations, with the shared BT trend."""

    state: WarmFloorPolicyState
    profile: WarmFloorProfile
    policy: str
    reason: str
    slow_slope: float | None


def advance_warm_floor_policy(
    inputs: WarmFloorThermalInput,
    state: WarmFloorPolicyState,
    report: FloorReport | None,
    *,
    eligible: bool = True,
    reported_heating: bool | None = None,
    maintenance_active: bool = False,
) -> WarmFloorPolicyDecision:
    """Adapt every preset on real reports without relearning room physics.

    Fixed presets retain their selected level. Auto may choose a level.
    Continued cooling strengthens either; confirmed stability tapers it.
    A held report, changed target or changed preset cannot confirm stability.
    """
    if state.target != inputs.target_temperature or state.level != inputs.level:
        state = WarmFloorPolicyState(
            target=inputs.target_temperature, level=inputs.level
        )
    fresh = (
        report is not None
        and math.isfinite(report.timestamp)
        and math.isfinite(report.temperature)
        and (
            state.last_report is None or report.timestamp > state.last_report.timestamp
        )
    )
    previous = state.last_report
    if fresh:
        state = replace(state, last_report=report)
    eligible = eligible and inputs.room_temperature >= inputs.target_temperature
    observed = (
        state.maintenance_observed
        if maintenance_active and reported_heating is not None
        else False
    )
    if (
        fresh
        and report is not None
        and previous is not None
        and observed
        and previous.temperature >= inputs.target_temperature
        and report.temperature < inputs.target_temperature - TEMPERATURE_NOISE
    ):
        # This is an outcome of an observed attempt, not a second estimate
        # of gain/loss. Normal BT heating keeps ownership below the target.
        retained = min(
            1.0,
            max(
                RECOVERY_INTENSITY,
                (state.intensity or 0.0) + INTENSITY_STEP,
                (state.retained_intensity or 0.0) + INTENSITY_STEP,
            ),
        )
        state = replace(
            state,
            intensity=retained,
            retained_intensity=retained,
            stable_since=None,
            stable_temperature=None,
            reason="maintenance_failed",
        )
        observed = False
    if eligible and maintenance_active and reported_heating is True:
        observed = True
    state = replace(state, maintenance_observed=observed)
    slope = inputs.slow_slope_kelvin_per_min
    if slope is not None and not math.isfinite(slope):
        slope = None
    automatic = inputs.level == "auto"
    trend = maintenance_trend(inputs)
    policy = "level_2" if automatic else inputs.level
    if not eligible:
        state = replace(state, emitter_ceiling=None)
        reason = "normal_heating"
    elif trend is not None and trend > TREND_THRESHOLD:
        policy = "level_1" if automatic else policy
        state = replace(
            state,
            intensity=state.retained_intensity,
            stable_since=None,
            reason="warming",
        )
        reason = state.reason
    else:
        if state.intensity is None:
            state = replace(state, reason="observing")
        if (
            fresh
            and report is not None
            and trend is not None
            and trend < -TREND_THRESHOLD
        ):
            intensity = max(
                RECOVERY_INTENSITY,
                compute_warm_floor_profile(replace(inputs, level=policy)).intensity,
                state.intensity or 0.0,
                state.rollback_intensity or 0.0,
            )
            continuing = state.reason in ("recovering", "cooling_returned")
            reinforce = (
                continuing
                and state.last_reduction is not None
                and report.timestamp - state.last_reduction >= REDUCTION_SECONDS
            )
            if reinforce:
                intensity = min(1.0, intensity + INTENSITY_STEP)
            state = replace(
                state,
                intensity=intensity,
                stable_since=None,
                stable_temperature=None,
                last_reduction=report.timestamp
                if not continuing or reinforce
                else state.last_reduction,
                reason="cooling_returned"
                if state.reason in ("balancing", "maintaining")
                else "recovering",
            )
        elif fresh and report is not None and state.intensity is not None:
            anchor = state.stable_temperature
            stable = (
                slope is not None
                and abs(slope) <= TREND_THRESHOLD
                and previous is not None
                and report.timestamp - previous.timestamp <= STABILITY_SECONDS
                and abs(
                    report.temperature
                    - (anchor if anchor is not None else previous.temperature)
                )
                <= TEMPERATURE_NOISE + 1e-9
            )
            if stable:
                if state.stable_since is None:
                    state = replace(
                        state,
                        stable_since=report.timestamp,
                        stable_temperature=report.temperature,
                        reason="stabilizing",
                    )
                elif report.timestamp - state.stable_since >= STABILITY_SECONDS and (
                    state.last_reduction is None
                    or report.timestamp - state.last_reduction >= REDUCTION_SECONDS
                ):
                    floor = {"level_1": 0.2, "level_2": 0.45, "level_3": 0.7}.get(
                        inputs.level, 0.2
                    )
                    state = replace(
                        state,
                        rollback_intensity=state.intensity,
                        intensity=max(floor, state.intensity - INTENSITY_STEP),
                        retained_intensity=max(floor, state.intensity - INTENSITY_STEP)
                        if state.retained_intensity is not None
                        else None,
                        last_reduction=report.timestamp,
                        reason="maintaining"
                        if state.intensity <= floor + 1e-9
                        else "balancing",
                    )
            else:
                state = replace(state, stable_since=None, stable_temperature=None)
        reason = state.reason
        if inputs.room_temperature > inputs.target_temperature + 0.2 + 1e-9:
            # Headroom already tapers timing continuously. Crossing 0.2 K
            # must not discard a learned maintenance intensity.
            reason = "above_band"
    if automatic and eligible and state.intensity is not None:
        policy = (
            "level_3"
            if state.intensity >= 0.7 - 1e-9
            else "level_2"
            if state.intensity >= 0.45 - 1e-9
            else "level_1"
        )
    profile = compute_warm_floor_profile(replace(inputs, level=policy))
    if eligible and state.intensity is not None:
        profile = profile_for_intensity(
            inputs, state.intensity, profile.structural_scale
        )
    if automatic:
        profile = replace(
            profile, off_seconds=min(MAX_OFF_SECONDS, profile.off_seconds)
        )
    return WarmFloorPolicyDecision(state, profile, policy, reason, slope)

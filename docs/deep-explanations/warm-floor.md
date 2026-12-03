---
title: Warm Floor
description: Maintenance heating for underfloor circuits in the Better Thermostat fork.
---

## Configuration and behavior

Enable **Underfloor Heating** in the first setup step. On each heater's advanced
screen choose its heating type and a Warm Floor level. Only heaters marked
underfloor receive maintenance; other emitters retain ordinary upstream control.
There is no additional actuator-type selection.

The form labels are **Enable Underfloor Heating**, **Warm Floor max backoff (°C)**,
**Warm Floor sustain push (°C)**, **Heat-source flow/water temperature sensor (optional)**
and **Heat-source flow/water temperature, static fallback (°C)**. The numeric
backoff and push values are used with Custom; the other levels choose them for you.

Levels **1 Eco**, **2 Balanced**, **3 Keep it Hot**, **Auto** and **Custom** remain
available. Custom exposes the stored maximum backoff and optional sustain push.
Backoff limits how far the maintenance setpoint may sit below the room target;
it is not a permitted drop of the actual room temperature. Sustain push adjusts
the underlying heater's request, never Better Thermostat's displayed room target.

Below target, normal room heating takes control. At or above target, Generic
Thermostat circuits alternate maintenance requests with pauses. Above-target
temperature and warming trends extend the pauses rather than automatically
eliminating maintenance. ON and OFF intervals each have a four-minute minimum;
OFF mode, open contacts, device release and safety limits take priority.

Durations use the chosen baseline and available heat-loss, heating-power,
outdoor-temperature and room-trend estimates. MPC v1's learned gain, loss,
insulation and solar contribution are used when present. MPC v2 contributes its
disturbance and room time-constant estimates. Its virtual radiator temperature
is not a measured floor temperature. Optional flow/water temperature and a
static fallback support the Warm Floor demand estimate; they do not set water
temperature. BT also uses this input in the native MPC v2 plant. Choose the
sensor for the zone's actual supply, or omit the sensor and set a manual
value when the zone runs at a different temperature from a shared buffer.

Each circuit has its own phase start. New sensor reports recalculate the current
deadline using elapsed time, without restarting the timer. Valid sparse readings
remain usable between reports; time passing is not a fabricated temperature
measurement or a new confirmation of the slope. Explicitly unavailable or invalid
readings follow upstream fallback/hold behavior. HOLD starts no maintenance pulse.

For Generic Thermostat, an ON request raises the downstream setpoint above its
own temperature and the room temperature, respecting device steps and limits.
An OFF request lowers it below the room target to release the pulse. The
underlying thermostat still owns its relay and hysteresis. Its own cycle settings
can delay a response. Other supported devices use sustaining setpoint, calibration
offset or valve-floor adjustments through the normal safety and write pipeline.

The **Warm Floor Status** diagnostic sensor retains its existing unique id. Its
`circuits` attribute separates planned phase, calculated durations, requested
setpoint, write result and device-reported heating for every circuit. `sent`
means the service call returned, not that a relay moved. `reported_heating: null`
means feedback is unknown. Heating feedback does not prove water flow, floor
temperature or energy savings. The absolute maintenance ceiling remains the
lower of room target + 5°C and the device's maximum temperature.

After restart, phase timing is recovered from available heating feedback with a
full minimum interval. Unknown feedback starts a pause. A temporary Warm Floor
setpoint is not adopted as a new room target; saved room targets take priority,
and a fresh entry without a saved target uses the ordinary default instead of
an underfloor heater's temporary setpoint.

## Shared BT signals and adaptive maintenance

Warm Floor consumes Better Thermostat's existing short temperature slope,
Temperature EMA 1h, heating-power tracker and heat-loss tracker. There is no
second one-hour filter, room-temperature history or thermal learner per circuit.
The one-hour EMA now belongs to the thermostat, so disabling its diagnostic
sensor does not stop control updates. The sensor keeps its existing unique id.
Its `temperature_slope_per_hour` attribute exposes the slow rate in °C/hour.

The short trend remains BT's short-filter slope in K/min. The slow trend is
the derivative of BT's one-hour EMA: `(short EMA - one-hour EMA) / 60` in K/min.
It becomes available after 30 minutes of filter warm-up. This is a filtered
rate, not the raw difference between two sensor reports, a temperature, or a
promise about next hour's temperature. Display it as °C/hour by multiplying
by 60; preserve null when unavailable. `slow_trend_kelvin_per_min` in Warm Floor
Status is an alias of this shared BT value, with `trend_source` identifying it.
The former `trend_observation_span_seconds` key remains null for compatibility;
the shared filter does not claim a separate raw-report observation window.

Eco, Balanced, Keep it Hot and Auto all recalculate ON/OFF from BT's estimated
net warming/cooling rates, current temperature margin and shared trends.
The chosen intensity sets a small comfort reserve (0.05–0.2°C). ON estimates
the time to replenish that reserve and heat lost during the minimum pause,
using BT's warming rate. OFF uses the available margin and cooling rate.
Headroom tapers ON as `reserve / (reserve + headroom)`, rather than subtracting
headroom from one pulse. Reaching the target therefore does not suddenly
release a pulse pinned to its minimum. Crossing 0.2°C above target also retains
the adapted intensity; the physical timing already accounts for that margin.
Rising temperature reduces the next heating interval and extends the pause.
A weaker emitter or a slower measured room response can require a pulse much
longer than 12 minutes: there is no fixed ON maximum or 75% duty ceiling.
Missing gain estimates use minimum probing pulses, rather than invented gain.
Custom uses the same duration calculation with its configured backoff/push.

BT's existing heating and loss trackers also see device-reported heating during
maintenance. An intended ON or a successful write alone is insufficient.
Any emitter reporting heating prevents the room from being learned as idle;
otherwise every controlled emitter must confirm idle/off. Unknown feedback
suspends learning for that interval. Existing learning pause, open-contact and
cooling exclusions remain in force. This reuses the normal learner, including
its handling of heat that continues to arrive after heating stops.

A reading that restarts heating also closes the preceding idle interval: a
coarse step below target must not disappear from heat-loss learning. Likewise,
the last observed heating peak is finalized before a new heating start replaces
the previous cycle. These fixes live in BT's shared trackers and also apply
outside Warm Floor; no maintenance-specific physics learner is created.

Auto begins with Balanced. Fresh accepted sensor reports and the shared slow
trend can strengthen maintenance near target. Eco, Balanced and Keep it Hot
adapt too, while retaining their selected level. Auto can choose a level.
When BT's short trend has a significant direction, it takes precedence over
the lagging hourly trend for policy and early-start decisions. This selects
between existing BT signals; it adds no filter, samples or thermal learner.
Cooling faster than 0.03°C/hour near target increases maintenance strength;
continued cooling can add 0.05 at most once per 15 minutes. A repeated report
or a control tick is never new evidence for this adaptation.

New reports showing a stable range within 0.05°C and a stable shared slow trend
start a 30-minute confirmation interval. Confirmed stability reduces strength
by 0.05 at most once per 15 minutes, stopping at the selected preset baseline
(or Eco's baseline for Auto). A report gap longer than the confirmation window
cannot prove stability. Renewed cooling restores strong maintenance. Changing
the target or level discards policy adaptation; BT's shared room filters and
learned physical response remain owned by BT.

If an accepted reading crosses below target after an actual maintenance heating
attempt, policy retains a stronger intensity for the next attempt. The first
failure requests at least 0.8; subsequent failed attempts can add 0.05, up to 1.
Repeated readings, an initial cold start, unknown feedback and unowned periods
cannot create failures. Normal BT heating keeps ownership below target, while
the retained intensity survives recovery and the ensuing positive filter tail.
Confirmed stability tapers it through the same existing stability rules.
Target/preset changes and upstream blocks discard the policy memory; BT's saved
plant learning remains intact. A learning hold cannot arm a new attempt.

All original safety controls retain priority. ON/OFF minimums remain four
minutes; device hysteresis, device-specific minimum cycles, limits, write pacing,
OFF, open contacts, device release and HOLD still apply. Below target, ordinary
BT room heating takes over. Auto retains its 60-minute maximum planned pause;
the other presets retain temperature-driven pauses without that extra cap.
No pause deadline overrides a safety block or forces a device to heat.

For timed actuators, an expired planned pause also requires a thermal need.
The cooling budget includes the selected comfort reserve. A large measured
surplus still vetoes a new pulse even when the timer expires. The existing MPC
v2 sensor report band, when available, supplies the uncertainty around coarse
readings; Warm Floor neither observes new steps nor builds another band.
Without it, the existing temperature-noise allowance is used. Status reports
`reason: thermal_reserve`, `comfort_reserve_kelvin` and
`cycle_recovery_intensity` separately from planned ON/OFF durations.

## Predictive timing

Adaptive timed maintenance now also replenishes the existing BT model's
emitter reserve, even above the room target. It uses the native estimated
thermal mass and its coast/heating paths, rather than a second floor model or
a fixed hourly pulse. The selected comfort reserve also supplies a small
positive emitter-to-room margin. This is a modelled thermal reserve, not a
measured floor-surface temperature or an absolute floor-temperature setpoint.

A cold reserve can request a minimum legal pulse while the room still has
headroom. If that pulse would overheat, the same native plant searches for a
safe later start. The next-start delay is separate from the next cycle's OFF
duration, so an already long OFF phase cannot keep moving the start merely
because its original timer has expired. The current start deadline is used
for both planning and execution. Warm Floor can maintain the emitter above the room target. It checks the
forecast for additional warming against the room temperature at the start
of the maintenance episode, with BT reporting allowance. That bound does
not rise with successive pulses and can tighten as the room cools near
the target. Existing device and safety limits continue to apply.

Near target, a real negative BT trend raises the cycle's room reserve to at
least the current reading. ON/OFF must then replenish the lost heat rather
than repeatedly spending the last margin above target. The same cycle search
can extend ON and shorten OFF; device limits and phase minimums still apply.

BT's shared MPC v2 observer now accepts confirmed binary heating separately
from the optimiser's command anchor. It follows the preceding observed
interval, so an ON edge does not turn the preceding OFF interval into heating.
Uniform confirmed groups supply 0 or 1; mixed or unknown groups do not acquire
invented weights, and their native learning is held. This runtime observation
is cleared on pauses/invalid data and re-observed after restart. Warm Floor
uses emitter maintenance only when that physical-input observation is known.
The observer, filters and parameter learners remain owned by BT.

`emitter_temperature_estimate` and `cycle_emitter_margin_kelvin` report the
native mass estimate and predicted reserve. `emitter_maintenance_needed`,
`emitter_waiting_for_headroom`, `next_start_seconds` and
`room_maintenance_ceiling` distinguish warmth demand from an overheating hold.
A room already warming, missing model information or insufficient headroom
can still require a pause. Maintaining a modelled reserve does not guarantee
a particular surface temperature without a floor sensor.

Timed adaptive maintenance also checks the complete proposed cycle using the
same live MPC v2 plant. The rollout covers the remaining current phase, ON,
OFF, and the next heating response; both command edges retain the native
transport delay. Forecasting does not advance the observer or its learners.

If the cycle would spend the comfort reserve, the planner first shortens OFF
within the four-minute minimum, then searches for an adequate ON. It can also
shorten an oversized impulse. The projected peak, including residual heat,
must fit within the comfort limit. If a necessary pause would prevent
recovery, the native forecast can select sustained ON. Its horizon determines
when to re-evaluate and does not create an OFF command. Once a circuit is OFF,
its minimum pause still applies. An insufficient forecast remains visible.

The existing BT identifier also learns from confirmed single and uniform
binary group inputs. It uses the zone's recorded supply temperature in each
training interval where available, and validates a candidate on a separate
measured segment before adoption.

`cycle_min_temperature` includes the whole horizon, while
`cycle_end_temperature` is the temperature at the end of the planned OFF.
`cycle_peak_temperature` includes ON and the residual warming through OFF;
the next response is included to catch a delayed trough, not to commit another
full impulse. `cycle_feasible: false` explicitly reports a remaining modelled
deficit or overshoot, including an initial dip that cannot be prevented within
the mandatory minimum pause. No model-specific timing is claimed when the live
model, known actuator feedback or outdoor reading is unavailable. The existing
BT rate fallback remains in use for those installations; no duplicate model is
created. Normal heating, real warming, custom mode and every upstream block
retain their existing priority.

The live dashboard must label the one-hour coast prediction **"при постоянно
OFF"** (heating kept OFF throughout the hour), separately from the cycle
forecast. The shared hourly EMA derivative is a historical trend, not either
of these future temperatures.

BT checkpoints its shared one-hour EMA and completed warm-up duration through
the existing per-entry StateManager. An ordinary restart resumes both filters;
the first live reading derives the slow slope again, without a new 30-minute
wait if the saved filter was mature. Partial warm-up also resumes. Neither
downtime nor HA's startup wait counts as observed filter history, and persisted
durations are rebased onto the new host's monotonic clock after a reboot.

Missing or malformed metadata, future wall-clock stamps, a gap exceeding
30 minutes, or recovery from a failed sensor starts the slow filter afresh.
The gap is checked again at the first live sample if HA startup takes longer.
The minute tick checkpoints even when rounded entity values stay unchanged;
normal Store coalescing and shutdown flushing still handle the write.
Existing stores without this metadata need one initial warm-up after upgrading.
There is no separate Warm Floor history, and maintenance policy is unchanged.

All four adaptive presets may shorten an OFF deadline using the selected BT
trend, while a positive short trend prevents early starts. The prediction never
extends the ordinary pause or resets its start. Four minutes OFF remain mandatory.
Custom uses the physical duration calculation without predictive early starts.

When the device confirms idle/off and the short BT trend does not show warming,
the same BT cooling estimate used for duty sizing also bounds the pause. Its
headroom budget accounts for the planning lead and stays anchored to the original
OFF start. A flat quantized sensor or a still-positive hourly EMA therefore
cannot keep postponing heating. A command or unknown feedback is insufficient
to assume passive cooling. No second room model or learner is introduced.

For timed actuators, a room more than 0.05°C above target and currently warming
skips the next pulse (`reason: surplus_warming`). An existing ON finishes its
four-minute minimum before pausing. The original OFF start is retained, so
confirmed cooling can release the pause without another artificial wait.
This does not change normal heating below target or bypass safety gates.
An available flat short trend does not confirm residual warming merely because
the hourly EMA is still catching up with an earlier pulse.
With a valid BT loss estimate, a positive short derivative whose filtered value
has reached the raw reading within the existing noise allowance, and whose rate
does not exceed that loss estimate, can be a settling filter tail. It does not
veto a due cooling budget. A material new rise still suppresses maintenance.

With an existing active MPC v2 model, known device feedback and an outdoor
reading, timing reuses that controller's RC2 plant, observer state, disturbance
estimate and configured transport delay. Read-only coast and heating rollouts
estimate how far the room can fall before heating arrests the decline. A slow
emitter therefore starts earlier and can remain ON longer; an ongoing ON is
not stopped while that predicted response is still pending. These rollouts do
not step or retrain BT, create another controller, or use its valve demand as
the maintenance duty. No heat source or installation is assumed.

The two-hour rollout bounds planning work, not actual ON duration. Measured BT
cooling remains a conservative deadline when the disturbance estimate lags a
change in room conditions. If even the heated path keeps falling throughout
the horizon, no arrest time has been identified: `heating_response_limited`
reports this and timing uses the shared gain allowance instead of inventing a
two-hour response delay. Real warming and upstream safety gates retain
priority. Unavailable, paused or unknown-feedback models use the existing BT
rate-based fallback: a 10-minute allowance without gain, otherwise four minutes
plus the time to deliver 0.1°C, bounded to 4–30 minutes. This fallback allowance
does not claim to measure an actuator delay.

A short trend outside the ±0.05°C/min projection band no longer cancels the
whole plan. Valid shared slow trends and learned idle loss remain usable.
If no valid estimate remains, maintenance keeps its conservative fallback.

`forecast_source: bt_mpc_v2_coast` identifies 30/60-minute model forecasts with
heating kept OFF, including stored emitter heat. Otherwise these temperatures
are conditional shared hourly-trend projections (`bt_temperature_ema_1h`). The
shared BT filter already advances between reports; prediction does not age it
a second time. Forecasts never replace observations or feed the learners.

Per-circuit `forecast` separates estimated temperatures, minutes to target,
planning lead and `advanced_start` from the actual room reading.
`decision_reason: anticipating` identifies a shortened predictive pause.
`timing_source` and `timing_slope_kelvin_per_min` identify the BT rate used for
the pause budget. `response_source` identifies native `bt_mpc_v2_plant` response
timing or the explicit `bt_heating_power_allowance` fallback.

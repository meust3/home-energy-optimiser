# Morning solar headroom

The Decisions page shows a five-minute review when one is available. It
labels the most recent stored morning scenario as historical otherwise.
The battery policy still selects its own action. Only the separately
enabled EV guard may use a fresh offer to operate the configured station.

With `solar-headroom-v8`, EV-only charging can proceed while the household
forecast accumulates calibration dates. The score and its quality flags
remain visible in the saved evidence. Neither the number of dates nor the
score (including poor or degraded) vetoes an EV-only plan. A missing or
mismatched forecast identity still blocks the review. The planner still
needs a current linked forecast, reserve, valid power limits, household
cover and a feasible refill. Mixed EV/export comparisons and the separate
battery policy retain their calibration requirements.

The App defaults to **EV only** when the analysis is enabled. An unplugged
car produces HOLD, even with a profitable price and known export limits.
The planner can still check household cover and refill without a confirmed
export ceiling. It reports total surplus and withholds the uncertain split
between curtailment and passive export, negative feed-in energy and net
value. Battery charge and discharge limits are still required. The export
rules below apply only to the optional two-route comparison.

## What the planner does

The preferred Brisbane EV-only schedule opens at **04:00** when the vehicle
target is 100% and both weekday and weekend departures are 07:00. The
parent forecast and the review must both be in the morning window. Other
configurations, including the comparison with battery sales, still open at
05:00. Morning reviews end at 09:00 local time. The EV guard ends owned
charging by 07:00 or an earlier departure.

Each forecast cycle can record one scenario after the linked forecast
and reserve are saved. With the default
30-minute cycle the existing coordinator checks the intervening five-minute
readings after the collector grace period. Each review reuses only the last
saved household forecast, calibration and reserve components. It reads
current SOC, PV, site load, Solcast, Amber and vehicle evidence. The opening
and next intervals use the higher of forecast and measured household load
and cap forecast solar at measured PV. Later intervals retain the forecast.

The coordinator skips missed slots, gives the collector priority and drops
the source at the next forecast attempt or after 30 minutes, whichever
comes first. A restart waits for a newly saved decision. A missing,
reprocessed or unhealthy current reading cannot unlock an offer.
The latest interim result lives in memory and expires at the next
five-minute boundary. The latest-decision GET response includes it only
for the matching parent. The dashboard runs no planner. This adds no
collector, database migration or second decision record.

| Evidence at decision time | Scenario |
| --- | --- |
| Fresh, home, plugged in and idle with remaining AC demand or a percentage target | Prefer direct solar before departure. Use stored energy for the remaining need before 09:00 and before departure. |
| Same conditions, no departure supplied | Consider direct solar only. |
| Fresh, unplugged and idle | HOLD in EV-only mode. In the two-route comparison, check paid morning periods, highest price first. |
| Fresh direct AC charger power confirms charging at home, with a known request | Allow for the open interval before evaluating more charging. |
| Unknown plug state, stale or offline vehicle, unverified charging or conflicting evidence | HOLD with a reason. |
| No forecast overflow, inadequate reserve or unsafe refill | HOLD. |

A dated departure can shorten a configured weekday or weekend cutoff.
The earlier time always wins. Without either the planner
only offers direct solar. It packs complete five-minute
sessions at the configured AC draw, prioritising the lowest feed-in rates
among windows with enough direct solar. A partial plan reports the remaining
AC kWh. It does not guarantee departure SOC. An unavailable car or unknown
need cannot justify a sale unless the cable is explicitly disconnected.

At 6 kW, one interval is 0.5 kWh AC. A request below one complete interval
does not justify rounding up. A 05:00:20 review considers 05:05–05:10 first.
Only `next_ev_ac_kwh` or `next_export_kwh` applies to that interval.
The full windows and totals are tentative. They can shrink or disappear at
the next review. Do not sum overlapping plans or count a later-only proposal
as a charge. Use the fresh remaining request each time.

## Five-minute decision log

The App writes one JSON line per completed or attempted morning review to
`/data/ev-session/decisions.jsonl` and the App log. The current file rotates at
1 MiB with two backups. The file is local to the App. No raw observation,
station identifier, location or credentials are required. File errors
produce a console warning and do not authorise or retry charging.

Use `decision_id` and `slot_utc` to match a saved `parent` review to later
`interim` reviews. `SKIPPED` with `collector_priority` means no evaluation
ran at that wake. `ERROR` records an unavailable review. A missing row
can indicate downtime, a missing parent, a missed wake or a logging fault.
There is no catch-up. A `confirmation` is a separate check for an active
session. A `guard` row can record a final start veto, an acknowledged
start or stop request, or uncertain delivery. An acknowledgement confirms
the request only. Verify actual charging with station feedback.

For a `CHARGE_EV` plan, inspect `next_ev_ac_kwh`. Zero means a later
opportunity only. The full plan is tentative and may overlap later reviews.
An absent field on an early refusal means the value was not evaluated.

## Vehicle percentage target

An optional vehicle target uses the car's own SOC. It never uses the house
battery percentage, charger session counter or inferred demand. A missing
or stale vehicle reading, offline car or unverified home connection prevents
a top-up. At or above the target the result is HOLD. The planner keeps the
linked household reserve and original observation intact.

Below the target, multiply the gap in percentage points by the configured
vehicle capacity and divide by 100. Treat this as an upper bound on AC
energy for the plan. No conversion losses are added to the request. The
car may receive less. With an 80 kWh battery, a reading of 78% and an 80%
target, the gap is 1.6 kWh. At 6.6 kW only two complete 0.55 kWh blocks fit.
Actual household cover and afternoon refill may further reduce this amount.

For an active session, allow for charging since the vehicle telemetry
timestamp at the modelled ceiling. Apply the smaller of this remaining
budget and any separate AC request, then allow for the unfinished interval
once. A separate request of zero prevents additional charging. Neither a
percentage target nor an estimate of remaining energy is a physical stop.

For a charge already underway, only a positive direct charger reading
within the site load and modelled AC limit can separate EV from household
power. Both simulated paths allow for the rest of the current interval at
the configured limit. The planner deducts this amount (`ongoing_ac_kwh`)
from the request before proposing any additional blocks. Cloud battery
power cannot establish direct charger demand.

When `ev_chart_charger_prefix` is configured, the comparison requires a
direct power sample from the current collector response, including for an
idle or unplugged vehicle. It accepts W or kW with a Home Assistant
`last_reported` timestamp at most two minutes old at review time.
Missing, future, contradictory and stale readings cause HOLD. The two-minute
limit is a planning assumption. The sample is held in memory for this
five-minute slot only. Historical chart recovery cannot authorise a new
offer. Home Assistant report time alone cannot confirm a physical stop.

## Why a sunny day can still produce HOLD

The baseline serves the house, stores surplus up to capacity and charge
power, exports up to the site limit and counts the rest as possible
curtailment. The planner reports Solcast P50 production from the decision
through 16:00, early fill (at least two hours before the deadline), surplus,
modelled curtailment and negative-price exports. 80 kWh flags a strong
forecast. The actual trigger is energy the baseline cannot absorb, so a
smaller sunny day with a nearly full battery can also qualify.

## Which battery floor applies

Version 8 reassesses the morning scenario independently at each review.
It uses today's unrounded Solcast daily estimate (`estimate_kwh`) from
the linked observation. The forecast from the review to 4 pm is a separate
figure. Both EV charging and unplugged sales use the same floor.

| Evidence available at the review | Scenario floor | At 40 kWh |
| --- | --- | --- |
| Daily estimate below 80 kWh or unavailable | Highest of configured minimum, technical and emergency reserves | Normally 20% or 8 kWh |
| At least 80 kWh, without confirmed sustained surplus | 10% | 4 kWh |
| At least 80 kWh and all six preceding five-minute readings show PV above total site load | 5% | 2 kWh |

The two lower floors replace both the technical and emergency thresholds
in the headroom calculation. An enabled EV guard uses that floor. It
cannot change the inverter reserve. The linked reserve and battery decision remain
unchanged. The floor limits discharge and does not set a target. A review
with missing samples or a dip back to household demand reverts to 10% on a
strong day. If the forecast falls below 80 kWh, the ordinary floor applies.
The Decisions page shows the reserve basis and the original components.

The measurement window for the 5% floor still starts no earlier than 05:00
local time, even for EV reviews starting at 04:00. The earliest qualifying
review is 05:30 after six completed five-minute samples. The window excludes
the current slot and uses raw site consumption including any EV charging.
The current reading must also confirm surplus before the 5% floor applies.
It can veto a reversal but cannot replace any of the six completed slots.
For example, a 06:30 review uses 06:00 through 06:25. Each observation must
be healthy, unreprocessed, collected inside its slot and have finite,
non-negative PV and site power. Forecast surplus alone cannot unlock 5%.
The optional morning comparison reads only this bounded window on the
existing coordinator at each review.

Both forecast paths use the greater of the upper household forecast and
120% of expected demand.

The opening requirement covers the house until Solcast P10 first exceeds
that demand for 30 consecutive minutes. The planner adds the largest
cumulative draw up to that point to the floor, allowing for charge and
discharge losses and the charge power limit. A short sunny interval can
reduce a later deficit. It cannot erase an earlier low. The house must be
able to reach sustained surplus without imports. Spare energy at the start
is only a preliminary estimate.

The simulator supplies each household interval from the same battery, so it
retains only the fixed floor throughout the day. It counts planned EV energy
once, reports any unmet request, and blocks sales if an unplugged car still
has a positive request. The forecast excludes unplanned EV charging.

## A second refill check for charging and grid sales

The first pass keeps the earlier rules. P10 and P50 must both avoid extra
imports in every interval and finish with at least the baseline stored
energy. P10 must reach 100% after the last block by 16:00. This permits
normal household draw after refill. Every accepted block is retained.

When a block fails the refill target, the planner rechecks a car with a
confirmed morning departure and remaining need, or a confirmed unplugged
car with no outstanding request. The planner
still sizes morning energy, direct solar, reserve and household cover using
P10. Only forecast intervals **from 09:00** can receive extra solar credit.
The review time determines the share of the gap from P10 to P50.

| Review in Brisbane | Solar used for the second refill check from 09:00 |
| --- | --- |
| 04:00 to before 05:00, preferred EV-only schedule | 10% P10 plus 90% P50 |
| 05:00 to before 07:00, same schedule with the EV plugged in | 100% P50, the central Solcast forecast |
| Other reviews, including all battery sale comparisons | 10% P10 plus 90% P50 |

The schedule applies to initial forecasts, interim reviews and confirmed
charging reviews. A slot with 2 kW P10 and 6 kW P50 contributes 5.6 kW at
the 90% weight or 6 kW at full weight. Neither weight estimates the
probability of refilling. Only an adjusted path that
refills by 15:30 can unlock extra charging or sales. The 30-minute buffer protects
the 16:00 goal against some forecast error.

The adjusted and P50 paths must preserve their own no-action end balances.
All three paths, including raw P10, must avoid additional grid imports in
every interval and respect the battery floor. If actual solar follows P10,
the new plan may leave less energy at 16:00 than the baseline.
The stored explanation identifies the refill basis and reports P10 stored
energy and the difference from the baseline. P10 costs retain the value
of that shortfall, priced at the highest non-negative import rate in the
horizon after discharge losses.

Sales require positive Amber feed-in prices and no competing P50 solar
surplus at the time of sale. P10 and P50 must each clear AUD 0.10 per
additional exported kWh and AUD 0.25 for the tentative plan after lost
later exports, import costs, any terminal shortfall and AUD 0.08 wear per
additional stored kWh discharged. The adjusted path must also pass both
tests when adding sales. The reported `battery_wear_aud` is already deducted
from the P50 net value. Negative prices later in
the day can make storage more useful. The planner never proposes selling
battery energy into a negative price. Existing passive solar exports remain
in the comparison.

EV charging serves an explicit energy need and may have a negative model
value. This figure excludes the benefit of receiving energy in the car.
No value is presented as measured savings. The search is greedy and can
miss better schedules. Overlapping forecasts must never be summed as savings.

## Inputs for a later App release

The analysis defaults to disabled. Offline replay requires no deployment.

| App option | Meaning |
| --- | --- |
| `solar_headroom_enabled` | Opt into the additional explanation. Requires existing forecast operations, reserve snapshots and shadow decisioning. Leave non-HOLD selection disabled. |
| `solar_headroom_ev_only` | Defaults to true. Excludes all proposed battery sales in both forecast and interim reviews. Turning this off only extends the comparison. |
| `solar_headroom_charger_kw` | Fixed AC charging power in kW. Zero blocks EV modelling. |
| `ev_target_percent`, `ev_usable_kwh` | Supply both to model a vehicle percentage target. Leave both at zero to disable. Vehicle capacity must be positive and separate from home storage. |
| `ev_weekday_departure`, `ev_weekend_departure` | Optional local `HH:MM` cutoffs with a percentage target. Use `07:00` for both to finish by 7 am daily. A blank value supplies no departure for that day type. |
| `ev_energy_required_entity` | Existing sensor or input_number holding remaining **AC kWh** at the charger. The existing reserve estimator also includes this request, even if the scenario option is off. |
| `ev_ready_by_entity` | Existing sensor or input_datetime with the full departure date and time. A naive value uses the configured local timezone. |
| `shadow_max_discharge_power_w`, `shadow_max_export_power_w` | Confirmed limits in watts. Zero means unknown. EV-only reviews can proceed without the export limit. |

Only configure the two helpers if their values are maintained and current.
The collector reads them with the existing state request. It never creates
or changes them. The car must be online with fresh telemetry no older than
15 minutes and a known charging state. Vehicle-cloud battery power is never
used as charger power. The charge power ceiling comes from the existing
reserve model assumption. Confirm it is appropriate for solar recharge.
The hardware response and charger acceptance remain unverified.

## EV session supervision

The `EVSession` policy handles one EV station. Offline replay records
START, STOP and CHECK without network access. The opt-in App host maps
these to the exact SEMS charging switch and two recovery channels.
It sends one switch request per transition, never a toggle. A service
acknowledgement does not prove physical activity.

With `ev_guard_enabled` off, entering the switch and mobile service
performs a single read-only wiring check on startup. With it on, the App
checks the device registry, subscribes to operator actions and state
changes and refreshes the individual report times during the morning.
Fresh station power may confirm the collector's identical watts.
On a delayed start, new positive power and live site evidence allow a
second evaluation against the current slot's frozen collector input.
This evaluation can only extend the owned interval. It cannot start a
new session. A missing or unhealthy collector slot prevents renewal.

The guard begins refreshing idle station evidence at 03:59. It considers
only the immediate EV block from an EV-only plan with a vehicle target.
Each block must fit entirely between 04:00 and 07:00
Brisbane time and end by the departure. Use the permitted 7 kW ceiling
when sizing blocks for this site. The upper allowance is 0.583 kWh per
five minutes. A later proposal, missing limits, stale AC power, an active
manual session or an unplugged car cannot authorise a new start.

| Situation | Policy response |
| --- | --- |
| At the proposed boundary | Recheck fresh direct zero power, plug and idle switch. Record ownership and arm expiry before the single START event. |
| Waiting for feedback | Ignore repeat starts. Wait up to three minutes for a new, positive AC reading and a consistent connected and on state. Earlier expiry always wins. |
| Confirmed charging | Reassess after fresh feedback. A new contiguous five-minute offer and recent positive power at the boundary can extend the session. No repeat START. |
| No confirmation or contact lost while owned | Emit STOP and CHECK. Keep an unresolved session blocked. Never retry based on delayed zero power. |
| Operator intervention | Cancel queued work, relinquish ownership and suppress further charging for the rest of the Brisbane date. Never stop a manual session at 07:00. |
| Interval expires or clock reaches 07:00 | Emit one STOP for a still-owned session, even without another forecast or telemetry update. Wait up to three minutes for a newer off and zero reading, then emit CHECK if missing. |
| Restart with unresolved ownership | Request a human check. Do not resume, retry or stop a session that may now be manual. |

The host must pass manual control events directly to `manual_override()`
before forwarding manual actions. Delayed polling cannot identify every
takeover. Use `communication_lost()` for a detected loss of contact and
`observe()` for direct station evidence with its own report timestamp.
Run one serial owner per checkpoint. Route CHECK to a human who can
verify and stop charging locally. After physically reconciling a CHECK,
manual override relinquishes the session for the morning. A clock event
can request a stop without telemetry. The process must still be running,
and successful physical stopping requires a working control path.

### Replaying the session guard

Add a chronological `session_events` array alongside `snapshots` in the CLI
input. Use `--ev-only`, a percentage target, 7 kW modelled power and the
two 07:00 cutoffs. Each review references a zero-based snapshot index.
The replay drains any outstanding timers even if events stop arriving.
The example assumes the first snapshot offers the 05:00 Brisbane block.

```json
[
  {"at":"2026-12-11T19:00:00Z","reading":{"reported_at":"2026-12-11T19:00:00Z","plugged":true,"switch_on":false,"power_w":0}},
  {"at":"2026-12-11T19:00:00Z","review":0},
  {"at":"2026-12-11T19:01:12Z","reading":{"reported_at":"2026-12-11T19:01:12Z","plugged":true,"switch_on":true,"power_w":6600}},
  {"at":"2026-12-11T19:03:00Z","manual_override":true}
]
```

Replace the last event with `{"at":"2026-12-11T19:03:00Z","communication_lost":true}`
to exercise human recovery. The `session` result includes the event trace,
requested review times and final state. No network connection is opened.

## Before automatic operation

EV operation needs verified AC draw, remaining
demand and departure, battery charge and discharge limits and minimum SOC.
Use a metered, decreasing request. A static daily request can be offered
repeatedly. Do not count a previous session or a counter rollback as new
energy. Release no additional energy when the reading is ambiguous. A
separate sale would also need the current permitted **net site export**
limit and verified inverter control. The simulated 5% floor cannot
override a physical reserve. A manual session or another active controller
must prevent takeover. The host checks the full possible charger draw
plus household AC demand against 9,999 W and the remaining demand after
solar against the configured battery discharge limit. These checks can
block or stop a session. They do not enforce a hardware limit.

Before enabling either route, test it under supervision and verify actual
power after start, stop, communication loss and restart. Confirm a bounded
stop independent of the planner. Recheck live power, SOC, connection, price
and ownership at each interval boundary. Only a fresh next interval could
qualify. A forecast, earlier plan or switch state alone cannot confirm
physical power or authorise unattended operation.

## Local replay

Use the [morning export snapshot format](morning_solar_export.md), with
1–200 linked snapshots. Supply the stored decision, reserve, full forecast
with points and the original observation, including EV fields, SOC, signs,
health, both Amber forecasts and today's timed Solcast P10 and P50. Keep
private files under ignored `data/exports/`. From the checkout with project
dependencies installed, for an illustrative 6 kW charger run

```powershell
$env:PYTHONPATH = (Resolve-Path src).Path
python tools/replay_solar_headroom.py data/exports/mornings.json --ev-only --charger-kw 6 --output-json data/exports/scenarios.json
```

Use `--ev-only` to match the App default. Omitting the flag preserves the
original offline comparison that also evaluates unplugged sales.

To model a percentage target, supply `ev_vehicle_soc_percent` and a fresh
`ev_telemetry_updated_at_utc` on each observation. For example, the
following arguments model a full-charge goal and a 7 am cutoff every day
for a car with an assumed 80.0 kWh usable capacity.

```text
--ev-target-percent 100 --ev-usable-kwh 80.0 --ev-weekday-departure 07:00 --ev-weekend-departure 07:00
```

For the 5% test, each snapshot can include a top-level
`recent_observations` list of six chronological rows. Each row carries
`slot_utc`, `observed_at_utc` (both time-zone aware), `telemetry_is_healthy`,
`pv_power_w`, `house_consumption_w` and, if present, `reprocessed_at_utc`.
Omitting the list leaves the high-solar floor at 10%. Older snapshots without
the daily scalar retain the ordinary floor. Missing required timed forecast
inputs still block the scenario. Each output includes the policy version,
and evaluated floors include `reserve_stage`, `reserve_percent` and
`reserve_kwh`. A confirmed 5% stage also records the first and last slot.

Omit `--refill-p50-weight` to follow the App schedule above. With
`--ev-only` and the full target and departures shown above, the replay
opens at 04:00 and switches to the central forecast for plugged EV reviews
from 05:00 until 07:00. An explicit weight overrides the schedule for the
whole replay. Local replay accepts values from 0 to 1.
Use `--refill-p50-weight 0.5` for the version 5 blend on the same
five-minute blocks, `0` to disable the second check or `1` for the full
expected Solcast estimate from 09:00. Even at 1 the raw P10 import and
reserve checks remain in force. The flag affects the second refill check
for both EV charging and battery sales. It changes no installed settings.

For station-aware replay, add `charger_reading` to the parent snapshot
and supply a fresh one on each `review`. Include `slot_utc`, `last_reported`
(both timezone aware), numeric `power` and `unit` (`W` or `kW`). An empty
object represents a missing configured station reading. Archives without
this channel can still model opportunities using the older observation
fields. These replays cannot demonstrate live station availability.

Supply `slot_utc`, `observed_at_utc`, `telemetry_is_healthy`, `pv_power_w`
and `house_consumption_w` on the current observation. To replay an interim
check, keep the parent snapshot unchanged and add a top-level `review`
object with the later `created_at_utc`, its own full `observation` and
optional `recent_observations`. Use one entry per review. Provide only
inputs available by that review. The linked reserve continues to describe
the original issue. Current SOC determines the revised starting energy.
If present, its stored kWh estimate must agree. The replay rejects an
expired parent or a review in the original slot. Each output describes
one independent snapshot. A sequential simulation must carry forward
energy changes and count only unique next intervals.

The CLI does not open a database, load credentials or contact Home Assistant.
It ignores scored actuals. The same planner produces the stored
`explanation_json.solar_headroom` in the App. The source hash identifies
the parent battery decision only. Scenario assumptions are recorded separately.

Replay requires the linked technical and emergency reserve components,
the exact forecast and reserve creation boundary, observation
linkage, healthy inputs, matching forecast identity and uninterrupted coverage.
For Amber periods with an explicit duration of 5 or 30 minutes and an aligned
end, a start exactly one second after the implied boundary is interpreted
as that boundary on a local copy. The count appears in provenance. Other
gaps and overlaps block replay. No historical readings are modified.

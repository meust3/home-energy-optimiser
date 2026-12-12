# Afternoon battery recovery and negative import prices

The planner returns advice for a single five-minute slot. The replay tool
evaluates local records in order. Neither component has a device interface.

## App behaviour

The existing forecast coordinator records a `charging_advice` comparison
in the explanation of its scheduled shadow decisions for the enabled
Brisbane EV-only profile at 7 kW and an 8.5 kW discharge planning limit.
The top-level decision and ranking stay unchanged. Between 9 am and 4 pm
the same worker reviews subsequent five-minute observations after the
collector grace period with the saved household forecast for up to 30 minutes.
The log records those interim outcomes. It skips missed intervals.
Unverified vehicle or forecast inputs can block the comparison.

The process-local ledger counts hypothetical purchases and resets on restart.
It assumes a 40 kWh home battery and applies the conditional $3.50 ceiling
only with overnight evidence. It cannot enforce a real spending limit.
Neither charging recommendations nor negative rates start equipment. The
only effect on the morning EV guard is a stricter dispatch check. While
two-day solar protection is recorded, keep at least 20% plus the remaining
household allowance. On the first morning decision the App also checks
the last stored observation from the previous evening. Both Solcast totals
must be healthy and below 40 kWh to restore this veto after a restart.
Missing evidence cannot establish two low-solar days.
Independent site and phase limits and a verified later charging requirement
are available in replay only. The App does not assume either.

Battery controls, additional EV schedules and active exports remain disabled.
Do not use an advisory ledger as proof that an action took place.

## Recovery

All times are in Brisbane. From 10 am until 4 pm the planner projects the
4 pm battery energy using the current solar and site demand, then five-minute
forecasts with 90% Solcast central estimate, 10% lower estimate and 120% of
household demand. This is a forecast blend, not a probability of success.

- Below 85% projected, arm recovery. Keep it armed until the projection reaches
  95%. A fresh drop below 85% can open another window. Grid purchases also
  stop at 95% actual charge. Solar can continue charging to 100%.
- A general import rate of 10¢/kWh or less qualifies. From 1 pm, allow up to
  15¢ while the projection is below 85%. At other times a price above 10¢
  needs at least 2¢ of net value per incremental kWh. Never exceed 15¢.
- Normally wait if forecast slots more than 0.5¢ cheaper have room to replace the
  projected shortfall to 95% with at least another 0.8 kWh of storage.
- Daily purchases normally stop at $2.50 gross and always stop at 30 additional grid kWh. This
  includes the household supply that would otherwise come from the battery
  during the purchase. Existing unavoidable grid demand is excluded. A credit
  cannot replenish the spending allowance. Brisbane midnight resets both.
- The warning `85_percent_unreachable` means even an optimistic allocation of
  remaining capacity at forecast prices under both limits falls short.
  The policy keeps the caps in place. An absence of warnings does not guarantee
  a refill.

## Exceptional budget for projected overnight depletion

The replay can test a higher **total daily ceiling** by setting
`exceptional_budget_aud` at the top of the JSON bundle or in Python
`Limits`. The default is $2.50 and the maximum is $3.50. This option only
applies with the standard $2.50 base budget. A lower base budget stays lower.

From 1 pm until 4 pm, use the higher ceiling only if the projected 4 pm
charge remains below 85% and a complete forecast through 5 am shows the
battery reaching 10% or less overnight. The overnight projection uses
forecast household demand without the daytime 20% uplift. The 10% test
allows a 2 kWh buffer above the modelled 5% floor on a 40 kWh battery.
Python callers can lower `Limits.severe_soc_pct` for sensitivity analysis.

Recheck every five minutes. Losing the forecast or recovering above the
trigger ends access to the extra allowance. Spending is retained in the
same ledger. `exceptional_spend_aud` is only the part of **this slot's
cost** over the base budget. It is included in `cost_aud`. Replay the
same ceiling on resume. The price, volume, power and charge target limits
remain in force. The warning about an unreachable 85% is still advisory.

## Existing EV session and unused import capacity

A plugged, at-home, actively charging EV can coexist with a battery purchase
only when the caller supplies a verified `concurrent` record. This permits
home-battery advice in the recovery window or at a profitable negative
general rate. The EV is already included in measured site demand. Its power
is never added a second time. The result can advise a home battery purchase
with `concurrent_recovery` set, and gives zero additional EV energy.
No discretionary battery offer survives this check.

Both site telemetry and the capacity record must come from the current
five-minute slot and be at most one minute old. Supply direct AC charger
power above zero and no higher than 7 kW or total site power. The caller
must have independently checked remaining site, per-phase, circuit and
inverter limits for the advised interval before setting `verified` true.
The planner cannot verify those limits from aggregate power or vehicle
battery telemetry. Manual, stale, ambiguous and pending sessions stay blocked.

`max_extra_import_kw` covers incremental grid demand, including the house
and car demand that storage would otherwise have supplied. For example,
with 8 kW total demand, 2 kW solar and 7.2 kW of verified extra import
capacity, replacing 6 kW of battery discharge leaves at most 1.2 kW for
grid charging. The model also applies its normal site and inverter limits.

## Expected charging later in the morning

Between 4 and 10 am, an optional `morning_need` record can protect energy for
a later EV session. Use a verified estimate available at the decision time,
at most five minutes old. Supply the additional AC energy expected from
storage after accounting for solar. Exclude the proposed top-up and any
load already included in the household allowance. A scheduled session or
declared requirement can justify that estimate. Vehicle SOC alone cannot.

At 3.5 kWh or more (half an hour at 7 kW), add the expected energy divided by
discharge efficiency to the higher applicable reserve, capped at battery
capacity. `later_ev_reserve_kwh` shows the added DC allowance. Preserve
household demand separately. Suppress discretionary sales and trim any
early EV offer to the remaining energy. A controller requiring complete
blocks must skip a block if the allowance is too small. The 7 am cutoff
for morning top-ups and manual overrides still apply. Absent evidence
leaves the original policy in place. Invalid supplied evidence blocks the slot.

## Changes in solar and household demand

Supply observations every five minutes. The planner can collect evidence from
9 am so that the first 10 am decision can use the preceding half hour. The
planner checks the following conditions on each call before deciding to wait.

| Signal in `solar_risks` | Evidence |
| --- | --- |
| `solar_downgrade` | The Solcast P50 energy for the same remaining slots through 4 pm falls by at least 20% against a forecast seen in the last 30 minutes. The current slot is excluded from both sums. |
| `solar_below_70_percent` | Total measured solar over the six completed five-minute slots is below 70% of the sum expected for those slots. |
| `household_above_forecast` | Measured non-EV use over those six slots exceeds the baseline demand forecast by at least 30% **and** at least 0.5 kWh. |
| `two_low_solar_days` | Protection for consecutive poor days is active, as described below. |

Each measured slot is compared with the forecast available immediately before
that slot. A gap breaks the six-slot comparison. Unknown EV demand prevents
the household comparison unless a verified household reading is supplied.
Low measured PV can also reflect curtailment. A signal does not establish a
cause or activate a purchase on its own.

With any signal active, a recovery purchase at up to 10¢/kWh or with at least
2¢/kWh estimated net value can move forward. Wait if enough capacity remains
at a discount **greater than 2¢/kWh** including the usual 0.8 kWh buffer.
`brought_forward` identifies a purchase that would otherwise have waited in
the same state. The afternoon fallback, trigger, targets, price and daily caps
still apply. Evidence is reassessed on every new slot.

## Consecutive low-solar days

Use the full local day Solcast totals for today and tomorrow. Both must be
strictly below `Limits.low_solar_kwh` (default 40 kWh). A healthy pair observed
on the same Brisbane date within the last 40 minutes can activate protection.
A stronger pair observed later that day releases it. Missing, stale or future
data cannot activate or release it. Protection carries through midnight until
7 am. A new low pair can extend it for another day.

While active, protect at least `Limits.protected_soc_pct` (default 20%, or
8 kWh for the model battery) for household use. Always respect higher reserves.
This limits elective withdrawals. Ordinary household use can still draw down
to the model floor. The policy never buys grid energy just to enforce 20%.

- Suppress discretionary battery exports. Normal surplus solar can still flow
  to the grid.
- Between 4 and 7 am cap a proposed battery-funded EV session at the smaller
  of its existing allowance and the usable energy after subtracting reserve and
  forecast household needs to solar crossover, then applying discharge efficiency.
  Clear the battery-funded EV allowance outside that window.
- During a planned grid purchase remove both elective battery withdrawals.
  Negative-price grid charging for the EV retains priority.

The caller supplies any existing, independently eligible EV or export offer.
The earlier opening applies only to battery-funded EV charging. The policy
clears any discretionary export before 5 am. The caller still checks export
eligibility, including positive prices, battery wear and the export window.
The returned `discretionary` amounts are maximum remaining allowances. They
never originate an offer, schedule a session or override charger checks.
An absent offer leaves these amounts absent. A blocked decision offers nothing.

## Negative general import rates

A fresh negative general rate opens an independent opportunity, including
outside the afternoon window. A negative feed-in rate alone never triggers it.
The first slot at 7 am is held for the daily morning stop. Any later
negative-price offer is a separate offline scenario and cannot extend a
morning session or authorise a start. Negative quotes
with less than one minute remaining are skipped. This is a modelling cutoff
and has not been established as sufficient time for physical control.

A fresh, plugged, idle vehicle at home gets first use of available capacity at
7 kW, up to its remaining AC energy requirement for 100%. Advice ends at the
earliest of the target, quote expiry and five-minute boundary. The model
suppresses home battery discharge during harvesting. Only increased grid
imports receive credit. An unplugged or full car leaves capacity for storage.

The first EV offer reserves only the EV and any household demand that moves
to the grid. It never includes a home battery purchase. The planner waits
for a later interval with confirmed charging, measured AC power and verified
unused capacity before modelling concurrent battery recovery.

The home battery must have room and an estimated net benefit of at least
2¢ per incremental kWh. The comparison includes displaced solar, grid imports,
changes in exports and incremental DC wear. An active EV is part of measured
site demand in both scenarios. The planner credits only incremental grid
imports, including those that replace battery discharge. Extra stored
energy receives no assumed morning sale value. Negative-rate decisions reserve
wear for residual energy. A future price gap ends all subsequent price benefits.

Missing vehicle state blocks harvesting. Stale, manual or pending vehicle
state blocks both harvesting and recovery. An active session requires the
capacity evidence above. Positive-rate recovery can be replayed without a vehicle
record using measured total site demand. Never infer an unplugged EV from
missing data.

## Running the replay

From a checkout with the package installed, use

```powershell
python tools/replay_charging.py docs/examples/charging.json
python tools/replay_charging.py docs/examples/solar_guard.json
python tools/replay_charging.py docs/examples/charging_refinements.json
```

Use `--output-json result.json` to save a report. All files use synthetic
snapshots. The second shows a 20% downgrade, a subsequent low pair, an
evening export veto, a 6 kWh morning EV offer reduced to 1.9 kWh and the
7 am cutoff. The third demonstrates the later EV reserve at 4:30 am and an active
vehicle sharing capacity with battery recovery. The public Python interfaces are
`charging.plan_charging(frame, ledger)` and
`charging_replay.replay_charging(snapshots, opening=...)` under
`energy_optimizer`.

| Input | Meaning |
| --- | --- |
| `at_utc`, `observed_at_utc` | Aware decision and observation times. Observation must be from the current slot, no later than the decision. |
| `issued_at_utc`, `quote_end_utc` | Already available forecast no older than 40 minutes and expiry of the current rate. |
| `battery_kwh`, `solar_kw`, `site_kw` | Stored DC energy, PV and whole-site AC demand. |
| `import_rate`, `export_rate` | Signed AUD/kWh, positive for import cost or export revenue respectively. |
| `healthy`, `manual` | Verified observation, price and forecast health, and any operator override. |
| `intervals` | Contiguous five-minute starts from the next slot. Include both solar estimates, baseline demand and both rates through 4 pm for recovery. Provide intervals through 5 am for the overnight comparison. Rates may be null after 4 pm. |
| `vehicle` | Optional verified status. Supply the AC requirement to target, including losses. A zero requirement means no EV energy requested. |
| `concurrent` | Optional evidence for an already active car. Supply `observed_at_utc`, `ev_kw`, `max_extra_import_kw` and `verified`. |
| `morning_need` | Optional evidence of later EV use. Supply `observed_at_utc`, `expected_ev_ac_kwh` and `verified`. |
| `household_kw` | Optional verified non-EV power within total site demand. A fresh idle vehicle also allows the planner to use total site load. |
| `solar_pair` | Optional healthy full-day estimates. Supply `observed_at_utc`, `today_kwh`, `tomorrow_kwh` and `healthy`. |
| `discretionary` | Existing offers in `ev_ac_kwh` and `export_ac_kwh`. Supply `home_need_kwh` for household use before solar covers demand and `reserve_kwh` separately, both in stored DC energy. |

The ledger assumes each proposed block is accepted. For a partial day supply
the opening local date, gross spend, incremental kWh, latch and previous slot
when available. To resume, pass the last result's `ledger` as `opening`,
including `history` (up to seven slots) and `protect_until_utc`. Replay
rejects repeated and out-of-order slots. The caller supplies the measured or
simulated battery state for each subsequent frame. Advice is not proof of
delivery. An operational ledger would require persistence and reconciliation
against actual measurements, including after restarts.

## Simulation assumptions and commissioning boundary

The defaults model 40 kWh capacity, a 2 kWh floor, 95% efficiency each way,
8¢ wear per discharged DC kWh, 8.5 kW maximum discharge and 9.999 kW combined
battery charging. The **7 kW home-battery grid rate and 10 kW whole-site import
ceiling are simulation assumptions**. The EV's 7 kW limit is separate.

Before attaching any execution path, verify the inverter's supported modes
and limits, actual site headroom, mutual exclusion with other controls, a
tested stop on expiry or lost communications, and delayed charger feedback.
The existing morning stop remains independent. There is no automatic export
or daytime EV start in this change.

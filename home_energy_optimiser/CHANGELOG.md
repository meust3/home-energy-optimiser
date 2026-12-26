# Changelog

## 0.8.22

- Continue scoring scheduled five-minute household demand forecasts during stale or missing vehicle telemetry when fresh, consistent station reports confirm the charger is disconnected, available, switched off and drawing zero power.
- Preserve the original observation and training exclusions. EV charging checks, limits and existing scores stay unchanged. Missing or conflicting station evidence keeps the reading excluded.
- Log the target time, eligibility source and number of scheduled scores after each successful commit, without recording household readings.

## 0.8.21

- EV-only charging can proceed regardless of the forecast calibration score or the number of qualifying days. The linked forecast identity, reserve, solar refill, station feedback, power limits, manual takeover and departure checks still apply. Mixed and battery decisions retain their calibration gates.
- Log morning plans, five-minute reviews, confirmation checks and guard outcomes in the App log and a rotating private decision file. Distinguish immediate energy from later proposals and acknowledged requests from physical charging.
- Allow the EV guard to finish processing completed tasks when a failed request queues a stop.

## 0.8.20

- Add an opt-in connection check from the running App to the AI Control Panel. The standard image uses two authenticated GET requests over mutual TLS and shows the last result in Home Assistant Ingress.
- Require a protected production bundle for discovery. Model processing and paid calls are disabled in this mode.

## 0.8.19

- Use weather, recent household demand, tracked presence and cooling context for scheduled verified-preferred forecasts. Retain the former household profile as the shadow comparison.
- Apply the same issued curve to shared reserve intervals. Preserve the original profile for calculating recent errors and keep calibration separate by model version.
- Use the existing bulk state read and hourly cache. No new provider calls, device controls, schedules or schema changes.

## 0.8.18

- Start reviews at 4 am for the Brisbane EV-only profile targeting 100% by 7 am. The first eligible block starts at 4:05 am. The guard still defaults to off.
- From the 5 am review, use the central Solcast forecast after 9 am in the second refill check. Keep the conservative household reserve, the 4 pm refill goal and manual takeover.
- Recheck the household allowance before starting or extending a session. Two consecutive low-solar days can raise the morning reserve.
- Compare afternoon recovery and negative prices in advisory mode. No battery settings, exports or additional charger sessions are triggered by these comparisons.

## 0.8.17

- Keep the EV guard connected through quiet periods and verify its first monitoring cycle before reporting readiness.
- Recheck charger and household limits at each renewal. Keep automatic stop timers active when commands target unrelated rooms or devices.

## 0.8.16

- Review morning EV charging every five minutes while protecting household demand and targeting a full home battery by 4 pm.
- An optional EV guard can start and stop the configured charger, with a 7 am Brisbane cutoff and alerts in Home Assistant and on the configured phone. It defaults to off. Battery and export controls remain disabled.

## 0.8.15

- If a database timeout interrupts a household shadow forecast input, the app retries that read once with a 1.5 second limit. Logs identify the failure stage. The forecast must still be recorded before its first target. The issued forecast, reserve settings and read-only battery behaviour are unchanged.

## 0.8.14

- With a chart charger configured, each collector cycle reads the last three completed five-minute intervals from Home Assistant Recorder. The optimiser stores timestamped station power samples and uses them to fill missing EV chart intervals. Short updates between polls are retained, including zero-power readings.

## 0.8.13

- Scheduled household shadow forecasts use a narrower publication lookup and retry it once after a database cancellation. The original issue-time and pre-target pairing rules still apply.

## 0.8.12

- Scheduled household forecasts now record a versioned shadow comparison. The dashboard shows its pre-target prediction, input source, input age and signed adjustment. The operational baseline continues to supply reserve and advisory calculations.

- The EV validation report adds a versioned comparison alongside the original ten-session result. It recovers complete five-minute intervals on either side of a session-counter decrease using the existing Recorder samples.
- Fresh charging status, positive station power and a return to idle and zero power can flag a provisional charge for reconciliation. A provisional entry carries no final energy and does not count toward the ten provider-completed sessions.

## 0.8.11

- Validate each provider-completed EV charge on the appliance. The EV validation report compares the first ten sessions using matched household readings.

## 0.8.10

- Display issued forecasts, total site demand, eligible household actuals and the EV contribution with its source. Show the recorded battery advisory and its applicable window.
- Optionally record charger evidence with the existing collector. Import reviewed historical EV evidence using the existing capture tables.

## 0.8.9 - controlled update candidate

- Fix cancelled dashboard requests, visibility recovery, blocked browser storage and skip-link navigation.
- Bound weather and captured-forecast tables on narrow screens and preserve accessible keyboard scrolling.
- Clarify forecast-version overlap, the accuracy query limit, recent weather cycle counts and observation weather context.
- Presentation-only fixes from PR #31. No migration, archive rewriting, collector changes or option changes. Preserve existing weather collection and the 1,000-call cap.

## 0.8.8

- Exclude household baseline training rows when configured EV telemetry is stale or unknown and direct AC power is unavailable. Preserve raw household measurements and core collection health.
- Preserve the exclusion during historical reprocessing and record the baseline policy version. Fresh idle, unconfigured monitoring and existing direct AC handling keep their behaviour.
- No schema migration or automatic historical repair. Existing weather configuration, budgets, context corrections, schedules and hardware safety settings are unchanged by this release.

## 0.8.7 - weather archive candidate (not published)

- Adds optional ten-minute One Call 4.0 collection, a durable 900-attempt budget
  beneath the separately confirmed 1,000/day provider cap, and immutable forecast
  receipts/history. Collection and cap confirmation remain disabled.
- Requires explicit migration from `20261024_01` to `20261101_01` even while
  weather is disabled. Startup never migrates. Empty-weather physical rollback
  preserves legacy history; a nonempty archive intentionally blocks downgrade.
- Rollback locks all six archive tables before bounded emptiness checks and
  refuses a busy reader/writer before dropping anything. Existing legacy weather
  context is outside this rollback boundary.
- Adds private durable page recovery and GET-only Ingress history; no new worker,
  hardware command, production activation or weather-driven decisioning.
- See [the controlled update preparation](../docs/Testing/v087_update_preparation.md)
  for backup, migration, recovery and acceptance gates before any publication.

## 0.8.6 - reconciled App update

- Improves elapsed forecast actuals, missing-data explanations, collection incident
  diagnostics and qualified solar reporting, preserving v0.8.5 scoring guarantees.
- Includes optional review/SDK support and offline Jev/SEMS tooling. Standard builds
  omit the AI SDK; no new live integration or hardware authority is activated.
- No schema change from installed v0.8.5 (`20261024_01`). Preserve protected options;
  operational non-HOLD selection and retention remain disabled.
- Restore-tested backup and App rollback to v0.8.5 are required before cutover.
  See [the runbook](../docs/Testing/v086_deployment_20261031.md).

## 0.8.5 - deployed 25 October 2026

- Introduced the transactional pending-score inventory and revision `20261024_01`.
- Retained acceptance verifies two natural cycles and HOLD/no-command policy.
  The 31 October live preflight confirms this App version and schema already run.
- Independent installed-byte attestation was not established by that acceptance.

## 0.8.3 - scoring reliability candidate (not published)

- Selects pending forecast scores in bounded ID ranges while preserving oldest-first
  order, existing eligibility rules and transactional rollback.
- Records safe scoring subphase timings, counts and SQLSTATE without SQL parameters,
  credentials or household payloads.
- Uses a consistent PostgreSQL scoring snapshot and a bounded selection budget.
  Smaller individual queries require more round trips; total work is not eliminated.
- Constrains runtime dependency resolution to the retained v0.8.2 package baseline.
- No forecast-model, solar, reserve, profile, dependency, migration, retention or
  hardware-control change. Historical scores and captures are not rewritten.

## 0.8.2 - candidate

- Preserves canonical capture JSON, including signed zero, in a versioned storage
  envelope so PostgreSQL JSONB cannot change the body hash on round-trip.
- Reads existing capture objects without rewriting or relaxing their hashes.
  Both logical bodies and stored envelopes keep the existing 2 MiB limit.
- No migration, profile, reserve, selector, outcome or hardware-control change.
  New storage requires this reader; keep this version for containment.

## 0.7.0 - release candidate (not published)

- Adds optional mapped indoor/current-weather context collection and immutable
  archived weather snapshots. Collection is disabled by default and the mapping
  is empty until separately approved activation.
- Reuses Met.no through existing Home Assistant states. The corrected hourly HA
  cache is a separate HA-side setup; Energy remains GET-only. Failed/restored or
  oversized cache payloads stay unavailable and retain prior attributes honestly.
- Requires manual migration 20260927_01 -> 20261005_01 even with context disabled.
  Adds only context_observations and weather_context_snapshots; startup never
  migrates. Original records/calculations are not rewritten and forecasts do not
  consume the new context yet.
- v0.6.5 rejects the new schema. Tested compatible code with context disabled is
  the non-destructive recovery path for the supported scenario; physical downgrade
  deletes context/weather history and requires separate explicit approval. See
  docs/forecast_context_collection.md and the final local runtime report.
- No physical outdoor sensor or metered HVAC power is implied by the initial
  mapping. Forecast models, calibration, reserves, shadow policy, non-HOLD gates,
  AI routing, retention and outcome-v2 comparative nulls remain unchanged.

## 0.6.5 - release candidate (not published)

- Assembles complete action-window household demand from compatible linked
  prealignment reserve intervals and aligned operational forecast intervals,
  without double counting, reserve EV demand or filling later forecast gaps.
- Separates signed HOLD reserve margin from nonnegative available energy; unknown
  values remain unavailable and a shortfall does not prevent no-command HOLD.
- Applies the existing one-second price-gap tolerance to each internal boundary;
  endpoints stay strict and prices retain represented-duration weighting.
- Marks new calculations `battery-shadow-evidence-v2`. Dashboard and replay retain
  explicit legacy semantics and label unknown calculation semantics unavailable.
- No historical recalculation, schema migration or new decision authority.
  Policy, assumptions, physical limits and HOLD-only gates are unchanged.
  Outcome-v2 selected-versus-HOLD, hindsight, regret and simulated reserve safety
  remain unavailable. Corrected inputs may change future diagnostic values.

## 0.6.4 - 2026-10-03

- Retains allowlisted Solcast half-hour P10/P50/P90 power forecasts in existing
  observation JSON for time-based recharge analysis; no schema migration.
- Adds an explicit offline morning-export planner and replay tool with linked
  reserve, calibration, power, recharge and economic gates. No scheduled activation.
- Keeps HOLD-only production recommendations, retention disabled, and GET-only
  hardware access. The reserve estimator is unchanged; hardware controls remain absent.
- Historical snapshots without interval solar or export/discharge limits remain
  blocked; model comparisons are not measured savings.

## 0.6.3 - 2026-09-27

- Bounds forecast scoring scans and adds the scoring index in revision `20260927_01`.
  Stop the App and take a verified backup before the controlled index migration.
- Separates PV plausibility from AC power limits, with a configurable 20 kW PV default.
- Adds opt-in GoodWe runtime timestamp evidence for SOC freshness; missing or stale
  evidence blocks recommendations. Historical freshness evidence is not rewritten.
- Distinguishes query cancellation, lock timeout and connection failures, and records
  the failed coordinator phase without exposing SQL or credentials.
- Preserves HOLD-only operation, disabled retention and read-only hardware access.

## 0.6.2 - 2026-09-13

- Shows all persisted forecast points even when actuals are missing, and rebuilds
  the dated time axis for the selected horizon. Preserves run selection on refresh.
- Excludes unhealthy and baseline-ineligible actuals from baseline comparisons,
  including known charging without measured charger AC power. Reports exclusions.
- Preserves genuine forecast errors, stored evidence, model and scoring policies.
- Uses revision `20260905_01`; no migration from v0.6.1. HOLD-only and retention
  settings remain unchanged; no hardware-control path is added.

## 0.6.1 - 2026-09-12

- Corrects observed outcome value using paired slot energy/prices and partial
  interval overlap; missing or invalid data leaves whole-window totals unavailable.
- Appends scoring v2 without changing original decisions or legacy v1 outcomes.
- Withholds unsupported HOLD comparisons, hindsight, regret and simulated reserve
  safety until a counterfactual model is validated; labels legacy dashboard values.
- Requires the existing revision `20260905_01`; no migration from v0.6.0.
- Keeps the existing coordinator, HOLD-only recommendation gate and retention
  defaults. No device command or Home Assistant write path is added.

## 0.6.0 - 2026-09-05

- Adds opt-in, HOLD-only-by-default battery shadow decisions after linked forecast
  and reserve persistence in the existing coordinator.
- Adds immutable candidate evidence, append-only simulated outcomes, exact
  calibration/rollup gates, and database-enforced no-command records.
- Adds bounded GET-only Decisions and Forecast vs Actual views plus safe health
  and progress status.
- Requires manual additive revision `20260905_01`. The App performs no migration,
  retention, Home Assistant service call, device command, or trade.

## 0.5.2

- Uses independent date/horizon calibration rollups and conservative linked-run
  tradable gating.
- Rejects materially negative household demand from derived training/scoring
  while preserving raw telemetry.
- Adds read-only Solcast-versus-realised-PV diagnostics.
- Requires Alembic revision `20260814_01`; retention remains disabled.

## 0.5.1

- Corrected operational forecasts to 288 aligned five-minute slots.
- Added EV-aware training provenance, calibration/storage visibility, and
  disabled-by-default bounded retention.
- Hardened daily retention to 30,000 detail rows per table in short batches,
  isolated current-model calibration cohorts, and persisted reserve alignment-gap
  reconciliation. Existing installs keep retention off by runtime default.
- Requires Alembic revision `20260813_01`; production is already at this revision,
  so this App update needs no schema migration. No startup migration or Home
  Assistant/device write path was added.

## 0.5.0

- Adds opt-in scheduled Forecast Operations with genuine out-of-sample forecasts,
  delayed scoring, and complete advisory reserve audit persistence while retaining
  one collector and one application process.
- Adds bounded GET-only Forecast Operations, Forecast Accuracy and Reserve
  History views. There are no run-now or mutation routes.
- Requires explicit Alembic revision `20260812_01` before App update. The App
  never migrates PostgreSQL on startup and scheduled Forecast Operations remain
  disabled by default.
- Keeps UID/GID 10001, Supervisor watchdog behaviour, PostgreSQL fail-closed
  startup and the strict read-only hardware boundary.
- Preserves the v0.4.1 normalized power-sign configuration, diagnostics, and
  backup-gated historical repair.
- Adds no Home Assistant write or device-control capability.

## 0.4.1

- Added validated App options for grid/battery signs, confidence, supporting
  samples, and balance tolerance, with unknown/unconfirmed safe defaults.
- Enabled the existing collector to derive normalized grid and battery directions
  for new observations when signs are explicitly configured.
- Added a clear unconfigured-sign empty state and current sign configuration on
  Data Quality.
- Added backup-gated, audited, idempotent historical flow repair that protects
  confirmed rows and preserves raw, BYD, EV, and manual-annotation data.
- Added no database migration, forecasting change, Home Assistant write, or
  device-control path.

## 0.4.0

- Added optional read-only vehicle charging, plugged, online, SOC, home/away, and
  freshness telemetry configured through App options.
- Added a vehicle status card, SOC history, state markers, reserve context, and EV
  data-quality warnings without adding controls.
- Excluded fresh confirmed charging from household baseline learning when direct
  charger AC power is unavailable; measured house load remains unchanged and no EV
  power is invented.
- Stored vehicle battery power only as explicitly labelled raw vehicle-side data,
  never as charger AC demand.
- Requires additive database migration `20260811_01` before App update; migration
  remains an explicit operator step and is not run at startup.
- Retained GET-only Home Assistant access, UID/GID 10001 runtime, protected App
  options, PostgreSQL fail-closed startup, and no device-control path.
- This package was subsequently validated on the production Home Assistant OS
  host.

## 0.3.2

- Fixed forecast metadata wrapping and introduced a stable responsive key/value
  layout.
- Added intentional empty states for missing grid and battery chart data while
  retaining accessible tables and any valid series.
- Distinguished reserve fields that are unavailable in a run from fields not
  stored by the current schema.
- Replaced repeated unavailable directional-flow labels with one concise note and
  improved card, table, desktop, tablet, and narrow-screen layouts.
- Retained local HTML, CSS, JavaScript, and SVG assets with no analytics or
  external frontend dependencies.
- Made no API, collector, database, forecast, reserve-estimation, security,
  Ingress, Home Assistant service, or device-control changes.

## 0.3.1

- Added detailed App-page documentation and an App-local user-facing changelog.
- Updated the Home Assistant image metadata to use the current `app` type label.
- Made no dashboard, API, collector, database, forecast, reserve, security,
  Ingress, Home Assistant service, or device-control changes.

## 0.3.0

- Added an administrator-only Home Assistant Ingress dashboard with Overview,
  History, Forecasts, Reserve, and Data Quality views.
- Added a bounded GET-only dashboard API.
- Added local HTML, CSS, JavaScript, and SVG charts with no external frontend
  assets or analytics.
- Displays existing stored forecasts and reserve estimates only; it does not add
  a forecast scheduler or change forecasting algorithms.
- Made no database schema changes, Home Assistant service calls, or device-control
  changes.

## 0.2.1

- Fixed access to Supervisor's root-owned mode-0600 options file.
- Retained the unprivileged UID/GID 10001 application runtime.
- Made no collector or database behaviour changes.

## 0.2.0

- Added the initial Home Assistant App collector deployment.
- Added external PostgreSQL support and Supervisor Core API authentication.
- Kept collection strictly read-only.

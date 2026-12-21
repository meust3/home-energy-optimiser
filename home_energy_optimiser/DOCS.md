# Home Energy Optimiser

## EV evidence on the household forecast

The Overview and Forecasts pages show the issued forecast, eligible household actual,
total site demand, and the available EV contribution. The data table identifies the
source of each EV value. Linked battery recommendations include the recorded time and
applicable window. Missing EV power appears as a gap.

Set `ev_chart_charger_prefix` to the common part of the station sensor names, for
example `sensor.ev_charger_example` for `sensor.ev_charger_example_charging_power`.
The existing five-minute collector records charger evidence after saving the core
observation. The default empty value disables this optional capture. Nearby updates
of an advancing session counter give a mean power estimate. A fresh station power
sample can supply a labelled fallback. The household forecast and its scores use
their existing inputs.

The `tools/import_ev_chart_history.py` command imports a reviewed five-minute overlay
into a private file with `--offline-sqlite PATH`. An explicitly selected
`--configured-database` uses the existing capture tables. An identical import is
safe to repeat. Conflicting evidence for an existing historical slot raises an error.

## Optional archived weather (disabled pending review)

The app includes optional ten-minute One Call 4.0 collection with bounded 48-hour
pagination and immutable forecast history. `weather_collection_enabled` and
`weather_provider_cap_confirmed` both default false. The account cap must remain
1,000/day; a shared durable local 900-attempt rolling budget protects collection.
Keys and location are entered only in private Supervisor options after review.
The Weather archive dashboard is GET-only. Weather never controls devices or
replaces Solcast. See `docs/integrations/weather-collection.md` in the repository
for migration, recovery, privacy and activation requirements. This change does not
deploy, migrate production or enable collection.

## Prepared candidate: v0.8.7 (not published)

Weather collection and provider-cap confirmation stay disabled. The update needs
an explicit `20261024_01` → `20261101_01` migration and a fresh restore-tested
external PostgreSQL backup, separately from the Home Assistant App backup.
Rollback to v0.8.6 requires an empty-weather physical downgrade; a nonempty
archive must be preserved. No release, production migration or update is
authorized by this preparation. See [the controlled update runbook](../docs/Testing/v087_update_preparation.md).

## Historical v0.8.6 acceptance

The recorded v0.8.6 update retained schema `20261024_01`; its no-migration statement
applied only to that older transition. It does not apply to v0.8.7. See the retained
[v0.8.6 acceptance record](../docs/Testing/v086_production_acceptance_20261031.md).
The prepared v0.8.7 runbook above owns the next update and rollback requirements.

## Historical release transitions

Version 0.7.0 is a local release candidate for optional forecast-context
collection. Collection defaults to disabled and the mapping defaults to empty.
It requires manual migration to `20261005_01` even while disabled. Forecasts do
not consume this context yet; existing data/calculations and HOLD-only boundaries
remain unchanged. Met.no hourly cache setup is separate from Energy's GET-only
client. The initial mapping establishes neither a physical outdoor sensor nor
metered HVAC power.

v0.6.5 rejects this schema. Compatible v0.7.0 code with context disabled is the
tested non-destructive recovery path for the supported context-specific scenario.
Physical downgrade deletes context/weather history and requires separate approval.
See [the maintained context migration/recovery runbook](../docs/forecast_context_collection.md).
Publication, live cache setup, migration, installation and activation each remain
separate approval steps. Older release sections below apply only to their named
code/schema transitions.

Version 0.6.5 is a release candidate, not yet published or deployed. It corrects
shadow evidence with compatible partial-window household-demand assembly, signed
HOLD reserve margin separately from clamped available energy, and per-boundary
price tolerance. New calculations use `battery-shadow-evidence-v2`; legacy and
unknown markers retain explicit display semantics. Existing records are untouched.
No schema migration is required from v0.6.4 (`20260927_01`). Policy, assumptions,
physical limits and no-command authority remain unchanged; outcome-v2 comparative
economic fields remain unavailable. See the v0.6.5 release preparation notes.

Version 0.6.4 retains the existing schema `20260927_01`; no migration is
required from a running v0.6.3 installation. It preserves Solcast half-hourly
P10/P50/P90 forecasts in observation JSON and adds an explicit offline morning
export diagnostic. Production recommendations remain HOLD-only, retention stays
disabled, and no hardware control or scheduled export planner is introduced.
Take a fresh backup and validate its isolated restore before a controlled update.
Older migration instructions below apply only to their named releases.

Version 0.6.1 corrects observed outcome accounting and appends scoring v2. HOLD
comparisons, hindsight, regret and simulated reserve safety remain unavailable
until a counterfactual model is validated. Existing v1 rows remain audit-only.
This update retains schema `20260905_01`; do not migrate an existing v0.6.0 database.
Keep non-HOLD selection and retention disabled. No hardware command is issued.

## v0.6.0 shadow options

Version 0.6.0 adds `shadow_decisioning_enabled` (false),
`shadow_allow_non_hold_recommendations` (false),
`shadow_decision_interval_minutes` (30),
`shadow_decision_max_runtime_seconds` (60),
`shadow_min_expected_value_aud` (0.25), and
`shadow_outcome_scoring_delay_minutes` (10). Constraint options default to zero,
meaning unknown/infeasible rather than zero-priced or unlimited. Enable candidate
analysis first while leaving non-HOLD selection false. The result is data only and
always says no command was issued.

Revision `20260905_01` adds shadow history only. It is a manual migration;
downgrade to `20260814_01` discards shadow records but preserves observations,
forecasts, scores, reserve audits, and BYD fields. The Decisions and Forecast vs
Actual views use bounded GET-only APIs and offer no execute/run controls.

## v0.5.2 calibration-integrity options

The existing `calibration_window_days` option is joined by
`calibration_min_complete_days` (7),
`calibration_complete_day_coverage_percent` (95),
`calibration_min_weekday_days` (5), and
`calibration_min_weekend_days` (1). Old option files remain valid because the App
parser supplies these defaults. These are project heuristics, not universal
standards. Retention stays `false`, and all dashboard/API routes are GET-only.

Schema revision `20260814_01` must be applied by an operator before updating the
App. The App never migrates a database. Downgrade removes only the new rollup
evidence fields; detail observations, forecasts, scores, and reserve rows remain.

## v0.5.1 forecast calibration and hygiene options

New installs default `demand_training_policy` to `verified_preferred`. Detailed
points/scores default to 90 days and run/reserve/operation metadata to 365 days.
`retention_enabled` remains false until aligned collection and calibration are
healthy. `calibration_window_days` defaults to 30. These add no control capability.

Existing v0.5.0 persisted overrides are merged over the new manifest defaults by
Supervisor, and the App parser independently defaults omitted keys. The effective
values are therefore `verified_preferred` and `false`. For this production
installation, explicitly save both values in the App UI after update and do not
enable retention during the upgrade. When later enabled, retention runs once daily
in at most six 5,000-row detail transactions (30,000 rows/table/day versus an
estimated 13,824 created).

## v0.5.0 forecast operations options

Production is already expected at `20260813_01`; verify that revision before
installing v0.5.1, but do not run an unnecessary migration. The App never migrates
on startup.

```yaml
forecast_operations_enabled: false
forecast_interval_minutes: 30
forecast_horizon_hours: 24
forecast_alignment_minutes: 30
forecast_scoring_delay_minutes: 10
forecast_max_runtime_seconds: 120
reserve_snapshot_enabled: true
```

Start with operations disabled and confirm collector, PostgreSQL and Home Assistant
health. Enabling operations adds only one lightweight thread inside the current
process. The collector has priority, attempts are restart-deduplicated in PostgreSQL,
and forecast/reserve failures have separate warning/degraded health. Forecast
Operations, Accuracy and Reserve History are read-only; there is no run-now button
or endpoint. Every reserve result is advisory and records `command_issued = false`.

Home Energy Optimiser is a Home Assistant App that collects energy telemetry at
five-minute intervals, stores it in an external PostgreSQL database, and presents
the stored information in an administrator-only Ingress dashboard. It provides
explainable, advisory analysis; it does not operate energy equipment.

Version 0.5.2 is operational on the production Home Assistant OS host at Alembic
revision `20260814_01`. Version 0.6.0 is the released successor and requires an
explicit upgrade to `20260905_01`; startup never runs migrations or historical
repair automatically.

## Morning EV guard

The dashboard and battery recommendations remain read-only. The optional EV
guard uses the Core WebSocket through Supervisor. The only service targets
are the configured SEMS charging switch, persistent notifications and the
configured mobile notification service. No inverter, export or Modbus writes
are available.

Leave `ev_guard_enabled` false for commissioning. Set
`ev_guard_charger_switch` to the monitored station's matching
`_start_charging` switch and `ev_guard_notify_service` to the owner's
`mobile_app_…` service name. With both set, startup checks identity,
service registration, subscriptions and station reports once without calling
services. Check the App log for the EV wiring result. Empty values skip this
check. Keep private entity names in App options.

Enabling the guard requires EV-only solar headroom, forecast and reserve
operations, vehicle telemetry, validated power limits, a 100% vehicle target
and 07:00 daily departure in Brisbane. Confirm the station is manually
controllable and no other controller owns it. During an owned session
the guard can send a stop without waiting for a telemetry update. If the App,
Home Assistant or SEMS fails, a stop and both alerts may be undeliverable.
Check the vehicle and stop locally if necessary. A command from the operator
relinquishes control for the local day. Check an unresolved session locally
before clearing it by a manual station action.

The Brisbane EV-only profile targeting 100% by 07:00 starts reviewing at
04:00. The first possible block starts at 04:05. From 05:00 the second
refill check uses the central solar forecast for generation after 09:00.
Earlier reviews use a 90% central and 10% low blend for those intervals.
The morning household allowance remains based on the low forecast.
The live check reserves this allowance before a start or renewal.

With the v8 headroom policy, forecast calibration is informational for
EV-only reviews. The forecast identity must still match. Battery and export
calibration requirements are unchanged. Check the App log or the rotating
private file `/data/ev-session/decisions.jsonl` for five-minute reviews, reasons,
next-block energy and guard outcomes. A plan can be vetoed at the station.
The [log guide](../docs/solar_headroom.md#five-minute-decision-log) explains
how to distinguish an offer from an acknowledged request.

With the guard on at 7 kW and the discharge planning limit at 8.5 kW,
the App also records [charging comparisons](../docs/charging_recovery.md).
These are estimates. Battery purchases, exports, simultaneous charging
and negative-price starts have no control path. Consecutive low-solar
days can only tighten the EV reserve.

The [planner and supervision guide](../docs/solar_headroom.md) covers
reserve, recharge, manual takeover, timestamps and offline replay.

## PostgreSQL requirements

The App requires a reachable external PostgreSQL database with the project's
current Alembic schema revision. Startup fails closed if the database cannot be
reached, authentication fails, or the schema revision differs. The App never
falls back to SQLite.

Create a dedicated least-privilege application account and configure PostgreSQL
to accept connections from the Home Assistant host. Use a hostname placeholder
such as `YOUR_NAS_HOST` when recording or sharing configuration. Keep database
credentials out of screenshots, logs, and support requests.

The PostgreSQL operator is responsible for database backups, restore testing,
retention, and database-server security. App backups are not a substitute for a
tested PostgreSQL backup.

## Configuration

- `db_host`: PostgreSQL hostname, for example `YOUR_NAS_HOST`.
- `db_port`: PostgreSQL listener port configured on the database server.
- `db_name`: Database containing the Home Energy Optimiser schema.
- `db_user`: Dedicated PostgreSQL application user.
- `db_password`: Password for the PostgreSQL application user. Store it only in
  the protected App configuration field.
- `timezone`: IANA timezone used for local display and scheduling boundaries.
- `health_max_observation_age_seconds`: Maximum accepted age of the latest
  observation before the health endpoint reports stale collection. The allowed
  range is 300 to 3600 seconds.
- `grid_power_sign`: `unknown`, `positive_export`, or `positive_import`.
- `battery_power_sign`: `unknown`, `positive_discharge`, or `positive_charge`.
- `sign_convention_confidence`: `unconfirmed`, `low`, `medium`, or `high`.
- `sign_convention_supporting_samples`: Non-negative validation sample count.
- `balance_tolerance_w`: Positive residual tolerance in watts.
- `ev_vehicle_enabled`: Enables optional read-only vehicle state collection.
- `ev_charging_entity`, `ev_plugged_entity`, `ev_online_entity`,
  `ev_soc_entity`, `ev_battery_power_entity`, `ev_telemetry_updated_entity`, and
  `ev_location_entity`: Installation-specific optional IDs; empty means
  unconfigured.
- `ev_home_state`: Tracker state interpreted as at home.
- `ev_telemetry_stale_seconds`: Maximum dedicated vehicle telemetry age; defaults
  to 900 seconds.

The App receives `SUPERVISOR_TOKEN` from Home Assistant Supervisor at runtime and
uses it with the Supervisor Core API proxy. Users do not need to create or enter a
Home Assistant long-lived access token. The token is not displayed by the App.

Generic sign defaults are unknown/unconfirmed with zero samples. For this
installation only, the validated example is:

```yaml
grid_power_sign: positive_export
battery_power_sign: positive_discharge
sign_convention_confidence: high
sign_convention_supporting_samples: 175
balance_tolerance_w: 250
```

Do not treat these installation-specific directions as universal defaults.

## Starting and opening the App

1. Configure every required database field and save the App configuration.
2. Start the App and review its log for a successful database, schema, and Home
   Assistant readiness check.
3. Enable **Start on boot** so collection resumes after Home Assistant restarts.
4. Keep **Watchdog** enabled so Supervisor can monitor the non-secret health
   endpoint and restart an unhealthy App.
5. Select **Open Web UI**, or select **Energy Optimiser** in the Home Assistant
   sidebar. Dashboard and API routes are available only through authenticated,
   administrator-only Ingress.

## Dashboard pages

- **Overview** shows the latest stored energy state and recent summary data.
- **History** charts stored observations over a bounded time range.
- **Forecasts** compares persisted forecast points with available actual values.
- **Reserve** shows persisted advisory reserve estimates and their recorded
  context.
- **Data Quality** reports collection health, missing values, freshness, and the
  configured power-sign evidence.

Unavailable values remain unavailable rather than being shown as zero. Forecasts
and Reserve show truthful empty states when no persisted runs or estimates exist;
opening those pages does not run a forecast or reserve calculation. The App has no
forecast scheduler.

If normalized grid and battery values are all null because signs were unknown, the
charts say that sign conventions are not configured. A genuinely empty period
keeps the generic missing-data message. Historical repair remains a separate,
backup-gated operator command documented in the repository runbook.

Optional vehicle telemetry distinguishes plugged, charging, online, SOC, home/away,
and freshness. Raw vehicle battery power remains supporting vehicle-side data and
is not independently measured charger AC demand. Confirmed fresh charging rows are
excluded from baseline learning without inventing EV power, but complete EV energy
separation remains deferred until charger AC power is integrated and validated.

## Historical normalized-flow repair

Repair is never automatic. On the trusted operator workstation, create and
restore-test a fresh PostgreSQL backup, record counts, stop all collectors, and set
`DATABASE_URL` plus the five reviewed sign environment variables. Run
`python tools/reprocess_observations.py` for the default dry run. After reviewing
the report, apply with
`python tools/reprocess_observations.py --apply --backup-verified`.

The production symptom does not require `--override-confirmed`; that exceptional
flag is only for a separately reviewed correction of confirmed derivations. The
repair preserves raw power, BYD fields, EV classification and manual annotations,
and creates derivation audit records. Restart exactly one collector afterward.

## Troubleshooting

### App will not start

Confirm all required configuration fields are present, PostgreSQL is reachable,
and Supervisor can provide Home Assistant Core API access. Review the App log;
startup errors are intentionally secret-safe.

### Database authentication failure

Verify `db_host`, `db_port`, `db_name`, and `db_user`, then re-enter
`db_password`. Confirm the PostgreSQL role has the required least-privilege access
and that server access rules permit the Home Assistant host.

### Schema revision mismatch

Do not bypass the startup check. Back up PostgreSQL, then apply the repository's
documented migration procedure from a trusted administration environment. Restart
the App only after the expected revision is present.

### Blank dashboard

Wait for the App startup checks to complete, reload the Ingress page, and inspect
the App log and Watchdog health. A new database can legitimately contain too
little data to chart.

### Dashboard returns 403

Open the dashboard through Home Assistant's **Open Web UI** action or sidebar as
an administrator. Direct access to the internal App port is intentionally denied.

### Stale observations

Check Home Assistant entity availability, database connectivity, App logs, and
the configured `health_max_observation_age_seconds`. Do not replace missing
telemetry with invented values.

### No forecast data

The dashboard reads stored forecast results only. Confirm an existing supported
forecast workflow has persisted data; the App does not schedule or calculate
forecasts when a page is opened.

## Migration and rollback

Before production migration, validate the exact commit image and immutable v0.4.0
tag, merge the release, and confirm Home Assistant offers the update without
installing it. Then create and restore-test a custom-format PostgreSQL dump, record
all application-table counts, stop v0.3.2 and every other collector, apply
`python -m alembic upgrade head` from reviewed v0.4.0 source, run
`python tools/check_database.py --application-readiness`, and require revision
`20260811_01` with unchanged counts. Immediately update and start v0.4.0. See the
repository vehicle-integration runbook for the exact sequence.

## Rollback to 0.3.2

Prefer stopping the failed App and running the reviewed Windows v0.4.0 collector
against unchanged PostgreSQL revision `20260811_01` with exactly one collector.

Before App rollback, take and verify another PostgreSQL backup and stop every
collector. Restore the verified pre-v0.4.0 dump or run
`python -m alembic downgrade 20260810_01` from reviewed v0.4.0 source. The downgrade
removes only the nine nullable vehicle fields and therefore discards EV telemetry
collected after v0.4.0 began while preserving legacy rows and fields. Confirm the
old revision, unchanged legacy counts, and absent EV columns before installing and
starting v0.3.2. Never use `alembic stamp` as a physical rollback.

### EV validation on the appliance

Configure the charger prefix, the independent household-load sensor in
`ev_validation_reference` and the original cohort timestamp (including UTC
offset) in `ev_validation_start`. Leave both validation options blank to disable.
Recorder history must cover site power, independent household demand, station
power and session energy. Keep the original values across updates and restarts.

The existing scheduler reads witnessed charge completions when the collector is
idle. It fetches a bounded page of recorder history per turn and resumes from its
private working files under `/data/ev-validation`. Open **EV validation report**
on the app dashboard for progress, the last successful check and the first ten
sessions. Additional charges continue to be checked. A missing reference remains
visible as zero matched intervals. Sessions are compared against the session
counter on the same five-minute intervals. Positive bias means the estimate
exceeds independent household load. The full ten-session comparison is also
saved as analytical evidence in PostgreSQL. Review coverage, gaps, the individual
sessions and the leave-one-session-out result before interpreting any improvement.

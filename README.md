# Home Energy Optimiser

[Morning solar headroom](docs/solar_headroom.md) adds an opt-in shadow
comparison that defaults to EV charging only. An unplugged car produces
HOLD in this mode. A vehicle percentage target can bound each top-up using
fresh car telemetry and a configured weekday or weekend departure. Sales
can be evaluated separately. At 80 kWh or more
forecast for the day it models a 10% reserve, falling to 5% after 30 minutes
of measured solar surplus. The normal floor is 20%. The existing coordinator
reviews each five-minute morning reading and offers the next complete
interval. From 9 am, a blend of 10% P10 and 90% P50 may support additional
pre-departure charging or unplugged battery sales if the home battery is
projected to refill by 3:30 pm. Sales require positive feed-in prices and
must cover wear, lost export revenue and the value of any P10 shortfall.
The overall target remains 4 pm. The [EV session guard](docs/solar_headroom.md#ev-session-supervision)
can replay delayed feedback, manual intervention and a 7 am Brisbane
cutoff. The App can also supervise one SEMS charging switch and send
recovery alerts. Automatic starts default to off. Battery control and
grid sales remain advisory.

> Last verified operational update (2026-10-17): App **v0.8.4 Running** at the
> accepted release `72a446cf28abb89217d76030004d6829b1c3007e`, schema
> `20261008_01`. Publication, update, protected-option verification and two normal
> forecast/advisory cycles completed. Independent installed image/source/dependency
> bytes remain **not independently verified under the approved amendment**.
> See the [dated acceptance summary](docs/Testing/v084_production_acceptance_20261017.md).
> This is retained evidence, not a fresh runtime check. Gate B and hardware
> execution remain disabled. The pilot code is fake-only and uninstalled;
> source integration does not activate it. Its [offline readiness review](docs/controlled_test_readiness.md)
> cannot grant execution authority. Historical release descriptions follow.

> v0.6.0 is a strictly advisory battery shadow-decisioning release. It adds
> deterministic candidate analysis, immutable evidence,
> delayed counterfactual scoring, a Decisions view, and a Forecast vs Actual
> card. Shadow decisioning and non-HOLD selection both default to disabled. There
> is no executor or hardware-write path. See
> [shadow decisioning](docs/shadow_decisioning.md) and
> [the forecast card](docs/forecast_actual_card.md).
>
> v0.5.2 is a calibration-integrity and data-validation release. It
> separates overlapping prediction-row statistics from independent target-slot
> and local-date evidence, validates negative household demand, and adds cautious
> read-only solar diagnostics. It does not change forecast or reserve arithmetic.
>
> v0.5.1 calibrated Forecast Operations and improved data hygiene. It fixed the
> operational five-minute interval alignment, adds sample-level EV provenance,
> coherent-cohort calibration reporting, and opt-in bounded forecast retention.

Retention remains disabled by default. When explicitly enabled after validation,
one daily coordinator invocation can prune up to 30,000 expired points and their
score rows in independently committed 5,000-row transactions, exceeding the
estimated 13,824 rows/table/day creation rate. Current calibration is isolated by
forecast type, model version, alignment version, and training policy; legacy
results remain comparison-only.

> v0.5.0 added Forecast Operations and complete
> Reserve Audit are strictly advisory, opt-in, and disabled by default.

Version 0.6.0 keeps the existing one-container, one-process, one-collector design
and its one lightweight coordinator thread. At aligned local boundaries it can
create genuine out-of-sample baseline forecasts, score only completed intervals
after a delay, and persist the existing reserve estimator's complete result. It
does not change forecast, reserve or opportunity algorithms and adds no device or
Home Assistant write path. See [forecast operations](docs/forecast_operations.md),
[scoring](docs/forecast_scoring.md), and [reserve persistence](docs/reserve_persistence.md).

The Home Assistant App options are:

```yaml
forecast_operations_enabled: false
forecast_interval_minutes: 30
forecast_horizon_hours: 24
forecast_alignment_minutes: 30
forecast_scoring_delay_minutes: 10
forecast_max_runtime_seconds: 120
reserve_snapshot_enabled: true
```

The historical v0.6.0-v0.6.2 schema head was additive revision `20260905_01`.
The accepted v0.8.4 runtime retains schema `20261008_01`; its update required no
migration. The App never migrates PostgreSQL during startup. For future updates,
validate the immutable image and Home Assistant discovery, then create and
restore-test a fresh backup before stopping the sole collector and updating the
App. Retention remains disabled during deployment.

A Home Assistant-connected, PostgreSQL-backed household energy optimisation
platform for forecasting demand, modelling battery reserve requirements, and
eventually supporting automated buy, sell, and charge decisions.

> Version 0.4.1 is a focused hotfix. It exposes the existing power
> sign settings to the Home Assistant App, improves normalized-flow diagnostics,
> and provides protected historical derived-field repair. It adds no schema or
> control change.

The project is personal infrastructure under active development. It currently
collects and analyses data but does not control Home Assistant or energy hardware.

## Current status

- **PostgreSQL production:** working and manually validated end to end
- **Continuous collector:** App v0.8.4 reported running on the Home Assistant OS
  NUC in the 17 October acceptance evidence; no fresh runtime claim here
- **Ingress dashboard:** accepted through App v0.8.4; intermittent Ingress shell
  loading remains a recorded limitation with unproven root cause
- **Reserve forecasting:** working and advisory
- **Solar and price forecasts:** Solcast and Amber Electric integrated
- **EV telemetry:** optional read-only vehicle-cloud integration was introduced in
  v0.4.0
- **Power-flow repair:** included in the v0.4.1 hotfix
- **Forecast operations:** enabled in production at 30-minute cadence with a
  24-hour/288-point horizon and persisted advisory reserve snapshots
- **Shadow decisioning:** v0.6.0 release, battery-only, opt-in, disabled by
  default, and structurally non-executing
- **Automated control or trading:** not enabled
- **Controlled-test preparation:** separate local fake-only rehearsal and offline
  checklist; independent recovery, controller ownership, limits and credential
  review are required before any separately approved physical test

PostgreSQL 17 on the Synology NAS is the canonical production source of truth. The
SQLite-to-PostgreSQL migration and exact validation are complete. Home Assistant
App v0.2.1 fixed Supervisor options-file permissions while retaining an
unprivileged application process.
Version 0.3.0 added a strictly read-only Ingress presentation layer, and version
0.3.1 corrected App packaging metadata and documentation. Version 0.3.2 makes
sparse forecast, reserve, and normalized-flow data look intentional rather than
broken. Version 0.4.0 adds optional vehicle status, SOC, freshness,
home/away, and confirmed-charging detection without pretending raw vehicle battery
power is charger AC demand. Version 0.6.2 is the working production collector.

Forecast confidence can remain medium or low while household history is limited,
and EV charging may still be embedded in historical household demand.

## Architecture

```text
GoodWe / Amber / Solcast / weather
                 |
                 v
          Home Assistant Core
                 |
       GET-only state collection
                 |
       +---------+------------------+
       |                            |
       v                            v
Windows development          Home Assistant App
and offline analysis         v0.5.2 production collector
       |                            |
       +-------------+--------------+
                     v
          Home Energy Optimiser
                     |
                     v
      PostgreSQL 17 on Synology NAS
```

All application workflows use the backend selected by `DATABASE_URL`: collection,
history and flow inspection, reserve estimation, forecasting, reprocessing, EV
annotation, and exports.

## What it does today

- Collects Home Assistant telemetry on aligned five-minute slots.
- Stores observations and analytical records in PostgreSQL or compatible SQLite.
- Preserves raw inverter power and derives directional flows only from explicitly
  configured sign conventions.
- Builds explainable household-load history and demand forecasts.
- Estimates conservative battery reserve requirements and potentially tradable
  energy for manual review.
- Integrates Solcast solar forecasts and Amber import/export pricing.
- Stores forecast runs, projected-versus-actual comparisons, and derivation audits.
- Supports reversible manual EV-session annotation and optional fresh
  vehicle-reported charging detection without inventing EV power.
- Provides database, history, energy-flow, reserve, export, and health tooling.
- Presents existing stored observations and analytical records through an
  administrator-only Home Assistant Ingress dashboard and bounded GET-only API in
  the dashboard introduced in v0.3.0.

The dashboard does not run forecasts or reserve estimation. Persisted data may be
sparse, and the current schema stores only a subset of the complete reserve result.
Unavailable values remain unavailable rather than becoming zero. See
[dashboard architecture](docs/dashboard.md), [API routes](docs/dashboard_api.md),
and the [data contract](docs/dashboard_data_contract.md).

Fully missing chart series now show explicit accessible empty states instead of
blank axes. Partially available charts retain their valid series, reserve fields
distinguish unavailable run data from values not stored by the current schema, and
the Overview consolidates missing normalized directions into one concise note.
In v0.4.1, normalized grid/battery charts explicitly identify unconfigured power
signs instead of presenting a generic no-data message.

For this installation only, 175 validated samples support this App configuration:

```yaml
grid_power_sign: positive_export
battery_power_sign: positive_discharge
sign_convention_confidence: high
sign_convention_supporting_samples: 175
balance_tolerance_w: 250
```

These values are evidence for this installation, not universal inverter defaults.
Leave generic sign settings unknown/unconfirmed until locally validated.

## Safety model

Safety is a hard architectural boundary:

- Home Assistant access is GET-only.
- No Home Assistant service endpoint is callable.
- No Modbus registers or coils are written.
- No inverter, battery, charger, or EV command path exists.
- No automatic grid charging, discharge, export, or trading is enabled.
- Reserve output is advisory and explicitly not execution-ready.
- The production App fails closed if PostgreSQL, its schema, or required Home
  Assistant reads are unavailable; it never falls back to SQLite.

An executor is deliberately absent. Any future control component requires a
separate safety review and controlled hardware validation.

## Database architecture

- **Production:** PostgreSQL `home_energy`, accessed by the least-privilege
  `energy_app` role.
- **Development:** PostgreSQL `home_energy_dev`, accessed by `energy_dev`.
- **Offline/tests:** SQLite remains supported for compatibility, local work, and
  the final pre-PostgreSQL backup.

PostgreSQL production migration is complete. `DATABASE_URL` selects exactly one
backend per process, and a selected PostgreSQL connection never silently falls
back to SQLite.

## Home Assistant App

The amd64 Home Assistant App deployment wrapper:

- uses the Supervisor Core API proxy;
- receives `SUPERVISOR_TOKEN` at runtime, so no user long-lived token is required;
- connects to external PostgreSQL configured through App options;
- validates connectivity, Alembic revision, application readiness, and required
  GET-only entity reads before collection;
- runs the existing five-minute collector as an unprivileged process;
- exposes a non-secret health endpoint for Supervisor watchdog checks;
- presents existing stored data through administrator-only Ingress and a bounded
  GET-only API introduced in v0.3.0.

Version 0.6.2 is the production collector following the controlled update on
2026-09-13. See:

- [App design](docs/home_assistant_app.md)
- [Installation](docs/home_assistant_app_installation.md)
- [Troubleshooting and rollback](docs/home_assistant_app_troubleshooting.md)
- [Dashboard](docs/dashboard.md)
- [Read-only vehicle telemetry](docs/byd_vehicle_integration.md)
- [App Store introduction](home_energy_optimiser/README.md)
- [App page documentation](home_energy_optimiser/DOCS.md)
- [App changelog](home_energy_optimiser/CHANGELOG.md)

## Quick start — development

Python 3.12 or newer is required.

```powershell
python -m venv .venv
.venv\Scripts\Activate.ps1
python -m pip install --upgrade pip
python -m pip install -e ".[dev]"
Copy-Item .env.example .env
```

Edit the local `.env` with development-only values. Use `home_energy_dev` for
shared development or switch `DATABASE_URL` to SQLite for offline work. Never
commit `.env`.

## Useful commands

```powershell
python tools/collect_observation.py
python tools/run_collector.py
python tools/check_database.py --application-readiness
python tools/inspect_history.py
python tools/inspect_energy_flows.py
python tools/estimate_reserve.py --source live
python tools/reprocess_observations.py
```

These commands use the single configured persistence backend. Home Assistant-facing
commands remain read-only.

## Database migration

The production SQLite-to-PostgreSQL cutover has completed. The migration tooling is
retained for development, recovery, and audit use; dry-run is the default and
production writes require explicit confirmation. See
[database migration](docs/database_migration.md).

For v0.4.0, commit, push, build, container-test, tag, and validate the immutable
release before changing production PostgreSQL. Refresh Home Assistant and confirm
the update is discoverable before stopping v0.3.2 for the short migration/update
window. If the v0.4.0 App then fails, prefer the reviewed Windows v0.4.0 collector
against PostgreSQL revision `20260811_01`; rollback to v0.3.2 requires either a
physical `alembic downgrade 20260810_01` or restoration of the verified pre-release
dump. Never substitute `alembic stamp` for a physical schema downgrade.

## Documentation

- [Architecture](docs/architecture.md)
- [Database architecture](docs/database_architecture.md)
- [Data model](docs/data_model.md)
- [Database migration](docs/database_migration.md)
- [Backup and restore](docs/database_backup_restore.md)
- [Reserve estimation](docs/reserve_estimation.md)
- [Home Assistant App](docs/home_assistant_app.md)
- [Security](docs/security.md)
- [Multi-platform development](docs/multi_platform_development.md)

## Roadmap

1. Validate the App on the live Home Assistant OS NUC.
2. Move continuous 24/7 collection to the NUC.
3. Add read-only Home Assistant health/status entities and a dashboard.
4. Validate read-only vehicle telemetry, then integrate independent EV charger AC
   power.
5. Improve the demand model with longer household history.
6. Add a decision engine in advisory/shadow mode.
7. Introduce controlled automation only after explicit validation.
8. Optionally add an LLM explanation and analysis layer outside the control loop.

## Security and privacy

Secrets are supplied only at runtime. Local `.env`, databases, backups, logs, and
exports are ignored. The public-release audit found no committed real credentials
or sensitive tracked data, and the App redacts database and Supervisor credentials
from errors and health output.

Home Assistant and PostgreSQL should remain on a trusted LAN or private VPN. Public
source code does not include household history, local credentials, or production
database contents.

## License

Licensed under the [MIT License](LICENSE).


Local arbitrage programme candidate: see [programme](docs/arbitrage/PROGRAMME.md),
[risk-to-test map](docs/arbitrage/risk-to-test.md), and
[Gate A / compatible recovery](docs/arbitrage/recovery-and-gates.md).
Capture defaults off and execution remains unavailable.
